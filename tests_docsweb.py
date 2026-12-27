"""Автотесты режима документации (Documentation_Editor) в чате.

Запуск: python tests_docsweb.py
Заглушка REST API Documentation_Editor поднимается на localhost
(http.server) — реальный сервер и MySQL не требуются.

Проверяются:
  * DocsWebClient: вход (cookie-сеанс de_session), повторный вход после
    401, программы, статьи, карточка, поиск, ревизии, история, создание/
    изменение/удаление статьи, экспорт (bytes), ошибки API (detail);
  * chat_parser: грамматика «док …», маскирование пароля, несовпадение
    со старыми командами бота (спецификации/протоколы парсятся как раньше);
  * docsweb_commands: параметры $1/$имя, подстановка, хранение JSON,
    поиск по префиксу;
  * docsweb_service: сессии, лимит попыток входа, форматирование,
    подтверждения опасных операций (создание/изменение/удаление статьи,
    запись истории), экспорт;
  * handlers: закрытый режим без входа, вход, диалог подтверждения,
    сохранённые команды;
  * веб-консоль: дефолты DOCSWEB_* и endpoint POST /api/settings/test-docsweb.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from unittest import mock

# --- настройки режима ДО импорта config (SETTINGS читает env один раз) ----
_PORT = 8973
os.environ["DOCSWEB_ENABLED"] = "true"
os.environ["DOCSWEB_BASE_URL"] = f"http://127.0.0.1:{_PORT}"
os.environ["DOCSWEB_LOGIN"] = "rocketbot"
os.environ["DOCSWEB_PASSWORD"] = "svc-pass"
os.environ["DOCSWEB_LIST_LIMIT"] = "5"
os.environ["DOCSWEB_SESSION_HOURS"] = "1"
os.environ["DOCSWEB_COMMANDS_FILE"] = tempfile.mktemp(
    prefix="docsweb_commands_", suffix=".json")
os.environ["BOT_LOG_LEVEL"] = "ERROR"

_FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    status = "ok" if cond else "ПРОВАЛ"
    line = f"  [{status}] {name}" + (f" — {detail}" if detail and not cond else "")
    print(line)
    if not cond:
        _FAILS.append(f"{name}: {detail}")


# ==========================================================================
# Заглушка REST API Documentation_Editor
# ==========================================================================
_USERS = {"rocketbot": "svc-pass"}          # сервисная учётка
_PROGRAMS = [
    {"ID": 1, "Name": "DashBoard_New", "File": "DashBoard.exe", "Note": "",
     "DocCount": 2, "ChangeCount": 2},
    {"ID": 2, "Name": "Assistant", "File": "Assistant.exe", "Note": "чат",
     "DocCount": 1, "ChangeCount": 0},
    {"ID": 3, "Name": "RoketBot", "File": "RoketBot.exe", "Note": "",
     "DocCount": 0, "ChangeCount": 0},
]
_DOCS = {
    10: {"ID": 10, "ProgramID": 1, "Kind": "user", "Section": "Общее",
         "Title": "Главная страница", "Slug": "main", "Content":
         "# Главная\n\nОписание программы.", "SortOrder": 0,
         "Revision": {"ID": 100, "RevNo": 2, "SavedAt": "2026-12-01"}},
    11: {"ID": 11, "ProgramID": 1, "Kind": "tech", "Section": "Алгоритмы",
         "Title": "Обработка данных", "Slug": "algo", "Content":
         "Текст " * 400, "SortOrder": 1,
         "Revision": {"ID": 101, "RevNo": 1, "SavedAt": "2026-12-02"}},
    12: {"ID": 12, "ProgramID": 0, "Kind": "user", "Section": "Общее",
         "Title": "Общие сведения", "Slug": "general", "Content":
         "Общая статья.", "SortOrder": 0,
         "Revision": {"ID": 102, "RevNo": 1, "SavedAt": "2026-12-03"}},
}
_REVISIONS = {
    100: {"ID": 100, "DocID": 10, "RevNo": 2, "Title": "Главная страница",
          "Section": "Общее", "Content": "# Главная v2", "Comment": "",
          "Origin": "edit", "SavedAt": "2026-12-01", "SavedBy": " rocketbot"},
    101: {"ID": 101, "DocID": 10, "RevNo": 1, "Title": "Главная страница",
          "Section": "Общее", "Content": "# Главная v1", "Comment": "",
          "Origin": "edit", "SavedAt": "2026-11-01", "SavedBy": " rocketbot"},
}
_STATE = {
    "tokens": {},          # cookie-токен -> login
    "login_calls": 0,
    "docs": dict(_DOCS),
    "revisions": dict(_REVISIONS),
    "history": {1: [{"ID": 1, "Text": "Добавлен режим SQL", "Date":
                     "2026-11-20"}],
                2: []},
    "created": [],         # тела POST /api/docs
    "updated": [],         # тела PUT /api/docs/{id}
    "deleted": [],         # ID удалённых статей
    "history_added": [],   # тела POST истории
    "restored": [],        # ID восстановленных ревизий
    "export_calls": [],
    "expired_once": False, # для проверки повторного входа по 401
}


class _Stub(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):        # тишина в выводе тестов
        pass

    def _reply(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") \
            if not isinstance(payload, bytes) else payload
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8"
                         if isinstance(payload, (dict, list)) else
                         "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _auth(self) -> str | None:
        """Логин по cookie de_session или None."""
        raw = self.headers.get("Cookie") or ""
        try:
            cookie = SimpleCookie()
            cookie.load(raw)
            token = cookie.get("de_session").value
        except (KeyError, AttributeError):
            return None
        return _STATE["tokens"].get(token)

    # ------------------------------------------------------------ GET
    def do_GET(self):  # noqa: N802
        path, _, query = self.path.partition("?")
        if path == "/api/health":
            self._reply(200, {"app": "Documentation Editor",
                              "version": "1.9.9", "database": "ок",
                              "server_version": "8.0.36",
                              "user": "rocketbot"})
            return
        if path == "/api/auth/me":
            self._reply(200, {"required": True,
                              "user": {"ID": 9, "Login": "rocketbot",
                                       "Name": "RocketBot", "Role": "admin"},
                              "setup": False, "source": "local",
                              "database": "ок"})
            return
        user = self._auth()
        if user is None:
            self._reply(401, {"detail": "Требуется вход."})
            return
        if path == "/api/programs":
            self._reply(200, _PROGRAMS)
            return
        if path == "/api/programs/1":
            self._reply(200, {**_PROGRAMS[0], "History": "SQL-режим; документация"})
            return
        if path == "/api/docs":
            from urllib.parse import parse_qs, unquote
            qs = parse_qs(query)
            kind = qs.get("kind", [None])[0]
            q = qs.get("q", [None])[0]
            pid_raw = qs.get("program_id", [None])[0]
            pid = int(pid_raw) if pid_raw else None
            docs = list(_STATE["docs"].values())
            if pid is not None:
                if pid > 0:
                    docs = [d for d in docs
                            if d["ProgramID"] == pid or d["ProgramID"] == 0]
                else:
                    docs = [d for d in docs if d["ProgramID"] == 0]
            if kind:
                docs = [d for d in docs if d["Kind"] == kind]
            if q:
                low = q.lower()
                docs = [d for d in docs if low in d["Title"].lower()
                        or low in d["Content"].lower()]
            self._reply(200, {"docs": docs})
            return
        if path == "/api/search":
            self._reply(200, {"results": [{
                "ID": 10, "ProgramID": 1, "Kind": "user", "Section":
                "Общее", "Title": "Главная страница", "Snippet":
                "…Описание…", "Score": 10}], "query": "главная"})
            return
        if path.startswith("/api/docs/") and path.count("/") == 3:
            doc_id = int(path.rsplit("/", 1)[1])
            doc = _STATE["docs"].get(doc_id)
            if doc is None:
                self._reply(404, {"detail": "Статья не найдена."})
                return
            card = dict(doc)
            card["Images"] = [{"Placeholder": "img1", "MimeType":
                               "image/png", "Caption": "", "Size": 100}]
            self._reply(200, card)
            return
        if path == "/api/docs/10/revisions":
            self._reply(200, {"revisions": [
                {k: v for k, v in _REVISIONS[100].items() if k != "Content"},
                {k: v for k, v in _REVISIONS[101].items() if k != "Content"}]})
            return
        if path.startswith("/api/revisions/"):
            rev_id = int(path.rsplit("/", 1)[1])
            rev = _STATE["revisions"].get(rev_id)
            if rev is None:
                self._reply(404, {"detail": "Ревизия не найдена."})
                return
            self._reply(200, rev)
            return
        if path == "/api/programs/1/changes":
            self._reply(200, {"changes": _STATE["history"][1]})
            return
        if path.startswith("/api/docs/") and "/export/" in path:
            doc_id, fmt = int(path.split("/")[3]), path.split("/")[5]
            if doc_id not in _STATE["docs"]:
                self._reply(404, {"detail": "Статья не найдена."})
                return
            _STATE["export_calls"].append((doc_id, fmt))
            self._reply(200, b"DOCX-bytes" if fmt == "docx" else
                        b"PDF-bytes" if fmt == "pdf" else b"ZIP-bytes")
            return
        if path.startswith("/api/programs/") and "/export/" in path:
            pid, fmt = int(path.split("/")[3]), path.split("/")[5]
            if pid not in {p["ID"] for p in _PROGRAMS}:
                self._reply(404, {"detail": "Программа не найдена."})
                return
            _STATE["export_calls"].append((pid, fmt))
            self._reply(200, b"DOCX-bytes" if fmt == "docx" else
                        b"PDF-bytes" if fmt == "pdf" else b"ZIP-bytes")
            return
        self._reply(404, {"detail": f"нет пути {path}"})

    # ------------------------------------------------------------ POST
    def do_POST(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/api/auth/login":
            body = self._json_body()
            _STATE["login_calls"] += 1
            login, password = body.get("Login"), body.get("Password")
            if _USERS.get(login) != password:
                self._reply(401, {"detail": "Неверный логин или пароль."})
                return
            token = f"sess-{_STATE['login_calls']}"
            _STATE["tokens"][token] = login
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            # path=/ — как реальный сервер (response.set_cookie(path="/")):
            # без атрибута path клиент запомнил бы cookie только для
            # /api/auth и не отправил бы её на остальные запросы
            self.send_header("Set-Cookie",
                             f"de_session={token}; HttpOnly; SameSite=Strict; Path=/")
            payload = json.dumps({"user": {"ID": 9, "Login": login,
                                          "Name": "RocketBot",
                                          "Role": "admin"}},
                                 ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if path == "/api/auth/logout":
            token = ""
            try:
                cookie = SimpleCookie()
                cookie.load(self.headers.get("Cookie") or "")
                token = cookie.get("de_session").value
            except (KeyError, AttributeError):
                pass
            _STATE["tokens"].pop(token, None)
            self._reply(200, {"ok": True})
            return
        user = self._auth()
        if user is None:
            # проверка авто-повторного входа: первый раз отвечаем 401,
            # клиент входит заново и повторяет запрос
            if not _STATE["expired_once"] and path == "/api/programs":
                _STATE["expired_once"] = True
                self._reply(401, {"detail": "Требуется вход."})
                return
            self._reply(401, {"detail": "Требуется вход."})
            return
        if path == "/api/docs":
            body = self._json_body()
            _STATE["created"].append(body)
            if not body.get("Title") or not body.get("Slug"):
                self._reply(400, {"detail": "Заголовок обязателен."})
                return
            if body.get("Slug") == "main" and int(body.get("ProgramID")
                                                  or 0) == 1:
                self._reply(409, {"detail": "Slug занят."})
                return
            doc_id = 20 + len(_STATE["created"])
            card = {"ID": doc_id, "ProgramID": int(body.get("ProgramID")
                     or 0), "Kind": body.get("Kind") or "user", "Section":
                    body.get("Section") or "Общее", "Title": body["Title"],
                    "Slug": body["Slug"], "Content": body.get("Content"),
                    "SortOrder": int(body.get("SortOrder") or 0),
                    "Revision": {"ID": 200 + len(_STATE["created"]),
                                 "RevNo": 1, "SavedAt": "2026-12-10"}}
            _STATE["docs"][doc_id] = card
            self._reply(200, card)
            return
        if path.startswith("/api/revisions/") and path.endswith("/restore"):
            rev_id = int(path.split("/")[3])
            if rev_id not in _STATE["revisions"]:
                self._reply(404, {"detail": "Ревизия не найдена."})
                return
            _STATE["restored"].append(rev_id)
            self._reply(200, {"doc": {"ID": 10}})
            return
        if path.startswith("/api/programs/") and path.endswith("/changes"):
            pid = int(path.split("/")[3])
            body = self._json_body()
            _STATE["history_added"].append((pid, body.get("Text")))
            self._reply(200, {"ChangeID": 77, "Text": body.get("Text"),
                              "Replaced": None})
            return
        self._reply(404, {"detail": f"нет пути {path}"})

    # ------------------------------------------------------------ PUT/DELETE
    def do_PUT(self):  # noqa: N802
        path = self.path.split("?")[0]
        user = self._auth()
        if user is None:
            self._reply(401, {"detail": "Требуется вход."})
            return
        if path.startswith("/api/docs/"):
            doc_id = int(path.rsplit("/", 1)[1])
            doc = _STATE["docs"].get(doc_id)
            if doc is None:
                self._reply(404, {"detail": "Статья не найдена."})
                return
            body = self._json_body()
            _STATE["updated"].append((doc_id, body))
            if (body.get("BaseRevID") is not None
                    and int(body.get("BaseRevID"))
                    != int((doc.get("Revision") or {}).get("ID")
                           or body.get("BaseRevID"))):
                self._reply(409, {"detail": "Статья изменилась."})
                return
            doc.update({"Title": body.get("Title"), "Content":
                        body.get("Content"), "Section": body.get("Section")})
            self._reply(200, doc)
            return
        self._reply(404, {"detail": f"нет пути {path}"})

    def do_DELETE(self):  # noqa: N802
        path = self.path.split("?")[0]
        user = self._auth()
        if user is None:
            self._reply(401, {"detail": "Требуется вход."})
            return
        if path.startswith("/api/docs/"):
            doc_id = int(path.rsplit("/", 1)[1])
            if doc_id not in _STATE["docs"]:
                self._reply(404, {"detail": "Статья не найдена."})
                return
            _STATE["deleted"].append(doc_id)
            _STATE["docs"].pop(doc_id, None)
            self._reply(200, {"deleted": True})
            return
        self._reply(404, {"detail": f"нет пути {path}"})


def _start_stub() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", _PORT), _Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ==========================================================================
# 1. DocsWebClient
# ==========================================================================
def test_client() -> None:
    print("[1] DocsWebClient")
    import docsweb_client
    from docsweb_client import DocsWebClient, DocsWebError

    client = DocsWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot",
                           "svc-pass")
    health = client.health()                    # без авторизации
    check("health без входа", health.get("version") == "1.9.9",
          str(health))

    programs = client.programs()               # ленивый вход + список
    check("вход и список программ", len(programs) == 3, str(len(programs)))
    check("учётка после входа",
          (client.user or {}).get("Login") == "rocketbot")

    me = client.me()
    check("me: вход требуется",
          me.get("required") is True and (me.get("user") or {})
          .get("Role") == "admin", str(me))

    docs = client.docs(program_id=1)
    check("статьи программы (вместе с общими)", len(docs) == 3, str(len(docs)))
    doc = client.doc(10)
    check("карточка статьи", doc.get("Title") == "Главная страница",
          str(doc.get("Title")))

    results = client.search("главная")
    check("поиск", len(results) == 1 and results[0]["ID"] == 10,
          str(results))

    revs = client.revisions(10)
    check("ревизии статьи", len(revs) == 2, str(len(revs)))
    rev = client.revision(101)
    check("текст ревизии", "v1" in str(rev.get("Content")), str(rev))

    history = client.history(1)
    check("история программы", len(history) == 1, str(history))

    # 401 -> тихий повторный вход (разовый флаг заглушки)
    client2 = DocsWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot",
                            "svc-pass")
    client2._authorised = True                 # имитация истёкшего сеанса
    programs2 = client2.programs()
    check("401 -> повторный вход и повтор запроса",
          len(programs2) == 3, str(len(programs2)))

    # неверный пароль
    try:
        bad = DocsWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot",
                            "wrong")
        bad.programs()
        check("неверный пароль -> ошибка", False)
    except DocsWebError as e:
        check("неверный пароль -> ошибка", "Неверный логин" in str(e),
              str(e))

    # экспорт: bytes + 404
    data = client.export_doc(10, "docx")
    check("экспорт статьи docx", data == b"DOCX-bytes", str(data[:20]))
    data = client.export_program(1, "pdf")
    check("экспорт программы pdf", data == b"PDF-bytes", str(data[:20]))
    try:
        client.export_doc(999, "pdf")
        check("экспорт несуществующей -> 404", False)
    except DocsWebError as e:
        check("экспорт несуществующей -> 404",
              "не найдена" in str(e).lower(), str(e))

    # изменения: создание/обновление/удаление
    card = client.create_doc(program_id=2, kind="tech", section="Общее",
                             title="Новая", slug="new-1", content="текст")
    check("создание статьи", card.get("ID") == 21, str(card))
    upd = client.update_doc(10, kind="user", section="Общее",
                            title="Главная страница v2",
                            content="новый текст", base_rev_id=100)
    check("обновление статьи", upd.get("Title") == "Главная страница v2",
          str(upd.get("Title")))
    check("удаление статьи", client.delete_doc(12).get("deleted") is True)
    # restore
    res = client.restore_revision(101)
    check("восстановление ревизии", res.get("doc", {}).get("ID") == 10,
          str(res))


# ==========================================================================
# 2. chat_parser: грамматика «док …»
# ==========================================================================
def test_parser() -> None:
    print("[2] chat_parser")
    from chat_parser import parse_docsweb, mask_docsweb_password, parse

    cases = [
        ("док", {"cmd": "help"}),
        ("док help", {"cmd": "help"}),
        ("док вход admin pass", {"cmd": "login", "login": "admin",
                                 "password": "pass"}),
        # логин с пробелами — обязательно в кавычках
        ("док вход \"Ghjrjamtd Д.В.\" пароль",
         {"cmd": "login", "login": "Ghjrjamtd Д.В.", "password": "пароль"}),
        ("док вход 'Ghjrjamtd Д.В.' пароль",
         {"cmd": "login", "login": "Ghjrjamtd Д.В.", "password": "пароль"}),
        ("док вход «Ghjrjamtd Д.В.» пароль",
         {"cmd": "login", "login": "Ghjrjamtd Д.В.", "password": "пароль"}),
        ("док вход \"Ghjrjamtd Д.В.\" пароль с пробелами",
         {"cmd": "login", "login": "Ghjrjamtd Д.В.",
          "password": "пароль с пробелами"}),
        ("док выход", {"cmd": "logout"}),
        ("док сервер", {"cmd": "server"}),
        ("док программы", {"cmd": "programs", "search": ""}),
        ("док программы 5", {"cmd": "programs", "search": "5"}),
        ("док статьи", {"cmd": "docs", "program_ref": "", "kind": None}),
        ("док статьи 3 техническая", {"cmd": "docs", "program_ref": "3",
                                      "kind": "tech"}),
        ("док статья 42", {"cmd": "doc", "doc_id": 42}),
        ("док поиск главная", {"cmd": "search", "q": "главная",
                               "program_ref": "", "kind": None}),
        ("док ревизии 42", {"cmd": "revisions", "doc_id": 42}),
        ("док ревизия 17", {"cmd": "revision", "rev_id": 17}),
        ("док история 1", {"cmd": "history", "program_ref": "1"}),
        ("док история добавить 1 Текст записи", {"cmd": "history_add",
                                                  "program_ref": "1",
                                                  "text": "Текст записи"}),
        ("док экспорт статья 42 pdf", {"cmd": "export_doc", "doc_id": 42,
                                       "fmt": "pdf"}),
        ("док экспорт программа 3 docx техническая",
         {"cmd": "export_program", "program_ref": "3", "fmt": "docx"}),
        ("док команды", {"cmd": "command_list"}),
        ("док команда создать журнал история $1",
         {"cmd": "command_create", "name": "журнал",
          "command": "история $1"}),
        ("док команда журнал 5", {"cmd": "command_run", "name": "журнал",
                                  "args": "5"}),
        ("документация сервер", {"cmd": "server"}),
        ("docs server", {"cmd": "server"}),
    ]
    for text, expect in cases:
        got = parse_docsweb(text)
        params = (got or {}).get("params") or {}
        bad = [f"{k}={params.get(k)!r} (ожидалось {v!r})"
               for k, v in expect.items() if params.get(k) != v]
        check(f"грамматика: «{text}»", not bad, "; ".join(bad)
              or str(params))

    # создать/изменить: пары значений
    got = parse_docsweb("док создать Новая статья slug=novoe программ=2 "
                        "вид=техническая раздел=Общее текст=Содержимое статьи")
    p = got["params"]
    check("создать: заголовок/пары",
          p.get("title") == "Новая" and p.get("args", {}).get("slug")
          == "novoe" and p.get("args", {}).get("программ") == "2",
          str(p))
    got = parse_docsweb("док изменить 42 текст=Новый текст статьи")
    p = got["params"]
    check("изменить: текст с пробелами",
          p.get("doc_id") == 42 and p.get("args", {}).get("content")
          == "Новый текст статьи", str(p))

    # маскирование пароля
    masked = mask_docsweb_password("док вход admin supersecret")
    check("маскирование пароля «док вход»", masked == "док вход admin ***",
          masked)
    masked = mask_docsweb_password('док вход "Ghjrjamtd Д.В." supersecret')
    check("маскирование: логин в кавычках не тронут",
          masked == 'док вход "Ghjrjamtd Д.В." ***', masked)
    masked = mask_docsweb_password("док вход «Ghjrjamtd Д.В.» supersecret")
    check("маскирование: логин в «ёлочках» не тронут",
          masked == "док вход «Ghjrjamtd Д.В.» ***", masked)
    check("маскирование не трогает другие команды",
          mask_docsweb_password("док программы") == "док программы")

    # старые команды бота не конфликтуют
    for text in ("спецификация РК507-98.415М-220", "статистика мск 456",
                 "протокол pdf мск 456", "список спецификаций",
                 "интервал -30...60 step 5"):
        check(f"не команда режима: «{text}»",
              parse_docsweb(text) is None)
    check("parse() отдаёт intent docsweb",
          parse("док сервер")["intent"] == "docsweb")
    check("parse() отдаёт прежний intent",
          parse("спецификация РК411")["intent"] != "docsweb")


# ==========================================================================
# 3. docsweb_commands
# ==========================================================================
def test_commands() -> None:
    print("[3] docsweb_commands")
    import docsweb_commands as C

    params = C.extract_params("история $1 поиск $текст $1")
    check("параметры: $1/$имя без дублей",
          [p["name"] for p in params] == ["1", "текст"], str(params))

    rendered, errors = C.render_command("история $1 поиск $текст",
                                        {"1": "5", "текст": " главная"})
    check("подстановка значений", rendered == "история 5 поиск  главная"
          and not errors, rendered)
    rendered, errors = C.render_command("история $1", {})
    check("нет значения -> ошибка", not rendered and errors,
          str(errors))

    values, errors = C.parse_args("5 главная",
                                  C.extract_params("история $1 поиск $текст"))
    check("позиционные значения", values == {"1": "5", "текст": "главная"}
          and not errors, str(values))
    values, errors = C.parse_args("текст=главная",
                                  C.extract_params("поиск $текст"))
    check("именованные значения", values == {"текст": "главная"}
          and not errors, str(values))

    res = C.create("журнал", "история $1", created_by="chief")
    check("создание команды", res["ok"] and res["command"]["name"] == "журнал",
          str(res))
    res = C.create("журнал", "история $1")
    check("перезапись команды", res["ok"] and "перезаписана" in res["msg"],
          res["msg"])
    res = C.create("bad name", "история")
    check("некорректное имя отклонено", not res["ok"], res["msg"])
    res = C.create("с_префиксом", "док история 5")
    check("тело с префиксом «док» отклонено", not res["ok"], res["msg"])

    cmd, cands = C.find("жур")
    check("поиск по префиксу", cmd and cmd["name"] == "журнал", str(cmd))
    items = C.list_commands()
    check("список команд", len(items) == 1, str(items))
    C.mark_used("журнал")
    check("счётчик запусков", C.get("журнал")["uses"] == 1,
          str(C.get("журнал")))
    res = C.delete("журнал")
    check("удаление команды", res["ok"] and C.find("журнал")[0] is None,
          str(res))


# ==========================================================================
# 4. docsweb_service
# ==========================================================================
def test_service() -> None:
    print("[4] docsweb_service")
    import docsweb_service as S

    S._sessions.clear()
    S._failed_logins.clear()
    check("сессия отсутствует", S.session_info("u1") is None)
    try:
        S.require_session("u1")
        check("require_session без входа -> NotAuthorized", False)
    except S.NotAuthorized:
        check("require_session без входа -> NotAuthorized", True)

    # вход: лимит неудачных попыток
    with mock.patch("auth_service.authenticate_admin",
                    return_value={"ok": False,
                                  "error": "Неверный логин или пароль"}):
        for i in range(S._LOGIN_MAX_PER_MINUTE):
            res = S.op_login("u1", "op", "admin", "bad")
            check(f"неудачный вход #{i + 1} отклонён", not res["ok"])
        res = S.op_login("u1", "op", "admin", "bad")
        check("лимит: 6-я попытка блокируется",
              "Слишком много" in res["msg"], res["msg"])
    # удачный вход под другим логином не заблокирован лимитом первого
    with mock.patch("auth_service.authenticate_admin",
                    return_value={"ok": True, "mode": "db", "username":
                                  "chief", "role": "Администратор"}):
        res = S.op_login("u2", "op", "chief", "good")
        check("успешный вход при активном лимите другого логина",
              res["ok"], res["msg"])
    sess = S.session_info("u2")
    check("сессия создана", sess and sess["username"] == "chief", str(sess))

    # подсказка про кавычки: логин с пробелом ввели без кавычек — в пароле
    # остался пробел («док вход Ghjrjamtd Д.В. пароль» -> login=Ghjrjamtd,
    # password=«Д.В. пароль»)
    with mock.patch("auth_service.authenticate_admin",
                    return_value={"ok": False,
                                  "error": "Неверный логин или пароль"}):
        res = S.op_login("u7", "op", "Ghjrjamtd", "Д.В. пароль")
        check("подсказка про кавычки при пробеле в пароле",
              "в кавычки" in res["msg"] and "Ghjrjamtd Д.В." in res["msg"],
              res["msg"])

    # клиент поднимаем на заглушке
    from docsweb_client import DocsWebClient
    S._client = DocsWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot",
                              "svc-pass")

    res = S.op_server("u2")
    check("док сервер", res["ok"] and "1.9.9" in res["msg"], res["msg"])
    res = S.op_programs("u2", "")
    check("док программы: список", res["ok"] and "DashBoard_New" in res["msg"],
          res["msg"])
    res = S.op_programs("u2", "1")
    check("док программы: карточка по ID",
          res["ok"] and "DashBoard_New" in res["msg"], res["msg"])
    res = S.op_programs("u2", "zzz")
    check("док программы: не найдено",
          res.get("ok") and "не найдено" in res["msg"], res["msg"])
    res = S.op_docs("u2", "1", None)
    check("док статьи программы", res["ok"] and "Главная страница"
          in res["msg"], res["msg"])
    res = S.op_docs("u2", "1", "tech")
    check("док статьи: фильтр вида", res["ok"] and "Обработка данных"
          in res["msg"], res["msg"])
    res = S.op_doc_show("u2", 10)
    check("док статья: карточка", res["ok"] and "Главная страница"
          in res["msg"], res["msg"])
    res = S.op_doc_show("u2", 11)       # большой текст -> PDF
    check("док статья: большой текст -> PDF-файл",
          res.get("ok") and res.get("file") and
          os.path.isfile(res["file"]), str(res.get("msg"))[:100])
    if res.get("file") and os.path.isfile(res["file"]):
        os.remove(res["file"])
    res = S.op_search("u2", "главная")
    check("док поиск", res["ok"] and "Главная страница" in res["msg"],
          res["msg"])
    res = S.op_revisions("u2", 10)
    check("док ревизии", res["ok"] and "№2" in res["msg"], res["msg"])
    res = S.op_revision_show("u2", 101)
    check("док ревизия: текст", res["ok"] and "v1" in res["msg"],
          res["msg"])
    res = S.op_history("u2", "1")
    check("док история", res["ok"] and "режим SQL" in res["msg"], res["msg"])

    # подтверждения опасных операций
    res = S.op_history_add("u2", "1", "Добавлена статья X")
    check("док история добавить -> подтверждение",
          "confirm" in res and "Добавить запись" in res["confirm"]["preview"],
          str(res))
    res2 = S.op_apply_confirm("u2", res["confirm"])
    check("подтверждение выполнено",
          res2["ok"] and ("запись добавлена" in res2["msg"].lower()
                          or "ID 77" in res2["msg"]), res2["msg"])
    check("история дошла до сервера",
          any(t == "Добавлена статья X" for _, t in
              _STATE["history_added"]), str(_STATE["history_added"]))

    res = S.op_doc_create("u2", {"title": "Новая статья", "slug": "novoe",
                                  "программ": "2", "вид": "техническая",
                                  "content": "текст"})
    check("док создать -> подтверждение",
          "confirm" in res and "Создать статью" in res["confirm"]["preview"],
          str(res))
    res2 = S.op_apply_confirm("u2", res["confirm"])
    check("док создать выполнено", res2["ok"], res2["msg"])

    res = S.op_doc_update("u2", 10, {"текст": "Обновлённый текст"})
    check("док изменить -> подтверждение с дифом",
          "confirm" in res and "текст:" in res["confirm"]["preview"],
          str(res))
    res2 = S.op_apply_confirm("u2", res["confirm"])
    check("док изменить выполнено", res2["ok"], res2["msg"])

    res = S.op_doc_delete("u2", 10)
    check("док удалить -> подтверждение",
          "confirm" in res and "УДАЛИТЬ" in res["confirm"]["preview"],
          str(res))
    res2 = S.op_apply_confirm("u2", res["confirm"])
    check("док удалить выполнено", res2["ok"], res2["msg"])
    check("статья удалена на сервере", 10 in _STATE["deleted"],
          str(_STATE["deleted"]))

    res = S.op_revision_restore("u2", 101)
    check("док вернуть -> подтверждение", "confirm" in res, str(res))
    res2 = S.op_apply_confirm("u2", res["confirm"])
    check("док вернуть выполнено", res2["ok"], res2["msg"])
    check("ревизия восстановлена на сервере", 101 in _STATE["restored"],
          str(_STATE["restored"]))

    # экспорт
    res = S.op_export_doc("u2", 11, "docx")
    check("док экспорт статья: файл",
          res.get("ok") and res.get("file") and os.path.isfile(res["file"]),
          str(res.get("msg")))
    if res.get("file") and os.path.isfile(res["file"]):
        os.remove(res["file"])
    res = S.op_export_program("u2", "1", "pdf")
    check("док экспорт программа: файл",
          res.get("ok") and res.get("file") and os.path.isfile(res["file"]),
          str(res.get("msg")))
    if res.get("file") and os.path.isfile(res["file"]):
        os.remove(res["file"])

    # сохранённые команды
    res = S.op_command_create("u2", "журнал", "история $1")
    check("док команда создать", res["ok"], res["msg"])
    res = S.op_command_run("u2", "журнал", "1")
    check("док команда: запуск разворачивает тело",
          res["ok"] and res["run"] == "история 1", str(res))
    res = S.op_command_run("u2", "журнал", "")
    check("док команда: не задано значение", not res["ok"], res["msg"])
    res = S.op_command_list("u2")
    check("док команды: список", res["ok"] and "журнал" in res["msg"],
          res["msg"])
    res = S.op_command_delete("u2", "журнал")
    check("док команда удалить", res["ok"], res["msg"])

    # фолбэк-вход без БД (DOCSWEB_ADMIN_PASSWORD)
    S._sessions.clear()
    S._failed_logins.clear()               # «другая минута» — лимит сброшен
    with mock.patch("db.get_engine", return_value=None), \
            mock.patch.dict(os.environ, {"DOCSWEB_ADMIN_PASSWORD":
                                         "envpass"}):
        res = S.op_login("u4", "op", "admin", "envpass")
        check("фолбэк-вход по DOCSWEB_ADMIN_PASSWORD", res["ok"], res["msg"])
        check("роль локального доступа",
              "Администратор" in S.session_info("u4")["role"])
        res = S.op_login("u5", "op", "admin", "wrong")
        check("фолбэк: неверный пароль отклонён", not res["ok"])
    with mock.patch("db.get_engine", return_value=None), \
            mock.patch.dict(os.environ, {"DOCSWEB_ADMIN_PASSWORD": ""}):
        res = S.op_login("u6", "op", "admin", "whatever")
        check("фолбэк без пароля в .env невозможен", not res["ok"]
              and "DOCSWEB_ADMIN_PASSWORD" in res["msg"], res["msg"])

    # выход
    res = S.op_logout("u2")
    check("док выход", res["ok"] and S.session_info("u2") is None)


# ==========================================================================
# 5. handlers: закрытый режим -> вход -> подтверждение
# ==========================================================================
class _FakeRc:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.files: list[tuple[str, str]] = []

    def send_message(self, room_id, text):
        self.sent.append(text)

    def send_long(self, room_id, text):
        self.sent.append(text)

    def upload_file(self, room_id, path, message=""):
        self.files.append((path, message))


def test_handlers() -> None:
    print("[5] handlers")
    from handlers import CommandHandler
    from rc_client import Incoming

    import docsweb_service as S
    S._sessions.clear()
    S._failed_logins.clear()

    from docsweb_client import DocsWebClient
    S._client = DocsWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot",
                              "svc-pass")

    fake = _FakeRc()
    h = CommandHandler(fake)  # type: ignore[arg-type]

    def _send(text: str, uid: str = "u1", msg_id: str = "m") -> None:
        fake.sent.clear()
        inc = Incoming(room_id="r1", room_type="dm", room_name="op",
                       user_id=uid, username="op", text=text,
                       ts="2025-01-01T00:00:00Z", mentioned_bot=False,
                       msg_id=f"{msg_id}-{_send.n}")
        _send.n += 1
        h.handle(inc)      # полный цикл: дедупликация + телеметрия
    _send.n = 0

    _send("док программы")
    check("без входа режим закрыт",
          any("Режим документации закрыт" in t for t in fake.sent),
          str(fake.sent))
    _send("док help")
    check("справка доступна без входа",
          any("Режим документации" in t for t in fake.sent), str(fake.sent))

    # вход (роль Администратор)
    with mock.patch("auth_service.authenticate_admin",
                    return_value={"ok": True, "mode": "db",
                                  "username": "admin",
                                  "role": "Администратор"}):
        _send("док вход admin secret")
    check("вход в режим",
          any("Режим документации открыт" in t for t in fake.sent),
          str(fake.sent))

    _send("док программы")
    check("док программы после входа",
          any("DashBoard_New" in t for t in fake.sent), str(fake.sent))
    _send("док статья 11")
    check("док статья: большой текст — файл в чат",
          fake.files and any("pdf" in p.lower() for p, _ in fake.files),
          str(fake.files))

    # подтверждение: история добавить -> «да» -> выполнение
    _send("док история добавить 1 Запись из чата")
    check("запрошено подтверждение",
          any("Подтвердите" in t for t in fake.sent), str(fake.sent))
    check("pending docsweb_confirm установлен",
          h._pending.get("r1", {}).get("kind") == "docsweb_confirm")
    _send("да")
    check("после «да» — результат",
          any("запись добавлена" in t.lower() or "ID 77" in t
              for t in fake.sent), str(fake.sent))
    check("pending сброшен", "r1" not in h._pending)
    # отмена (статья 11 жива на заглушке: test_service удаляла 10 и 12)
    _send("док удалить 11")
    _send("нет")
    check("после «нет» — отмена",
          any("Отменено" in t for t in fake.sent), str(fake.sent))
    # не-ответ во время подтверждения
    _send("док изменить 11 текст=Х")
    _send("а это не ответ")
    check("повтор запроса подтверждения",
          any("Ожидаю подтверждение" in t for t in fake.sent),
          str(fake.sent))
    _send("отмена")
    check("«отмена» тоже отменяет",
          any("Отменено" in t or "Выбор отменён" in t for t in fake.sent),
          str(fake.sent))

    # сохранённые команды: создание и запуск
    _send("док команда создать журнал история $1")
    check("команда сохранена",
          any("журнал" in t for t in fake.sent), str(fake.sent))
    _send("док команда журнал 1")
    check("команда запущена",
          any("режим SQL" in t for t in fake.sent), str(fake.sent))

    # маскирование пароля в телеметрии
    logged: list[dict] = []
    with mock.patch.object(h, "_log_engagement_safely",
                           side_effect=lambda inc, text, started: logged.append(
                               {"text": text})), \
            mock.patch("auth_service.authenticate_admin",
                       return_value={"ok": True, "mode": "db",
                                     "username": "admin",
                                     "role": "Администратор"}):
        _send("док вход admin supersecret")
    handle_texts = [e.get("text", "") for e in logged]
    check("пароль не попадает в телеметрию",
          handle_texts and all("supersecret" not in t for t in handle_texts),
          str(handle_texts))

    # выход
    _send("док выход")
    check("док выход в чате",
          any("Режим документации закрыт" in t for t in fake.sent),
          str(fake.sent))


# ==========================================================================
# 6. Веб-консоль: дефолты DOCSWEB_* и endpoint test-docsweb
# ==========================================================================
def test_console() -> None:
    print("[6] Веб-консоль")
    import webapp
    check("ENV_DEFAULTS: DOCSWEB_ENABLED=false",
          webapp.ENV_DEFAULTS.get("DOCSWEB_ENABLED") == "false",
          str(webapp.ENV_DEFAULTS.get("DOCSWEB_ENABLED")))
    check("ENV_DEFAULTS: DOCSWEB_BASE_URL=http://127.0.0.1:8097",
          webapp.ENV_DEFAULTS.get("DOCSWEB_BASE_URL")
          == "http://127.0.0.1:8097",
          str(webapp.ENV_DEFAULTS.get("DOCSWEB_BASE_URL")))
    check("ENV_DEFAULTS: DOCSWEB_LOGIN=admin",
          webapp.ENV_DEFAULTS.get("DOCSWEB_LOGIN") == "admin")
    check("ENV_DEFAULTS: DOCSWEB_PASSWORD=admin",
          webapp.ENV_DEFAULTS.get("DOCSWEB_PASSWORD") == "admin")
    check("ключи DOCSWEB_* в SETTING_KEYS",
          all(k in webapp.SETTING_KEYS for k in
              ("DOCSWEB_ENABLED", "DOCSWEB_BASE_URL", "DOCSWEB_LOGIN",
               "DOCSWEB_PASSWORD", "DOCSWEB_COMMANDS_ENABLED")))
    check("DOCSWEB_PASSWORD в SECRET_KEYS",
          "DOCSWEB_PASSWORD" in webapp.SECRET_KEYS)

    # endpoint POST /api/settings/test-docsweb
    os.environ["WEB_UI_PASSWORD"] = "web-pass"
    from fastapi.testclient import TestClient
    import bot_manager
    with TestClient(webapp.create_app(bot_manager.BotManager())) as tc:
        r = tc.post("/api/auth/login",
                    json={"username": "", "password": "web-pass"})
        check("вход в веб-консоль (env-режим)", r.status_code == 200,
              r.text[:140])
        r = tc.post("/api/settings/test-docsweb", json={"values": {
            "DOCSWEB_BASE_URL": f"http://127.0.0.1:{_PORT}",
            "DOCSWEB_LOGIN": "rocketbot", "DOCSWEB_PASSWORD": "svc-pass"}})
        data = r.json() if r.status_code == 200 else {}
        check("test-docsweb: ok", r.status_code == 200 and data.get("ok"),
              str(data)[:200])
        info = str(data.get("info") or "")
        check("test-docsweb: версия и программы в отчёте",
              "1.9.9" in info and "программ: 3" in info, info)
        r = tc.post("/api/settings/test-docsweb", json={"values": {
            "DOCSWEB_BASE_URL": "http://127.0.0.1:1",
            "DOCSWEB_LOGIN": "rocketbot", "DOCSWEB_PASSWORD": "svc-pass"}})
        data = r.json() if r.status_code == 200 else {}
        check("test-docsweb: недоступный сервер -> ok=false",
              r.status_code == 200 and data.get("ok") is False,
              str(data)[:200])


def main() -> int:
    server = _start_stub()
    print(f"Заглушка Documentation_Editor: http://127.0.0.1:{_PORT}")
    try:
        test_client()
        test_parser()
        test_commands()
        test_service()
        test_handlers()
        test_console()
    except Exception:
        traceback.print_exc()
        _FAILS.append("необработанное исключение")
    finally:
        server.shutdown()
    try:
        os.remove(os.environ["DOCSWEB_COMMANDS_FILE"])
    except OSError:
        pass
    print()
    if _FAILS:
        print(f"ПРОВАЛЕНО ПРОВЕРОК: {len(_FAILS)}")
        for f in _FAILS:
            print("  -", f)
        return 1
    print("Все проверки пройдены.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
