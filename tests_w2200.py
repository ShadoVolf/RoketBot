"""Автотесты W2200: таблица состояния установок ПСИ (w2200_status)
и скриншоты экранов установок (w2200_screens, PNG с портала Main).

Запуск: python -I tests_w2200.py (MySQL и сервер Main не нужны)

Мок-БД подменяется до импорта сервисов (как в tests_spec_loadtype.py);
HTTP-обмен с порталом Main имитирует FakeSession (вместо requests.Session).

Проверяются:
  * chat_parser.parse: «w2200», «w2200 76648», «состояние установок»,
    «скрин 76648», «скрины», IP-адрес, несовпадение со старыми командами;
  * w2200_service: последняя запись каждой камеры (чтение ID DESC),
    RUN/STOP, свежесть 30 мин, Δ температур, разрешение установки
    (серийный/Program_ID/IP), метаданные скриншотов, форматирование,
    ошибка «таблицы нет» с подсказкой миграции Main;
  * main_client: адреса серверов из таблицы serverlist (Active=1,
    Online=1, тип Aplication), перебор ВСЕХ серверов для PNG (первый
    без файла — берём у следующего), PNG НАПРЯМУЮ из корня сервера
    (/W2200_screens/<имя>.png — статика БЕЗ входа), запасной путь
    w2200Shot.jsp с входом POST /CheckUser (повторный вход после 401,
    404, автовход учёткой из таблицы «пользователи»), «Скрин не
    найден» при отсутствии на всех, откат на MAIN_BASE_URL без
    serverlist;
  * handlers: полный цикл `w2200` и `скрин <№>` — PNG приходит в чат
    с сервером-источником, пароль из чата НЕ запрашивается.
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

# --- настройки ДО импорта config (SETTINGS читает env один раз) ------------
_BASE_URL = "http://127.0.0.1:8988"
os.environ["MAIN_BASE_URL"] = _BASE_URL
os.environ["MAIN_LOGIN"] = "7"            # ID пользователя портала
os.environ["MAIN_PASSWORD"] = "svc-pass"
os.environ["BOT_LOG_LEVEL"] = "ERROR"
os.environ["BOT_REPORTS_DIR"] = tempfile.mkdtemp(prefix="w2200_reports_")

_FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    status = "ok" if cond else "ПРОВАЛ"
    print(f"  [{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _FAILS.append(f"{name}: {detail}")


# ==========================================================================
# Мок-БД (подменяется до импорта сервисов)
# ==========================================================================
_NOW = datetime.now().replace(microsecond=0)
_FRESH = (_NOW - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
_STALE = (_NOW - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
_OLD_TIME = "2026-12-21 16:05:30"

import db as db_mod                              # noqa: E402

_STATUS_ROWS = [
    # порядок как в MySQL при ORDER BY `ID` DESC (новые сверху)
    {"ID": 1000, "Program_ID": "27", "IP": "172.16.20.61", "Camera": "1",
     "Status": "RUN", "Set": "25.0", "Actual": "24.8", "SetTemp": 25.0,
     "ActualTemp": 24.8, "Alarm": "OK", "DateTime": _FRESH,
     "ServerTime": _FRESH},
    {"ID": 999, "Program_ID": "27", "IP": "172.16.20.61", "Camera": "1",
     "Status": "RUN", "Set": "25.0", "Actual": "24.8", "SetTemp": 25.0,
     "ActualTemp": 24.8, "Alarm": "OK", "DateTime": _STALE,
     "ServerTime": _STALE},                      # старее — игнорируется
    {"ID": 998, "Program_ID": "27", "IP": "172.16.20.61", "Camera": "2",
     "Status": "STOP", "Set": "", "Actual": "", "SetTemp": None,
     "ActualTemp": None, "Alarm": "", "DateTime": _STALE,
     "ServerTime": _STALE},
    {"ID": 997, "Program_ID": "31", "IP": "172.16.20.71", "Camera": "1",
     "Status": "RUN", "Set": "70.0", "Actual": "75.5", "SetTemp": 70.0,
     "ActualTemp": 75.5, "Alarm": "WARNING", "DateTime": _FRESH,
     "ServerTime": _FRESH},
    # камера 3 — ошибка определения у старого клиента (Main её не пишет)
    {"ID": 996, "Program_ID": "27", "IP": "172.16.20.61", "Camera": "3",
     "Status": "RUN", "Set": "1", "Actual": "1", "SetTemp": 1.0,
     "ActualTemp": 1.0, "Alarm": "OK", "DateTime": _FRESH,
     "ServerTime": _FRESH},
]
_SCREENS_ROWS = [
    {"ID": 555, "Program_ID": "27", "IP": "172.16.20.61",
     "FileName": "W2200_76648_20261221_160530.png", "Size": 421000,
     "HasWarning": "", "HasError": "", "DateTime": _FRESH,
     "ServerTime": _FRESH},
    {"ID": 554, "Program_ID": "31", "IP": "172.16.20.71",
     "FileName": "W2200_72739_20261221_155000.png", "Size": 384000,
     "HasWarning": "1", "HasError": "", "DateTime": _STALE,
     "ServerTime": _STALE},
]
_POI_ROWS = [
    {"ID": "27", "Type": "1", "IP": "172.16.20.61", "Serial": "76648",
     "Machine_Type": "2", "Date_Registration": "2024-05-01 10:00:00"},
    {"ID": "31", "Type": "1", "IP": "172.16.20.71", "Serial": "72739",
     "Machine_Type": "2", "Date_Registration": "2024-06-01 10:00:00"},
    {"ID": "99", "Type": "1", "IP": "172.16.20.99", "Serial": "79999",
     "Machine_Type": "2", "Date_Registration": "2025-01-01 10:00:00"},
    {"ID": "5", "Type": "User", "IP": "", "Serial": "User",
     "Machine_Type": "", "Date_Registration": ""},        # учётка — не установка
]
_MACHINES_ROWS = [{"ID": "2", "Type": "W2200"}]

# serverlist: активные серверы приложений (как в дампе БД); порты разные,
# чтобы адреса в тесте были различимы
_SERVERLIST_ROWS = [
    {"ID": 1, "Name": "C-0561", "IP": "127.0.0.1", "Port": 8084},
    {"ID": 7, "Name": "D-0215", "IP": "127.0.0.1", "Port": 8080},
    {"ID": 13, "Name": "MES1", "IP": "127.0.0.1", "Port": 8081},
    {"ID": 37, "Name": "MES2", "IP": "127.0.0.1", "Port": 8082},
]
# SQL-запросы мока (проверка фильтров Active/Online/Type в serverlist)
_SQL_LOG: list[str] = []


def _mock_fetchall(sql, params=None):
    sql_l = (sql or "").lower()
    _SQL_LOG.append(sql or "")
    if "from `serverlist`" in sql_l:
        return [dict(r) for r in _SERVERLIST_ROWS]
    if "from `w2200_status`" in sql_l:
        return [dict(r) for r in _STATUS_ROWS]
    if "from `w2200_screens`" in sql_l:
        return [dict(r) for r in _SCREENS_ROWS]
    if "from `program_options_id`" in sql_l:
        return [dict(r) for r in _POI_ROWS]
    if "from `machines`" in sql_l:
        return [dict(r) for r in _MACHINES_ROWS]
    raise AssertionError(f"мок-БД: неожидаемый SQL: {sql}")


db_mod.fetchall = _mock_fetchall
db_mod.get_engine = lambda: None


# ==========================================================================
# 1. Разбор команд
# ==========================================================================
def test_parser() -> None:
    print("[1] chat_parser: команды W2200")
    import chat_parser as P

    def _p(text):
        r = P.parse(text)
        return (r or {}).get("intent"), ((r or {}).get("params") or {})

    intent, params = _p("w2200")
    check("«w2200» — состояние всех",
          intent == "w2200" and params["cmd"] == "status" and not params.get("inst"),
          f"{intent} {params}")
    intent, params = _p("W2200")
    check("«W2200» регистронезависимо",
          intent == "w2200" and params["cmd"] == "status", f"{intent} {params}")
    intent, params = _p("состояние установок")
    check("«состояние установок» — состояние",
          intent == "w2200" and params["cmd"] == "status", f"{intent} {params}")
    intent, params = _p("состояние установок ПСИ")
    check("«состояние установок ПСИ» — состояние",
          intent == "w2200" and params["cmd"] == "status", f"{intent} {params}")
    intent, params = _p("статус камер")
    check("«статус камер» — состояние",
          intent == "w2200" and params["cmd"] == "status", f"{intent} {params}")

    intent, params = _p("w2200 76648")
    check("«w2200 76648» — одна установка",
          intent == "w2200" and params["cmd"] == "status"
          and params["inst"] == "76648", f"{intent} {params}")
    intent, params = _p("w2200 установка 76648")
    check("«w2200 установка 76648»",
          intent == "w2200" and params["inst"] == "76648", f"{intent} {params}")
    intent, params = _p("w2200 id 27")
    check("«w2200 id 27» — по Program_ID",
          intent == "w2200" and params["inst"] == "27", f"{intent} {params}")
    intent, params = _p("скрин 76648")
    check("«скрин 76648» — последний скриншот",
          intent == "w2200" and params["cmd"] == "screen"
          and params["inst"] == "76648", f"{intent} {params}")
    intent, params = _p("w2200 скрин 76648")
    check("«w2200 скрин 76648»",
          intent == "w2200" and params["cmd"] == "screen"
          and params["inst"] == "76648", f"{intent} {params}")
    intent, params = _p("скриншот установки 76648")
    check("«скриншот установки 76648»",
          intent == "w2200" and params["cmd"] == "screen", f"{intent} {params}")
    intent, params = _p("скрины")
    check("«скрины» — список скриншотов",
          intent == "w2200" and params["cmd"] == "screens", f"{intent} {params}")
    intent, params = _p("w2200 скрины")
    check("«w2200 скрины» — список скриншотов",
          intent == "w2200" and params["cmd"] == "screens", f"{intent} {params}")
    intent, params = _p("скрин 172.16.20.61")
    check("«скрин 172.16.20.61» — по IP",
          intent == "w2200" and params["inst"] == "172.16.20.61",
          f"{intent} {params}")
    intent, params = _p("w2200 скрин")
    check("«w2200 скрин» без номера — список скринов",
          intent == "w2200" and params["cmd"] == "screens", f"{intent} {params}")
    intent, params = _p("покажи последний снимок экрана установки 72739")
    check("«снимок экрана установки …»",
          intent == "w2200" and params["cmd"] == "screen"
          and params["inst"] == "72739", f"{intent} {params}")

    # старые команды не ломаются
    check("«спецификация РК411» — прежний интент",
          _p("спецификация РК411")[0] == "spec_show")
    check("«статистика мск 456» — прежний интент",
          _p("статистика мск 456")[0] == "stat")
    check("«протоколы мск 456» — прежний интент",
          _p("протоколы мск 456")[0] == "protocol_search")
    check("«help» — прежний интент", _p("help")[0] == "help")
    check("«тчх JN4450» — прежний интент", _p("тчх JN4450")[0] == "tchx")

    # извлечение номера: «2200» из w2200 не становится номером
    check("номер не съедает w2200",
          P._w2200_extract_inst("w2200 скрин 76648") == "76648")
    check("без номера — None", P._w2200_extract_inst("w2200") is None)


# ==========================================================================
# 2. Сервис w2200_service
# ==========================================================================
def test_service() -> None:
    print("[2] w2200_service: состояние и скриншоты из БД")
    import w2200_service as W

    res = W.status_all()
    check("состояние: ошибок нет", not res.get("error"), str(res.get("error")))
    check("состояние: установки с данными (27 и 31, без 99/User)",
          res["count"] == 2, str(res.get("count")))
    inst27 = next((i for i in res["installations"] if i["id"] == "27"), None)
    check("установка 27 присутствует", inst27 is not None)
    if inst27:
        cams = {c["camera"]: c for c in inst27["cameras"]}
        check("камера 1 — последняя запись (RUN, свежая)",
              cams.get("1", {}).get("status") == "RUN"
              and cams.get("1", {}).get("fresh") is True)
        check("камера 2 — STOP, устаревшая",
              cams.get("2", {}).get("status") == "STOP"
              and cams.get("2", {}).get("fresh") is False)
        check("установка: IP и имя машины из справочников",
              inst27["ip"] == "172.16.20.61" and inst27["machine"] == "W2200",
              f"{inst27.get('ip')} {inst27.get('machine')}")
    inst31 = next((i for i in res["installations"] if i["id"] == "31"), None)
    check("установка 31: Δ температур 5.5",
          inst31 is not None
          and abs(inst31["cameras"][0]["diff_temp"] - 5.5) < 1e-9)

    one = W.status_for("76648")
    check("по серийному 76648 — установка ID 27",
          one.get("installation", {}).get("id") == "27", str(one.get("error")))
    one = W.status_for("31")
    check("по Program_ID 31", one.get("installation", {}).get("id") == "31")
    one = W.status_for("172.16.20.71")
    check("по IP 172.16.20.71", one.get("installation", {}).get("id") == "31")
    miss = W.status_for("12345")
    check("неизвестный номер — ошибка с вариантами",
          miss.get("error")
          and any("76648" in c for c in miss.get("candidates") or []),
          str(miss))

    scr = W.screen_for("76648")
    check("скрин 76648: строка w2200_screens ID 555",
          scr.get("screen", {}).get("id") == "555"
          and "W2200_76648" in scr["screen"]["file_name"], str(scr.get("error")))
    scr2 = W.screen_for("72739")
    check("скрин 72739: флаг предупреждения",
          scr2.get("screen", {}).get("has_warning") == "1")
    none = W.screen_for("79999")
    check("установка без скриншотов — понятная ошибка",
          none.get("error") and "скриншотов" in none["error"], str(none))

    text = W.format_status(W.status_all())
    for frag in ("Работаем", "Стоим", "76648", "устарело", "OK",
                 "WARNING", "W2200"):
        check(f"формат состояния содержит «{frag}»", frag in text)
    one_text = W.format_status(W.status_for("76648"), one=True)
    check("формат одной установки: заголовок с IP",
          "Установка 76648" in one_text and "172.16.20.61" in one_text,
          one_text[:120])
    screens_list = W.format_screens_list(W.screens_last())
    check("формат списка скринов: файлы и размер",
          "W2200_76648_20261221_160530.png" in screens_list
          and "КБ" in screens_list, screens_list[:200])
    info = W.format_screen_info(scr["installation"], scr["screen"])
    check("подпись к картинке: файл/размер/время",
          "W2200_76648_20261221_160530.png" in info
          and "КБ" in info and "получен" in info, info)

    # таблиц нет -> ошибка с подсказкой миграции (как w2200Data.jsp)
    def _raise(sql, params=None):
        raise RuntimeError("(1146, \"Table 'resonator.w2200_status' doesn't exist\")")
    db_mod.fetchall = _raise
    res = W.status_all()
    check("нет таблиц — ошибка с подсказкой миграции",
          res.get("error") and "sql/2026-12-21_w2200_status_screens.sql"
          in (res.get("hint") or ""), str(res))
    db_mod.fetchall = _mock_fetchall


# ==========================================================================
# 3. Клиент портала Main
# ==========================================================================
class _FakeResp:
    def __init__(self, status_code=200, content=b"", text=""):
        self.status_code = status_code
        self.content = content
        self.text = text


class _FakePortalSession:
    """Имитация requests.Session портала Main.

    POST /CheckUser — вход (user=ID из «пользователи»);
    GET /w2200Data.jsp — 401 unauthorized без сессии (проверка входа);
    GET /W2200_screens/<имя> — ститика из КОРНЯ сервера: БЕЗ входа
    (как Tomcat DefaultServlet; файлы — в self.files);
    GET /w2200Shot.jsp — PNG по ID строки w2200_screens (с входом).
    Пароль в вывод теста не печатается.
    """

    def __init__(self) -> None:
        self.logged_in = False
        self.calls: list[tuple] = []
        self.miss_ids: set[str] = set()
        self.files: dict[str, bytes] = {}     # ститика в корне сервера
        self.png = b"\x89PNG\r\n\x1a\n-fake-w2200-screenshot-"

    def post(self, url, data=None, timeout=None, allow_redirects=True, **kw):
        self.calls.append(("POST", url, dict(data or {})))
        if url.endswith("/CheckUser"):
            ok = (data or {}).get("user") == "7" \
                and (data or {}).get("password") == "svc-pass"
            self.logged_in = bool(ok)
            return _FakeResp(200, b"<html/>", "<html>index</html>" if ok
                             else "<html/>registration")
        return _FakeResp(404, b"", "not found")

    def get(self, url, params=None, timeout=None, allow_redirects=False, **kw):
        self.calls.append(("GET", url, dict(params or {})))
        if "/W2200_screens/" in url:
            # ститика из корня сервера — БЕЗ входа (Tomcat отдаёт файл)
            name = url.rsplit("/", 1)[-1]
            if name in self.files:
                return _FakeResp(200, self.files[name], "")
            return _FakeResp(404, b"", "not found")
        if url.endswith("/w2200Data.jsp"):
            if self.logged_in:
                return _FakeResp(200, b'{"generated":"x"}',
                                 '{"generated":"x"}')
            return _FakeResp(401, b'{"error":"unauthorized"}',
                             '{"error":"unauthorized"}')
        if url.endswith("/w2200Shot.jsp"):
            if not self.logged_in:
                return _FakeResp(401, b"unauthorized", "unauthorized")
            if str((params or {}).get("ID")) in self.miss_ids:
                return _FakeResp(404, b"", "screenshot not found")
            return _FakeResp(200, self.png, "")
        return _FakeResp(404, b"", "not found")


def test_main_client() -> None:
    print("[3] main_client: вход на портал и PNG")
    import main_client as M

    client = M.MainPortalClient(_BASE_URL, "7", "svc-pass")
    fake = _FakePortalSession()
    client.session = fake
    client.timeout = 5.0

    png = client.get_screenshot(555)
    check("PNG получен", png == fake.png, f"{png[:20]!r}")
    posts = [c for c in fake.calls if c[0] == "POST" and c[1].endswith("/CheckUser")]
    check("вход выполнен POST /CheckUser (user=ID)", len(posts) == 1
          and posts[0][2].get("user") == "7", str(posts[:1]))
    gets = [c for c in fake.calls if c[0] == "GET"
            and c[1].endswith("/w2200Shot.jsp")]
    check("скриншот запрошен w2200Shot.jsp?ID=555",
          len(gets) == 1 and gets[0][2].get("ID") == "555", str(gets[:1]))

    # сессия «протухла»: 401 -> повторный вход -> повтор -> PNG
    fake.logged_in = False
    fake.calls.clear()
    png2 = client.get_screenshot(555)
    check("после 401 — повторный вход и PNG", png2 == fake.png)
    posts = [c for c in fake.calls if c[0] == "POST" and c[1].endswith("/CheckUser")]
    check("повторный вход один раз", len(posts) == 1, str(len(posts)))

    fake.miss_ids.add("777")
    try:
        client.get_screenshot(777)
        check("404 — ошибка с текстом", False, "не бросил исключение")
    except M.MainPortalError as e:
        check("404 — MainPortalError «не найден»", "не найден" in str(e),
              str(e))

    bad = M.MainPortalClient(_BASE_URL, "7", "wrong-pass")
    bad.session = _FakePortalSession()
    bad.timeout = 5.0
    try:
        bad.get_screenshot(555)
        check("неверный пароль — ошибка", False, "не бросил исключение")
    except M.MainPortalError as e:
        check("неверный пароль — MainPortalError «не прошёл»",
              "не прошёл" in str(e), str(e))

    # не-PNG ответ
    weird = M.MainPortalClient(_BASE_URL, "7", "svc-pass")
    wfake = _FakePortalSession()
    wfake.png = b"<html>not a png</html>"
    weird.session = wfake
    weird.timeout = 5.0
    try:
        weird.get_screenshot(555)
        check("не-PNG — ошибка", False, "не бросил исключение")
    except M.MainPortalError as e:
        check("не-PNG — MainPortalError «не отдал PNG»",
              "не отдал PNG" in str(e), str(e))

    # --- статика из КОРНЯ сервера: /W2200_screens/<имя>.png — БЕЗ входа ---
    stat = M.MainPortalClient(_BASE_URL, "7", "svc-pass")
    sfake = _FakePortalSession()
    sfake.files["W2200_76648_20261221_160530.png"] = (
        b"\x89PNG\r\n\x1a\n-static-from-server-root-")
    stat.session, stat.timeout = sfake, 5.0
    png, how = stat.get_screenshot_any(555, "W2200_76648_20261221_160530.png")
    check("статика из корня сервера: PNG (способ static)",
          how == "static"
          and png == sfake.files["W2200_76648_20261221_160530.png"],
          f"{how}, {png[:30]!r}")
    posts = [c for c in sfake.calls if c[0] == "POST"]
    check("статика — БЕЗ входа: POST /CheckUser не выполнялся",
          not posts, str(posts[:1]))
    statics = [c for c in sfake.calls if c[0] == "GET"
               and "/W2200_screens/" in c[1]]
    check("запрошен /W2200_screens/<имя>.png",
          len(statics) == 1
          and statics[0][1].endswith("W2200_76648_20261221_160530.png"),
          str(statics[:1]))

    # имени в корне нет -> запасной путь w2200Shot.jsp (с входом)
    fb = M.MainPortalClient(_BASE_URL, "7", "svc-pass")
    fbfake = _FakePortalSession()               # files пуст, JSP отдаёт png
    fb.session, fb.timeout = fbfake, 5.0
    png, how = fb.get_screenshot_any(555, "W2200_76648_x.png")
    check("статики нет — запасной w2200Shot.jsp (способ jsp)",
          how == "jsp" and png == fbfake.png, how)
    posts = [c for c in fbfake.calls if c[0] == "POST"
             and c[1].endswith("/CheckUser")]
    check("запасной путь — вход выполнен один раз", len(posts) == 1,
          str(posts[:1]))

    # подозрительное имя — не запрашивается вовсе
    try:
        stat.get_screenshot_static("../etc/passwd")
        check("подозрительное имя файла — ошибка", False, "не бросил")
    except M.MainPortalError as e:
        check("подозрительное имя файла — MainPortalError",
              "некорректное имя" in str(e), str(e)[:120])

    # имя файла
    check("имя файла скриншота",
          M.screenshot_file_name("76648", "555") == "w2200_76648_555.png")

    # автовход: учётка читается из таблицы «пользователи» (мок движка)
    class _FakeResult:
        def __init__(self, row):
            self.row = row

        def mappings(self):
            return self

        def first(self):
            return self.row

    class _FakeConn:
        def __init__(self, row):
            self.row = row

        def execute(self, sql, params):
            return _FakeResult(self.row)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _FakeEngine:
        def __init__(self, row):
            self.row = row

        def connect(self):
            return _FakeConn(self.row)

    db_mod.get_engine = lambda: _FakeEngine(
        {"ID": "9", "Name": "Оператор", "Password": "op-pass",
         "AccessLevel": "10"})
    got = M._autologin_credentials()
    check("автовход: (ID, Password) из таблицы пользователей",
          got == ("9", "op-pass"), str(got) if got else "None")
    db_mod.get_engine = lambda: _FakeEngine(None)
    check("автовход: без подходящего пользователя — None",
          M._autologin_credentials() is None)
    db_mod.get_engine = lambda: None

    # MAIN_BASE_URL не задан -> клиента нет (команда без картинки)
    saved_settings, saved_client = M.SETTINGS, M._client
    try:
        M.SETTINGS = SimpleNamespace(main_base_url="", main_login="",
                                     main_password="", main_autologin=True,
                                     main_timeout=30.0, main_verify_ssl=True,
                                     main_ca_bundle="")
        M._client = None
        check("MAIN_BASE_URL пуст — get_client() = None",
              M.get_client() is None)
    finally:
        M.SETTINGS, M._client = saved_settings, saved_client


def test_main_client_servers() -> None:
    print("[3b] main_client: serverlist — перебор всех серверов")
    import main_client as M

    M.reset_client()

    servers = M.list_app_servers()
    check("serverlist прочитана: 4 сервера приложений", len(servers) == 4,
          str(servers))
    check("URL сервера из IP:Port",
          any(s["url"] == "http://127.0.0.1:8080" and s["name"] == "D-0215"
              for s in servers), str(servers))
    sql = next((s for s in _SQL_LOG if "serverlist" in s.lower()), "")
    check("отбор Active=1 И Online=1, тип Aplication",
          "`active` = 1" in sql.lower() and "`online` = 1" in sql.lower()
          and "aplication" in sql.lower(), sql[:160])
    check("server_label: 'MES1 (127.0.0.1:8081)'",
          M.server_label(servers[2]) == "MES1 (127.0.0.1:8081)",
          M.server_label(servers[2]))

    # клиент на каждый сервер из serverlist
    pairs = M.get_servers()
    check("get_servers: сервер+клиент на каждую строку", len(pairs) == 4,
          str(len(pairs)))

    # PNG: первый сервер не имеет файла (404) — берём у следующего
    M._clients_by_url.clear()
    miss, has = _FakePortalSession(), _FakePortalSession()
    miss.miss_ids.add("555")
    c1 = M.MainPortalClient(servers[0]["url"], "7", "svc-pass")
    c1.session, c1.timeout = miss, 5.0
    c2 = M.MainPortalClient(servers[1]["url"], "7", "svc-pass")
    c2.session, c2.timeout = has, 5.0
    M._clients_by_url[servers[0]["url"]] = c1
    M._clients_by_url[servers[1]["url"]] = c2
    png, server = M.fetch_screenshot(555)
    check("первый сервер без файла — PNG у второго",
          png == has.png and server == servers[1],
          f"{server if isinstance(server, dict) else server!r}")
    posts = [c for c in has.calls if c[0] == "POST"
             and c[1].endswith("/CheckUser")]
    check("вход выполнялся и на втором сервере", len(posts) == 1,
          str(posts[:1]))

    # --- статика из корня сервера: у второго файл в W2200_screens,
    #     вход НЕ нужен вовсе (пароль не запрашивается) ---
    M._clients_by_url.clear()
    miss_st, has_st = _FakePortalSession(), _FakePortalSession()
    miss_st.miss_ids.add("555")                     # и через JSP файла нет
    has_st.files["W2200_76648_555.png"] = b"\x89PNG-static-root-2"
    c1 = M.MainPortalClient(servers[0]["url"], "7", "svc-pass")
    c1.session, c1.timeout = miss_st, 5.0
    c2 = M.MainPortalClient(servers[1]["url"], "7", "svc-pass")
    c2.session, c2.timeout = has_st, 5.0
    M._clients_by_url[servers[0]["url"]] = c1
    M._clients_by_url[servers[1]["url"]] = c2
    png, server = M.fetch_screenshot(555, file_name="W2200_76648_555.png")
    check("статика из корня второго сервера — PNG без пароля",
          png == has_st.files["W2200_76648_555.png"]
          and server == servers[1], f"{png[:20]!r}, {server!r}")
    posts = [c for c in has_st.calls if c[0] == "POST"]
    check("на сервере-источнике статики вход НЕ выполнялся",
          not posts, str(posts[:1]))
    M._clients_by_url.clear()

    # файла нет НИГДЕ -> «Скрин не найден» с перечнем серверов
    M._clients_by_url.clear()
    for s in servers:
        c = M.MainPortalClient(s["url"], "7", "svc-pass")
        f = _FakePortalSession()
        f.miss_ids.add("555")
        c.session, c.timeout = f, 5.0
        M._clients_by_url[s["url"]] = c
    try:
        M.fetch_screenshot(555)
        check("нет нигде — исключение", False, "не бросил исключение")
    except M.MainPortalError as e:
        msg = str(e)
        check("нет нигде — «Скрин не найден» + перечень серверов",
              "Скрин не найден" in msg and "C-0561" in msg and "MES2" in msg,
              msg[:200])
        check("нет нигде — причина по каждому серверу",
              msg.count("файла нет") == 4, msg[:300])

    # недоступный сервер пропускается, PNG берётся у живого:
    # C-0561 «висит» (ConnectionError), D-0215/MES2 без файла (404)
    M._clients_by_url.clear()
    dead = M.MainPortalClient(servers[0]["url"], "7", "svc-pass")

    class _DeadSession:
        def post(self, *a, **kw):
            raise requests.ConnectionError("refused")

        def get(self, *a, **kw):
            raise requests.ConnectionError("refused")

    dead.session = _DeadSession()
    dead.timeout = 2.0
    M._clients_by_url[servers[0]["url"]] = dead
    for idx in (1, 3):
        c = M.MainPortalClient(servers[idx]["url"], "7", "svc-pass")
        f = _FakePortalSession()
        f.miss_ids.add("555")
        c.session, c.timeout = f, 5.0
        M._clients_by_url[servers[idx]["url"]] = c
    ok = M.MainPortalClient(servers[2]["url"], "7", "svc-pass")
    okf = _FakePortalSession()
    ok.session, ok.timeout = okf, 5.0
    M._clients_by_url[servers[2]["url"]] = ok
    png, server = M.fetch_screenshot(555)
    check("недоступный сервер пропущен — PNG с живого",
          png == okf.png and server == servers[2],
          f"{server!r}")

    # serverlist недоступна + MAIN_BASE_URL не задан -> понятная ошибка
    saved_settings = M.SETTINGS
    try:
        M.SETTINGS = SimpleNamespace(main_base_url="", main_login="",
                                     main_password="", main_autologin=True,
                                     main_timeout=30.0, main_verify_ssl=True,
                                     main_ca_bundle="",
                                     main_serverlist_table="serverlist",
                                     main_server_scheme="http",
                                     main_servers_timeout=10.0)
        orig_fetchall = db_mod.fetchall
        db_mod.fetchall = lambda sql, params=None: []
        M._clients_by_url.clear()
        try:
            M.fetch_screenshot(555)
            check("адресов нет — исключение", False, "не бросил исключение")
        except M.MainPortalError as e:
            check("адресов нет — подсказка про serverlist/MAIN_BASE_URL",
                  "serverlist" in str(e) and "MAIN_BASE_URL" in str(e),
                  str(e)[:200])
        # serverlist пуста -> откат на одиночный адрес MAIN_BASE_URL
        M.SETTINGS = SimpleNamespace(**dict(M.SETTINGS.__dict__,
                                            main_base_url="http://10.0.0.5:8080"))
        pairs = M.get_servers()
        check("serverlist пуста — откат на MAIN_BASE_URL (один сервер)",
              len(pairs) == 1 and pairs[0][0]["url"] == "http://10.0.0.5:8080",
              str([p[0] for p in pairs]))
        db_mod.fetchall = orig_fetchall
    finally:
        M.SETTINGS = saved_settings
        M.reset_client()


# ==========================================================================
# 4. handlers: полный цикл команд в чате
# ==========================================================================
class _FakeRc:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.files: list[tuple[str, bytes, str]] = []

    def send_message(self, room_id, text):
        self.sent.append(text)

    def send_long(self, room_id, text):
        self.sent.append(text)

    def upload_file(self, room_id, path, message=""):
        try:
            data = Path(path).read_bytes()
        except OSError:
            data = b""
        self.files.append((path, data, message))


def test_handlers() -> None:
    print("[4] handlers: команды в чате (без пароля)")
    import main_client as M
    import w2200_service as W
    from handlers import CommandHandler
    from rc_client import Incoming

    # клиенты всех серверов из serverlist с фейковыми сессиями: скрин
    # отдает первый сервер (C-0561) — как в жизни файл есть у того, кому
    # установка прислала скрин. Файл лежит в КОРНЕ сервера (W2200_screens)
    # — бот берёт статикой, БЕЗ входа
    servers = M.list_app_servers()
    M._clients_by_url.clear()
    fake_portal = _FakePortalSession()
    fake_portal.files["W2200_76648_20261221_160530.png"] = fake_portal.png
    for s in servers:
        c = M.MainPortalClient(s["url"], "7", "svc-pass")
        c.session, c.timeout = fake_portal, 5.0
        M._clients_by_url[s["url"]] = c

    fake = _FakeRc()
    h = CommandHandler(fake)  # type: ignore[arg-type]

    def _send(text: str) -> None:
        fake.sent.clear()
        fake.files.clear()
        inc = Incoming(room_id="r1", room_type="dm", room_name="op",
                       user_id="u1", username="op", text=text,
                       ts="2026-12-27T00:00:00Z", mentioned_bot=False,
                       msg_id=f"m-{_send.n}")
        _send.n += 1
        h.handle(inc)

    _send.n = 0

    _send("w2200")
    check("«w2200»: таблица состояния в чате",
          any("Состояние установок W2200" in t and "Работаем" in t
              for t in fake.sent), str(fake.sent)[:200])

    _send("w2200 76648")
    check("«w2200 76648»: состояние одной установки",
          any("Установка 76648" in t for t in fake.sent), str(fake.sent)[:200])

    _send("скрины")
    check("«скрины»: список последних скриншотов",
          any("Последние скриншоты установок" in t and "W2200_76648" in t
              for t in fake.sent), str(fake.sent)[:200])

    fake_portal.calls.clear()
    _send("скрин 76648")
    check("«скрин 76648»: PNG-файл загружен в чат",
          len(fake.files) == 1 and fake.files[0][1] == fake_portal.png,
          str(fake.files)[:200])
    check("«скрин 76648» — статика из корня: вход не выполнялся",
          not any(c[0] == "POST" and c[1].endswith("/CheckUser")
                  for c in fake_portal.calls),
          str(fake_portal.calls)[:200])
    check("«скрин 76648»: подпись с именем файла и сервером-источником",
          fake.files and "W2200_76648_20261221_160530.png" in fake.files[0][2]
          and "C-0561 (127.0.0.1:8084)" in fake.files[0][2],
          str(fake.files)[:300])
    check("пароль в чат не запрашивался",
          not any("пароль" in t.lower() for t in fake.sent),
          str(fake.sent)[:200])

    _send("скрин 12345")
    check("«скрин 12345»: установка не найдена — понятная ошибка",
          any("[ERR]" in t and "не найдена" in t for t in fake.sent),
          str(fake.sent)[:300])

    # все серверы недоступны (сеть) — метаданные всё равно приходят
    class _DeadPortal:
        def get_screenshot(self, screen_id, thumb=False):
            raise M.MainPortalError("Портал Main недоступен: connection refused")

        def get_screenshot_any(self, screen_id, file_name="", thumb=False):
            raise M.MainPortalError("Портал Main недоступен: connection refused")

    saved = dict(M._clients_by_url)
    try:
        M._clients_by_url.clear()
        for s in servers:
            M._clients_by_url[s["url"]] = _DeadPortal()
        _send("скрин 76648")
        check("серверы недоступны — метаданные + причина",
              any("W2200_76648_20261221_160530.png" in t
                  and "недоступен" in t for t in fake.sent)
              and not fake.files, str(fake.sent)[:300])
    finally:
        M._clients_by_url.clear()
        M._clients_by_url.update(saved)

    # файла нет ни на одном сервере — «скрин не найден»
    try:
        M._clients_by_url.clear()
        for s in servers:
            c = M.MainPortalClient(s["url"], "7", "svc-pass")
            f = _FakePortalSession()
            f.miss_ids.add("555")
            c.session, c.timeout = f, 5.0
            M._clients_by_url[s["url"]] = c
        _send("скрин 76648")
        check("файла нет нигде — «Скрин не найден» в чате",
              any("W2200_76648_20261221_160530.png" in t
                  and "Скрин не найден" in t for t in fake.sent)
              and not fake.files, str(fake.sent)[:400])
    finally:
        M._clients_by_url.clear()
        M._clients_by_url.update(saved)

    M.reset_client()


# ==========================================================================
def main() -> None:
    print("Тесты W2200: состояние установок ПСИ и скриншоты")
    test_parser()
    test_service()
    test_main_client()
    test_main_client_servers()
    test_handlers()
    print()
    if _FAILS:
        print(f"ПРОВАЛЕНО: {len(_FAILS)}")
        for f in _FAILS:
            print(f"  • {f}")
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
