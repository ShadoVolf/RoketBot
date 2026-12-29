"""Автотесты W2200: таблица состояния установок ПСИ (w2200_status)
и скриншоты экранов установок — PNG из MySQL (w2200_last_screen).

Запуск: python -I tests_w2200.py (MySQL не нужна)

Мок-БД подменяется до импорта сервисов (как в tests_spec_loadtype.py).

Проверяются:
  * chat_parser.parse: «w2200», «w2200 76648», «состояние установок»,
    «скрин 76648», «скрины», IP-адрес, несовпадение со старыми командами;
  * w2200_service: последняя запись каждой камеры (чтение ID DESC),
    RUN/STOP, свежесть 30 мин, Δ температур, разрешение установки
    (серийный/Program_ID/IP);
  * скриншоты из w2200_last_screen (ScreenShot MEDIUMBLOB): список
    «скрины» (метаданные БЕЗ бинарника), «скрин <№>» — метаданные + PNG
    из БД, ScreenShot NULL / не-PNG, память (bytearray), имя файла
    для чата, ошибка «таблицы нет» с подсказкой CREATE TABLE;
  * handlers: полный цикл `w2200` и `скрин <№>` — PNG приходит в чат
    ИЗ БД (HTTP-запросов нет), пароль не запрашивается; пустой/битый
    ScreenShot — понятное сообщение без картинки.
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

# --- настройки ДО импорта config (SETTINGS читает env один раз) ------------
os.environ["BOT_LOG_LEVEL"] = "ERROR"
os.environ["BOT_REPORTS_DIR"] = tempfile.mkdtemp(prefix="w2200_reports_")
# HTTP-клиент серверов приложений (main_client.py) удалён: PNG читается
# из MySQL, MAIN_*/serverlist больше не задействованы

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

# w2200_last_screen: ПОСЛЕДНИЙ скрин каждой установки (PK Program_ID,
# сервер Main переписывает строку) — ScreenShot MEDIUMBLOB = сам PNG
_PNG_76648 = b"\x89PNG\r\n\x1a\n-fake-w2200-screenshot-76648-"
_PNG_72739 = b"\x89PNG\r\n\x1a\n-fake-w2200-screenshot-72739-"
_LAST_SCREEN_ROWS = [
    {"Program_ID": "27", "Serial": "76648", "IP": "172.16.20.61",
     "FileName": "W2200_76648_20261221_160530.png", "Size": 421000,
     "ScreenShot": _PNG_76648, "DateTime": _FRESH, "ServerTime": _FRESH},
    # blob от драйвера пришёл bytearray — приводится к bytes
    {"Program_ID": "31", "Serial": "72739", "IP": "172.16.20.71",
     "FileName": "W2200_72739_20261221_155000.png", "Size": 384000,
     "ScreenShot": bytearray(_PNG_72739), "DateTime": _STALE,
     "ServerTime": _STALE},
    # строка есть, картинка ещё не записана (NULL)
    {"Program_ID": "99", "Serial": "79999", "IP": "172.16.20.99",
     "FileName": "W2200_79999_20261221_100000.png", "Size": None,
     "ScreenShot": None, "DateTime": _OLD_TIME, "ServerTime": _OLD_TIME},
    # blob есть, но не PNG (мусор в колонке)
    {"Program_ID": "55", "Serial": "71111", "IP": "172.16.20.55",
     "FileName": "W2200_71111_20261221_090000.png", "Size": 123,
     "ScreenShot": b"<html>not a png</html>", "DateTime": None,
     "ServerTime": None},
]
_POI_ROWS = [
    {"ID": "27", "Type": "1", "IP": "172.16.20.61", "Serial": "76648",
     "Machine_Type": "2", "Date_Registration": "2024-05-01 10:00:00"},
    {"ID": "31", "Type": "1", "IP": "172.16.20.71", "Serial": "72739",
     "Machine_Type": "2", "Date_Registration": "2024-06-01 10:00:00"},
    {"ID": "99", "Type": "1", "IP": "172.16.20.99", "Serial": "79999",
     "Machine_Type": "2", "Date_Registration": "2025-01-01 10:00:00"},
    {"ID": "55", "Type": "1", "IP": "172.16.20.55", "Serial": "71111",
     "Machine_Type": "2", "Date_Registration": "2025-02-01 10:00:00"},
    # установка со справочника, но скрина ещё не присылала (строки нет)
    {"ID": "77", "Type": "1", "IP": "172.16.20.77", "Serial": "77777",
     "Machine_Type": "2", "Date_Registration": "2025-03-01 10:00:00"},
    {"ID": "5", "Type": "User", "IP": "", "Serial": "User",
     "Machine_Type": "", "Date_Registration": ""},        # учётка — не установка
]
_MACHINES_ROWS = [{"ID": "2", "Type": "W2200"}]

# SQL-запросы мока (проверки: список «скрины» без MEDIUMBLOB, скрин —
# WHERE Program_ID с параметром)
_SQL_LOG: list[str] = []
_SQL_PARAMS: list[dict] = []


def _mock_fetchall(sql, params=None):
    sql_l = (sql or "").lower()
    _SQL_LOG.append(sql or "")
    _SQL_PARAMS.append(dict(params or {}))
    if "from `w2200_status`" in sql_l:
        return [dict(r) for r in _STATUS_ROWS]
    if "from `w2200_last_screen`" in sql_l:
        if "where" in sql_l:
            pid = str((params or {}).get("pid") or "").strip()
            rows = [dict(r) for r in _LAST_SCREEN_ROWS
                    if str(r["Program_ID"]) == pid]
            return rows
        # список «скрины»: SQL БЕЗ ScreenShot — мок тоже без бинарника
        return [{k: v for k, v in r.items() if k != "ScreenShot"}
                for r in _LAST_SCREEN_ROWS]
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

    # --- скриншоты: w2200_last_screen (PNG в ScreenShot MEDIUMBLOB) ---
    _SQL_LOG.clear()
    res = W.screens_last()
    check("скрины: ошибок нет", not res.get("error"), str(res.get("error")))
    check("скрины: строка на каждую установку (4)", res["count"] == 4,
          str(res.get("count")))
    sql_list = next((s for s in _SQL_LOG
                     if "from `w2200_last_screen`" in s.lower()
                     and "where" not in s.lower()), "")
    check("список «скрины» читается БЕЗ ScreenShot (MEDIUMBLOB не тянем)",
          "screenshot" not in sql_list.lower(), sql_list[:160])
    order = [s["program_id"] for s in res["screens"]]
    check("порядок: свежие сверху, без времени — в конец",
          order == ["27", "31", "99", "55"], str(order))
    scr27 = res["screens"][0]
    check("метаданные: файл и размер из строки",
          scr27["file_name"] == "W2200_76648_20261221_160530.png"
          and scr27["size"] == 421000, str(scr27))

    _SQL_LOG.clear()
    _SQL_PARAMS.clear()
    scr = W.screen_for("76648")
    check("скрин 76648: PNG ИЗ БД (ScreenShot)", not scr.get("error")
          and scr.get("screen", {}).get("png") == _PNG_76648,
          str(scr.get("error") or scr.get("screen", {}).get("png")))
    sql_one = next((s for s in _SQL_LOG
                    if "from `w2200_last_screen`" in s.lower()
                    and "where" in s.lower()), "")
    check("скрин: WHERE Program_ID с параметром (не конкатенация)",
          "`program_id` = :pid" in sql_one.lower(), sql_one[:160])
    check("скрин: метаданные строки",
          scr["screen"]["file_name"] == "W2200_76648_20261221_160530.png"
          and scr["screen"]["size"] == 421000
          and scr["installation"]["id"] == "27", str(scr["screen"]))
    scr2 = W.screen_for("72739")
    check("скрин 72739: bytearray из драйвера -> bytes",
          scr2.get("screen", {}).get("png") == _PNG_72739,
          str(scr2.get("error") or type(scr2.get("screen", {}).get("png"))))
    scr3 = W.screen_for("79999")
    check("ScreenShot NULL -> png None (метаданные есть)",
          scr3.get("screen", {}).get("png") is None
          and scr3.get("screen", {}).get("file_name"), str(scr3.get("screen")))
    scr4 = W.screen_for("71111")
    check("ScreenShot не-PNG -> png возвращается как есть",
          scr4.get("screen", {}).get("png") == b"<html>not a png</html>",
          str(scr4.get("error") or scr4.get("screen", {}).get("png")))
    none_row = W.screen_for("77777")
    check("установка без строки в w2200_last_screen — понятная ошибка",
          none_row.get("error") and "w2200_last_screen" in none_row["error"],
          str(none_row))

    # проверки бинарника
    check("is_png: маркер PNG распознаётся", W.is_png(_PNG_76648))
    check("is_png: мусор не PNG", not W.is_png(b"<html>not a png</html>"))
    check("is_png: None/пусто не PNG", not W.is_png(None) and not W.is_png(b""))

    # имя файла для чата
    check("имя файла из БД (безопасное) используется как есть",
          W.screenshot_file_name("76648", "27",
                                 "W2200_76648_20261221_160530.png")
          == "W2200_76648_20261221_160530.png")
    check("подозрительное имя -> w2200_<серийный>.png",
          W.screenshot_file_name("76648", "27", "../etc/passwd")
          == "w2200_76648.png",
          W.screenshot_file_name("76648", "27", "../etc/passwd"))
    check("пустое имя -> w2200_<Program_ID>.png",
          W.screenshot_file_name("", "27", "")
          == "w2200_27.png")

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
          and "КБ" in screens_list and "76648" in screens_list,
          screens_list[:200])
    info = W.format_screen_info(scr["installation"], scr["screen"])
    check("подпись к картинке: файл/размер/время/источник",
          "W2200_76648_20261221_160530.png" in info
          and "КБ" in info and "получен" in info
          and "w2200_last_screen" in info, info)

    # таблиц нет -> ошибка с подсказкой CREATE TABLE (как w2200Data.jsp)
    def _raise(sql, params=None):
        raise RuntimeError("(1146, \"Table 'resonator.w2200_last_screen' "
                           "doesn't exist\")")
    db_mod.fetchall = _raise
    res = W.screens_last()
    check("нет таблиц — ошибка с подсказкой CREATE TABLE",
          res.get("error") and "w2200_last_screen" in (res.get("hint") or "")
          and "MEDIUMBLOB" in (res.get("hint") or ""), str(res))
    res = W.screen_for("76648")
    check("скрин без таблиц — ошибка с подсказкой",
          res.get("error") and "w2200_last_screen" in (res.get("hint") or ""),
          str(res))
    db_mod.fetchall = _mock_fetchall


# ==========================================================================
# 3. handlers: полный цикл команд в чате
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
    print("[3] handlers: команды в чате (PNG из БД, без HTTP)")
    import w2200_service as W
    from handlers import CommandHandler
    from rc_client import Incoming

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
    check("«скрины»: список последних скриншотов из w2200_last_screen",
          any("Последние скриншоты установок" in t and "W2200_76648" in t
              for t in fake.sent), str(fake.sent)[:200])

    _send("скрин 76648")
    check("«скрин 76648»: PNG из БД загружен в чат",
          len(fake.files) == 1 and fake.files[0][1] == _PNG_76648,
          str(fake.files)[:200])
    check("«скрин 76648»: имя файла — FileName из w2200_last_screen",
          fake.files and Path(fake.files[0][0]).name
          == "W2200_76648_20261221_160530.png",
          str(fake.files)[:200])
    check("«скрин 76648»: подпись с именем файла и источником MySQL",
          fake.files and "W2200_76648_20261221_160530.png" in fake.files[0][2]
          and "w2200_last_screen" in fake.files[0][2],
          str(fake.files)[:300])
    check("пароль в чат не запрашивался",
          not any("пароль" in t.lower() for t in fake.sent),
          str(fake.sent)[:200])

    _send("скрин 12345")
    check("«скрин 12345»: установка не найдена — понятная ошибка",
          any("[ERR]" in t and "не найдена" in t for t in fake.sent),
          str(fake.sent)[:300])

    _send("скрин 79999")
    check("«скрин 79999»: ScreenShot пуст — метаданные + причина",
          any("W2200_79999_20261221_100000.png" in t and "ScreenShot" in t
              for t in fake.sent) and not fake.files,
          str(fake.sent)[:300])

    _send("скрин 71111")
    check("«скрин 71111»: ScreenShot не PNG — метаданные + причина",
          any("не PNG" in t for t in fake.sent) and not fake.files,
          str(fake.sent)[:300])

    _send("скрин 77777")
    check("«скрин 77777»: строки нет — понятная ошибка",
          any("[ERR]" in t and "w2200_last_screen" in t for t in fake.sent),
          str(fake.sent)[:300])


# ==========================================================================
def main() -> None:
    print("Тесты W2200: состояние установок ПСИ; скриншоты — PNG из "
          "MySQL (w2200_last_screen)")
    test_parser()
    test_service()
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
