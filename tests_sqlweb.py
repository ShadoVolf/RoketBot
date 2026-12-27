"""Автотесты режима SQL-сервера (Sql-web-client) в чате.

Запуск: python tests_sqlweb.py
Заглушка REST API Sql-web-client поднимается на localhost (http.server) —
реальный сервер Sql-web-client и MySQL не требуются.

Проверяются:
  * SqlWebClient: вход, авто-refresh после 401, подключения, таблицы,
    структура, постраничные строки, изменения, SQL, экспорт, ошибки API;
  * chat_parser: грамматика «sql …», маскирование пароля, несовпадение
    со старыми командами (спецификации/протоколы парсятся как раньше);
  * sqlweb_service: пары «col=знач», форматирование, сессии, лимит попыток,
    подтверждение опасных операций, фолбэк-вход без БД;
  * handlers: закрытый режим без входа, вход, диалог подтверждения.
"""
from __future__ import annotations

import json
import os
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

# --- настройки режима ДО импорта config (SETTINGS читает env один раз) ----
_PORT = 8971
os.environ["SQLWEB_ENABLED"] = "true"
os.environ["SQLWEB_BASE_URL"] = f"http://127.0.0.1:{_PORT}"
os.environ["SQLWEB_LOGIN"] = "rocketbot"
os.environ["SQLWEB_PASSWORD"] = "svc-pass"
os.environ["SQLWEB_PAGE_SIZE"] = "3"
os.environ["SQLWEB_SESSION_HOURS"] = "1"
os.environ["SQLWEB_DEFAULT_CONNECTION_ID"] = "1"   # как в реальном деплое
os.environ["BOT_LOG_LEVEL"] = "ERROR"

_FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    status = "ok" if cond else "ПРОВАЛ"
    line = f"  [{status}] {name}" + (f" — {detail}" if detail and not cond else "")
    print(line)
    if not cond:
        _FAILS.append(f"{name}: {detail}")


# ==========================================================================
# Заглушка REST API Sql-web-client
# ==========================================================================
_USERS = {"rocketbot": "svc-pass"}
_CONNECTIONS = [
    {"id": 1, "name": "Производственная", "kind": "mysql", "params": {},
     "has_password": True, "read_only": False, "min_role": "viewer",
     "created_at": "2025-01-01", "updated_at": "2025-01-01",
     "latest_status": {"checked_at": "2025-01-01", "status": "up",
                       "latency_ms": 12, "error": None}},
    {"id": 2, "name": "Архив (access)", "kind": "mdb", "params": {},
     "has_password": False, "read_only": True, "min_role": "viewer",
     "created_at": "2025-01-02", "updated_at": "2025-01-02",
     "latest_status": {"checked_at": "2025-01-02", "status": "down",
                       "latency_ms": None, "error": "offline"}},
]
_USERS_ROWS = [  # таблица users: 7 строк (страница = 3 строки)
    {"id": 1, "name": "Иванов", "age": 30},
    {"id": 2, "name": "Петров", "age": 41},
    {"id": 3, "name": "Сидорова", "age": 25},
    {"id": 4, "name": "Кузнецов", "age": 37},
    {"id": 5, "name": "Смирнов", "age": 29},
    {"id": 6, "name": "Попова", "age": 33},
    {"id": 7, "name": "Васильев", "age": 52},
]
_COLUMNS = [
    {"name": "id", "data_type": "int", "nullable": False, "primary_key": True,
     "default": None, "max_length": None},
    {"name": "name", "data_type": "varchar", "nullable": True,
     "primary_key": False, "default": None, "max_length": 64},
    {"name": "age", "data_type": "int", "nullable": True,
     "primary_key": False, "default": None, "max_length": None},
]
_STATE = {
    "tokens": {},          # access -> login
    "refresh": {},         # refresh -> login
    "login_calls": 0,
    "refresh_calls": 0,
    "queries": [],         # выполненные SQL
    "query_bodies": [],    # полные тела POST .../query (для проверки limit)
    "changes": [],         # применённые изменения
    "export_calls": 0,
}


def _api_error(code: str, message: str, status: int = 400) -> tuple:
    return status, {"error": {"code": code, "message": message}}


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
        """Логин по access-токену или None (401)."""
        header = self.headers.get("Authorization") or ""
        token = header[7:] if header.startswith("Bearer ") else ""
        return _STATE["tokens"].get(token)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/api/health":
            self._reply(200, {"status": "ok", "app": "sqlweb",
                              "version": "1.9.9", "app_env": "prod",
                              "uptime_seconds": 123.4})
            return
        user = self._auth()
        if user is None:
            self._reply(401, {"error": {"code": "token_expired",
                                        "message": "истёк"}})
            return
        if path == "/api/auth/me":
            self._reply(200, {"id": 9, "login": user, "role": "admin"})
            return
        if path == "/api/queries/limits":
            self._reply(200, {"default_limit": 200, "max_rows": 5000,
                              "default_timeout_ms": 30000,
                              "max_timeout_ms": 120000})
            return
        if path == "/api/connections":
            self._reply(200, _CONNECTIONS)
            return
        if path.startswith("/api/connections/"):
            parts = path.strip("/").split("/")
            cid = int(parts[2])
            if len(parts) == 3:
                conn = next((c for c in _CONNECTIONS if c["id"] == cid), None)
                if conn is None:
                    self._reply(*_api_error("connection_missing", "нет"))
                    return
                self._reply(200, conn)
                return
            if parts[3] == "databases":
                self._reply(200, ["coordinator", "archive"] if cid == 1 else [])
                return
            if parts[3] == "tables":
                self._reply(200, [{"name": "users", "schema": None,
                                   "table_type": "table"},
                                  {"name": "psidata", "schema": None,
                                   "table_type": "table"}])
                return
            if parts[3] == "structure":
                self._reply(200, {
                    "table": "users", "database": None, "schema_name": None,
                    "columns": _COLUMNS, "primary_key": ["id"],
                    "indexes": [{"name": "PRIMARY", "columns": ["id"],
                                 "unique": True, "primary": True}],
                    "ddl": "CREATE TABLE users (id INT PRIMARY KEY, "
                           "name VARCHAR(64), age INT)"})
                return
        self._reply(*_api_error("not_found", f"нет пути {path}", 404))

    def do_POST(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/api/auth/login":
            body = self._json_body()
            _STATE["login_calls"] += 1
            login, password = body.get("login"), body.get("password")
            if _USERS.get(login) != password:
                self._reply(*_api_error("invalid_credentials",
                                        "Неверный логин или пароль", 401))
                return
            acc = f"acc-{_STATE['login_calls']}"
            ref = f"ref-{_STATE['login_calls']}"
            _STATE["tokens"][acc] = login
            _STATE["refresh"][ref] = login
            self._reply(200, {
                "access_token": acc, "refresh_token": ref,
                "token_type": "bearer", "expires_in": 600,
                "user": {"id": 9, "login": login, "role": "admin",
                         "disabled": False}})
            return
        if path == "/api/auth/refresh":
            body = self._json_body()
            _STATE["refresh_calls"] += 1
            login = _STATE["refresh"].get(body.get("refresh_token"))
            if login is None:
                self._reply(*_api_error("invalid_refresh", "сессия отозвана",
                                        401))
                return
            acc = f"acc-r{_STATE['refresh_calls']}"
            ref = f"ref-r{_STATE['refresh_calls']}"
            _STATE["tokens"][acc] = login
            _STATE["refresh"].pop(body.get("refresh_token"), None)
            _STATE["refresh"][ref] = login
            self._reply(200, {
                "access_token": acc, "refresh_token": ref,
                "token_type": "bearer", "expires_in": 600,
                "user": {"id": 9, "login": login, "role": "admin",
                         "disabled": False}})
            return
        user = self._auth()
        if user is None:
            self._reply(401, {"error": {"code": "token_expired",
                                        "message": "истёк"}})
            return
        parts = path.strip("/").split("/")
        if path.startswith("/api/connections/"):
            cid = int(parts[2])
            action = parts[3] if len(parts) > 3 else ""
            body = self._json_body()
            if action == "rows":
                page = int(body.get("page") or 1)
                size = int(body.get("page_size") or 50)
                search = str(body.get("search") or "")
                rows = _USERS_ROWS
                for f in body.get("filters") or []:
                    op, col, val = f.get("op"), f.get("column"), f.get("value")
                    if op == "eq":
                        rows = [r for r in rows
                                if str(r.get(col)) == str(val)]
                    elif op == "contains":
                        rows = [r for r in rows
                                if str(val).lower() in str(r.get(col)).lower()]
                if search:
                    rows = [r for r in rows
                            if search.lower() in json.dumps(r, ensure_ascii=False).lower()]
                start = (page - 1) * size
                self._reply(200, {
                    "table": body.get("table"), "database": None,
                    "columns": _COLUMNS, "primary_key": ["id"],
                    "rows": rows[start:start + size],
                    "total": len(rows), "page": page, "page_size": size,
                    "duration_ms": 7})
                return
            if action == "changes":
                _STATE["changes"].append(body)
                self._reply(200, {
                    "table": body.get("table"),
                    "updated": len(body.get("updates") or []),
                    "inserted": len(body.get("inserts") or []),
                    "deleted": len(body.get("deletes") or []),
                    "duration_ms": 9})
                return
            if action == "query":
                _STATE["queries"].append(body.get("sql"))
                _STATE["query_bodies"].append(body)
                sql = str(body.get("sql") or "")
                if sql.upper().startswith("SELECT"):
                    self._reply(200, {
                        "query_id": "q1", "status": "ok", "kind": "select",
                        "columns": ["id", "name"],
                        "rows": [[1, "Иванов"], [2, "Петров"]],
                        "row_count": 2, "truncated": False,
                        "duration_ms": 5, "message": "", "warning": None})
                else:
                    self._reply(200, {
                        "query_id": "q1", "status": "ok", "kind": "execute",
                        "columns": [], "rows": [], "row_count": 1,
                        "truncated": False, "duration_ms": 4,
                        "message": "OK", "warning": None})
                return
            if action == "script":
                _STATE["queries"].append(body.get("sql"))
                self._reply(200, {
                    "query_id": "s1", "status": "ok",
                    "results": [
                        {"statement_index": 1, "sql": "SELECT 1",
                         "status": "ok", "kind": "select",
                         "columns": ["1"], "rows": [[1]], "row_count": 1,
                         "truncated": False, "duration_ms": 1,
                         "message": "", "error": None},
                        {"statement_index": 2, "sql": "SELECT 2",
                         "status": "ok", "kind": "select",
                         "columns": ["2"], "rows": [[2]], "row_count": 1,
                         "truncated": False, "duration_ms": 1,
                         "message": "", "error": None},
                    ],
                    "total_statements": 2, "executed_statements": 2,
                    "duration_ms": 3, "warning": None})
                return
            if action == "test":
                self._reply(200, {"ok": True, "latency_ms": 8,
                                  "server_version": "8.0.36", "error": None})
                return
            if action == "export":
                fmt = parts[4]
                _STATE["export_calls"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition",
                                 f'attachment; filename="users.{fmt}"')
                data = b"XLSX-bytes" if fmt == "xlsx" else b"csv-bytes"
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
        self._reply(*_api_error("not_found", f"нет пути {path}", 404))


def _start_stub() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", _PORT), _Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ==========================================================================
# 1. SqlWebClient
# ==========================================================================
def test_client() -> None:
    print("[1] SqlWebClient")
    import sqlweb_client
    from sqlweb_client import SqlWebClient, SqlWebError

    c = SqlWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot", "svc-pass")
    health = c.health()
    check("health: версия сервера", health.get("version") == "1.9.9",
          str(health))
    me = c.me()
    check("me: роль admin", me.get("role") == "admin", str(me))
    conns = c.connections()
    check("подключения: 2 шт", len(conns) == 2, str(conns))
    check("подключение 1 доступно", conns[0]["latest_status"]["status"] == "up")
    dbs = c.databases(1)
    check("базы подключения", dbs == ["coordinator", "archive"], str(dbs))
    tables = c.tables(1)
    check("таблицы: users/psidata",
          [t["name"] for t in tables] == ["users", "psidata"], str(tables))
    struct = c.structure(1, "users")
    check("структура: PK id", struct["primary_key"] == ["id"], str(struct))
    check("структура: DDL есть",
          struct["ddl"].startswith("CREATE TABLE users"))

    page1 = c.rows(1, "users", page=1)
    check("строки стр.1: 3 из 7", len(page1["rows"]) == 3
          and page1["total"] == 7, str(page1))
    page3 = c.rows(1, "users", page=3)
    check("строки стр.3: последняя строка id=7",
          page3["rows"][-1]["id"] == 7, str(page3["rows"]))
    found = c.rows(1, "users", search="Петров")
    check("поиск в таблице", found["total"] == 1
          and found["rows"][0]["name"] == "Петров", str(found))
    sorted_rows = c.rows(1, "users", page=2,
                         sort=[{"column": "age", "direction": "desc"}])
    check("сортировка передана", sorted_rows["page"] == 2)

    sel = c.query(1, "SELECT id, name FROM users")
    check("SQL SELECT: kind/строки",
          sel["kind"] == "select" and sel["row_count"] == 2, str(sel))
    upd = c.query(1, "UPDATE users SET age=31 WHERE id=1")
    check("SQL UPDATE: затронуто 1", upd["kind"] == "execute"
          and upd["row_count"] == 1, str(upd))
    check("SQL записан в историю", len(_STATE["queries"]) == 2)
    script = c.script(1, "SELECT 1; SELECT 2")
    check("скрипт: 2 оператора", script["executed_statements"] == 2,
          str(script))

    res = c.changes(1, "users",
                    updates=[{"key": {"id": 1}, "values": {"age": 31}}])
    check("изменение строки: updated=1", res["updated"] == 1, str(res))
    data = c.export(1, "users", "xlsx")
    check("экспорт xlsx", data == b"XLSX-bytes" and _STATE["export_calls"] == 1)
    data = c.export(1, "users", "csv")
    check("экспорт csv", data == b"csv-bytes")

    # --- авто-refresh: просроченный access -> 401 -> refresh -> повтор
    login_calls_before = _STATE["login_calls"]
    c._access = "acc-expired"
    me2 = c.me()
    check("авто-refresh после 401", me2.get("login") == "rocketbot")
    check("повторного входа не было (refresh)",
          _STATE["login_calls"] == login_calls_before)

    # --- ошибка API -> SqlWebError с текстом сервера
    try:
        c.connection(999)          # несуществующее подключение -> 400
        check("ошибка API -> исключение", False)
    except SqlWebError:
        check("ошибка API -> исключение", True)
    # нет соединения -> SqlWebError
    bad = SqlWebClient("http://127.0.0.1:1", "rocketbot", "svc-pass", timeout=1)
    try:
        bad.connections()
        check("нет соединения -> SqlWebError", False)
    except SqlWebError as e:
        check("нет соединения -> SqlWebError", "недоступен" in str(e))
    # неверный логин сервисной учётки
    bad2 = SqlWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot", "wrong")
    try:
        bad2.connections()
        check("неверный пароль сервисной учётки -> SqlWebError", False)
    except SqlWebError as e:
        check("неверный пароль сервисной учётки -> SqlWebError",
              "Неверный" in str(e) or "пароль" in str(e).lower(), str(e))
    # некорректный base_url
    try:
        SqlWebClient("ftp://x", "a", "b")
        check("base_url без http -> SqlWebError", False)
    except SqlWebError:
        check("base_url без http -> SqlWebError", True)


# ==========================================================================
# 2. chat_parser: грамматика «sql …» + маскирование
# ==========================================================================
def test_parser() -> None:
    print("[2] chat_parser")
    from chat_parser import mask_password, parse, parse_sqlweb

    cases = [
        ("sql", "help", {}),
        ("sql help", "help", {}),
        ("sql фигня", "help", {}),
        ("sql вход admin s3cret", "login",
         {"login": "admin", "password": "s3cret"}),
        ('sql вход "Прокофьев Д.В." s3cret', "login",
         {"login": "Прокофьев Д.В.", "password": "s3cret"}),
        ("sql вход 'Прокофьев Д.В.' s3cret with spaces", "login",
         {"login": "Прокофьев Д.В.", "password": "s3cret with spaces"}),
        ("sql вход admin", "login", {"login": "admin", "password": ""}),
        ("sql выход", "logout", {}),
        ("sql кто", "who", {}),
        ("sql сервер", "server", {}),
        ("sql подключения", "connections", {}),
        ("sql базы", "databases", {}),
        ("sql базы 2", "databases", {"num": 2}),
        ("sql таблицы", "tables", {}),
        ("sql таблицы 1", "tables", {"num": 1, "search": ""}),
        ("sql таблицы 1 база arch", "tables",
         {"num": 1, "database": "arch", "search": ""}),
        ("sql таблицы поиск psi", "tables", {"search": "psi"}),
        ("sql структура users", "structure", {"table": "users"}),
        ("sql структура 2 users база arch", "structure",
         {"num": 2, "table": "users", "database": "arch"}),
        ("sql строки users", "rows", {"table": "users", "page": 1}),
        ("sql строки 1 users стр 3 искать РК сорт age:desc",
         "rows",
         {"num": 1, "table": "users", "page": 3, "search": "РК",
          "sort": [{"column": "age", "direction": "desc"}]}),
        ("sql далее", "next", {}),
        ("sql назад", "prev", {}),
        ("sql найти users Петров", "search",
         {"table": "users", "search": "Петров"}),
        ("sql запрос SELECT 1", "query", {"sql": "SELECT 1"}),
        ("sql скрипт SELECT 1; SELECT 2", "script",
         {"sql": "SELECT 1; SELECT 2"}),
        ("sql добавить users name=Иван, age=30", "insert",
         {"table": "users", "pairs": "name=Иван, age=30"}),
        ("sql изменить users 5 age=31; name=Пётр", "update",
         {"table": "users", "key": "5", "pairs": "age=31; name=Пётр"}),
        ("sql удалить users 5", "delete", {"table": "users", "key": "5"}),
        ("sql удалить таблицу tmp_x", "drop", {"table": "tmp_x"}),
        ("sql опустошить users", "truncate", {"table": "users"}),
        ("sql экспорт xlsx users", "export",
         {"fmt": "xlsx", "table": "users", "search": ""}),
        ("sql экспорт csv 1 users искать РК", "export",
         {"num": 1, "fmt": "csv", "table": "users", "search": "РК"}),
    ]
    for text, cmd, expected in cases:
        parsed = parse(text)
        ok = parsed is not None and parsed.get("intent") == "sqlweb" \
            and parsed.get("params", {}).get("cmd") == cmd
        params = (parsed or {}).get("params") or {}
        for k, v in expected.items():
            ok = ok and params.get(k) == v
        check(f"парсер: {text!r} -> {cmd}", ok, str(parsed))

    # старые команды не тронуты
    r = parse("спецификация РК507-98.415М-220")
    check("старые команды: спецификация",
          r and r["intent"] == "spec_show", str(r))
    r = parse("статистика мск 456 по FL")
    check("старые команды: статистика", r and r["intent"] == "stat", str(r))
    r = parse("help")
    check("старые команды: help", r and r["intent"] == "help", str(r))
    check("не-sql текст не попадает в sqlweb", parse_sqlweb("привет") is None)

    # маскирование пароля
    check("маска: пароль скрыт",
          mask_password("sql вход admin s3cret") == "sql вход admin ***",
          mask_password("sql вход admin s3cret"))
    check("маска: пароль с пробелами",
          mask_password("sql вход admin s3cret 45") == "sql вход admin ***",
          mask_password("sql вход admin s3cret 45"))
    check("маска: логин с пробелами сохраняется целиком",
          mask_password('sql вход "Прокофьев Д.В." s3cret') ==
          'sql вход "Прокофьев Д.В." ***',
          mask_password('sql вход "Прокофьев Д.В." s3cret'))
    check("маска: без пароля не меняется",
          mask_password("sql вход admin") == "sql вход admin")
    check("маска: чужой текст не меняется",
          mask_password("статистика мск 456") == "статистика мск 456")


# ==========================================================================
# 3. sqlweb_service
# ==========================================================================
def test_service() -> None:
    print("[3] sqlweb_service")
    import sqlweb_service as S

    # пары «col=знач»
    pairs = S.parse_pairs("name=Иван, age=30; city='Москва'; active=true, "
                          "note=NULL, x=12.5")
    check("пары: строки/числа/типы",
          pairs == {"name": "Иван", "age": 30, "city": "Москва",
                    "active": True, "note": None, "x": 12.5}, str(pairs))

    # сессии: без входа доступ закрыт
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
                    return_value={"ok": False, "error": "Неверный логин или пароль"}):
        for i in range(S._LOGIN_MAX_PER_MINUTE):
            res = S.op_login("u1", "op", "admin", "bad")
            check(f"неудачный вход #{i + 1} отклонён", not res["ok"])
        res = S.op_login("u1", "op", "admin", "bad")
        check("лимит: 6-я попытка блокируется",
              "Слишком много" in res["msg"], res["msg"])
    # удачный вход под другим логином не заблокирован лимитом первого
    with mock.patch("auth_service.authenticate_admin",
                    return_value={"ok": True, "mode": "db", "username": "chief",
                                  "role": "Администратор"}):
        res = S.op_login("u2", "op", "chief", "good")
        check("успешный вход при активном лимите другого логина",
              res["ok"], res["msg"])
    sess = S.session_info("u2")
    check("сессия создана", sess and sess["username"] == "chief", str(sess))
    check("роль Администратор", bool(sess) and sess["role"] == "Администратор")

    # клиент поднимаем на заглушке
    from sqlweb_client import SqlWebClient
    S._client = SqlWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot", "svc-pass")

    res = S.op_server("u2")
    check("sql сервер", res["ok"] and "1.9.9" in res["msg"], res["msg"])
    res = S.op_connections("u2")
    check("sql подключения", res["ok"] and "Производственная" in res["msg"],
          res["msg"])
    res = S.op_databases("u2", 1)
    check("sql базы 1", res["ok"] and "coordinator" in res["msg"], res["msg"])
    res = S.op_tables("u2", None, "", "psi")
    check("sql таблицы поиск", res["ok"] and "psidata" in res["msg"], res["msg"])
    sess = S.session_info("u2")
    check("кэш подключений сохранён", len(sess["conn_cache"]) == 2, str(sess))
    res = S.op_structure("u2", 1, "users")
    check("sql структура", res["ok"] and "CREATE TABLE users" in res["msg"],
          res["msg"])
    res = S.op_rows("u2", 1, "users")
    check("sql строки: страница 1", res["ok"] and "страница 1 из 3" in res["msg"],
          res["msg"])
    res = S.op_rows_nav("u2", +1)
    check("sql далее", res["ok"] and "страница 2 из 3" in res["msg"], res["msg"])
    res = S.op_rows_nav("u2", -1)
    check("sql назад", res["ok"] and "страница 1 из 3" in res["msg"], res["msg"])
    try:
        S.op_rows_nav("u3", +1)
        check("sql далее без сессии -> NotAuthorized", False)
    except S.NotAuthorized:
        check("sql далее без сессии -> NotAuthorized", True)

    # SELECT выполняется сразу
    res = S.op_query("u2", 1, "SELECT id, name FROM users")
    check("sql запрос SELECT", res["ok"] and "Иванов" in res["msg"], res["msg"])
    # изменяющий SQL требует подтверждения
    res = S.op_query("u2", 1, "UPDATE users SET age=31 WHERE id=1")
    check("sql запрос UPDATE -> подтверждение",
          not res["ok"] and "confirm" in res, str(res))
    res2 = S.op_apply_confirm("u2", res["confirm"])
    check("подтверждение выполнено",
          res2["ok"] and "Затронуто строк: 1" in res2["msg"], res2["msg"])
    check("SQL дошёл до сервера",
          any("UPDATE users" in q for q in _STATE["queries"]),
          str(_STATE["queries"]))
    # DELETE без WHERE — то же самое
    res = S.op_script("u2", 1, "DELETE FROM users")
    check("sql скрипт DELETE -> подтверждение", "confirm" in res, str(res))

    # изменение строки: показывается диф, потом подтверждение
    res = S.op_update("u2", 1, "users", "2", "age=42")
    check("sql изменить -> подтверждение с дифом",
          "confirm" in res and "41 -> 42" in res["confirm"]["preview"],
          str(res))
    res2 = S.op_apply_confirm("u2", res["confirm"])
    check("sql изменить выполнено", res2["ok"] and "обновлено 1" in res2["msg"],
          res2["msg"])
    # несуществующий ключ
    res = S.op_update("u2", 1, "users", "99", "age=42")
    check("sql изменить: ключ не найден", not res["ok"]
          and "не найдена" in res["msg"], res["msg"])
    # вставка
    res = S.op_insert("u2", 1, "users", "name=Новый, age=20")
    check("sql добавить -> подтверждение",
          "confirm" in res and "name = Новый" in res["confirm"]["preview"],
          str(res))
    res2 = S.op_apply_confirm("u2", res["confirm"])
    check("sql добавить выполнено", res2["ok"] and "добавлено 1" in res2["msg"],
          res2["msg"])
    # удаление строки
    res = S.op_delete("u2", 1, "users", "3")
    check("sql удалить -> подтверждение", "confirm" in res
          and "Сидорова" in res["confirm"]["preview"], str(res))
    # опустошение/удаление таблицы
    res = S.op_truncate("u2", 1, "users")
    check("sql опустошить -> подтверждение", "confirm" in res
          and "ВСЕ строки" in res["confirm"]["preview"], str(res))
    res2 = S.op_apply_confirm("u2", res["confirm"])
    check("truncate выполнен", res2["ok"] and "опустошена" in res2["msg"],
          res2["msg"])
    res = S.op_drop_table("u2", 1, "tmp_x")
    check("sql удалить таблицу -> подтверждение", "confirm" in res, str(res))

    # экспорт
    res = S.op_export("u2", 1, "users", "xlsx")
    check("sql экспорт: файл сохранён", res["ok"] and res.get("file")
          and os.path.isfile(res["file"]), str(res))
    if res.get("file") and os.path.isfile(res["file"]):
        os.remove(res["file"])

    # фолбэк-вход без БД (SQLWEB_ADMIN_PASSWORD)
    S._sessions.clear()
    S._failed_logins.clear()               # «другая минута» — лимит сброшен
    with mock.patch("db.get_engine", return_value=None), \
            mock.patch.dict(os.environ, {"SQLWEB_ADMIN_PASSWORD": "envpass"}):
        res = S.op_login("u4", "op", "admin", "envpass")
        check("фолбэк-вход по SQLWEB_ADMIN_PASSWORD", res["ok"], res["msg"])
        check("роль локального доступа",
              "Администратор" in S.session_info("u4")["role"])
        res = S.op_login("u5", "op", "admin", "wrong")
        check("фолбэк: неверный пароль отклонён", not res["ok"])
    with mock.patch("db.get_engine", return_value=None), \
            mock.patch.dict(os.environ, {"SQLWEB_ADMIN_PASSWORD": ""}):
        res = S.op_login("u6", "op", "admin", "whatever")
        check("фолбэк без пароля в .env невозможен", not res["ok"]
              and "SQLWEB_ADMIN_PASSWORD" in res["msg"], res["msg"])

    # форматирование: строки/запрос
    page = {"table": "users", "database": None,
            "columns": _COLUMNS, "primary_key": ["id"],
            "rows": _USERS_ROWS[:3], "total": 7, "page": 1, "page_size": 3,
            "duration_ms": 7}
    txt = S.format_rows_page(page, {"page": 1, "page_size": 3})
    check("формат строк: заголовок/ключ/листание",
          all(x in txt for x in ("страница 1 из 3", "Иванов", "sql далее",
                                 "первый столбец")) and "```" in txt, txt)
    qres = {"query_id": "q", "status": "ok", "kind": "select",
            "columns": ["id", "name"], "rows": [[1, "Иванов"]],
            "row_count": 1, "truncated": True, "duration_ms": 5,
            "message": "", "warning": None}
    txt = S.format_query_result(qres, "SELECT ...")
    check("формат SELECT: обрезка подсвечена",
          "обрезан лимитом" in txt and "Иванов" in txt, txt)

    # выход
    res = S.op_logout("u2")
    check("sql выход", res["ok"] and S.session_info("u2") is None)


# ==========================================================================
# 4. handlers: закрытый режим -> вход -> подтверждение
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
    print("[4] handlers")
    from handlers import CommandHandler
    from rc_client import Incoming

    import sqlweb_service as S
    S._sessions.clear()
    S._failed_logins.clear()

    from sqlweb_client import SqlWebClient
    S._client = SqlWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot", "svc-pass")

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

    _send("sql таблицы")
    check("без входа режим закрыт",
          any("Режим SQL закрыт" in t for t in fake.sent), str(fake.sent))
    _send("sql help")
    check("справка доступна без входа",
          any("Режим SQL-сервера" in t for t in fake.sent), str(fake.sent))

    # вход (роль Администратор)
    with mock.patch("auth_service.authenticate_admin",
                    return_value={"ok": True, "mode": "db",
                                  "username": "admin",
                                  "role": "Администратор"}):
        _send("sql вход admin secret")
    check("вход в режим", any("Режим SQL открыт" in t for t in fake.sent),
          str(fake.sent))

    _send("sql подключения")
    check("sql подключения после входа",
          any("Производственная" in t for t in fake.sent), str(fake.sent))
    _send("sql строки users")
    check("sql строки после входа",
          any("Иванов" in t for t in fake.sent), str(fake.sent))
    _send("sql далее")
    check("sql далее листает",
          any("страница 2" in t for t in fake.sent), str(fake.sent))

    # подтверждение: UPDATE -> «да» -> выполнение
    _send("sql запрос UPDATE users SET age=31 WHERE id=1")
    check("запрошено подтверждение",
          any("Подтвердите" in t for t in fake.sent), str(fake.sent))
    check("pending sql_confirm установлен",
          h._pending.get("r1", {}).get("kind") == "sql_confirm")
    _send("да")
    check("после «да» — результат",
          any("Затронуто строк: 1" in t for t in fake.sent), str(fake.sent))
    check("pending сброшен", "r1" not in h._pending)
    # отмена
    _send("sql опустошить users")
    _send("нет")
    check("после «нет» — отмена",
          any("Отменено" in t for t in fake.sent), str(fake.sent))
    # не-ответ во время подтверждения
    _send("sql запрос DELETE FROM users WHERE id=2")
    _send("а это не ответ")
    check("повтор запроса подтверждения",
          any("Ожидаю подтверждение" in t for t in fake.sent), str(fake.sent))
    _send("отмена")
    check("«отмена» тоже отменяет",
          any("Отменено" in t or "Выбор отменён" in t for t in fake.sent),
          str(fake.sent))

    # маскирование пароля в телеметрии
    logged: list[dict] = []
    with mock.patch.object(h, "_log_engagement_safely",
                           side_effect=lambda inc, text, started: logged.append(
                               {"text": text})), \
            mock.patch("auth_service.authenticate_admin",
                       return_value={"ok": True, "mode": "db",
                                     "username": "admin",
                                     "role": "Администратор"}):
        _send("sql вход admin supersecret")
    # повторный вход перезаписывает сессию; проверяем маску в тексте,
    # дошедшем до телеметрии
    handle_texts = [e.get("text", "") for e in logged]
    check("пароль не попадает в телеметрию",
          handle_texts and all("supersecret" not in t for t in handle_texts),
          str(handle_texts))
    # выход
    _send("sql выход")
    check("sql выход в чате", any("Режим SQL закрыт" in t for t in fake.sent),
          str(fake.sent))


def test_pdf_limit_and_console() -> None:
    """Согласованность с сервером: лимиты SELECT/PDF, дефолты и test-sqlweb."""
    print("[5] PDF-лимит, дефолты D-0215/admin и веб-консоль")
    import sqlweb_service as S
    from sqlweb_client import SqlWebClient

    S._sessions.clear()
    S._limits_cache = (0.0, {})
    with mock.patch("auth_service.authenticate_admin",
                    return_value={"ok": True, "mode": "db", "username": "chief",
                                  "role": "Администратор"}):
        res = S.op_login("u5", "op", "chief", "good")
    check("вход u5 в SQL-режим", res["ok"], str(res))
    S._client = SqlWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot", "svc-pass")

    # page_size зажимается до максимума сервера (TableReadRequest: le=500)
    page = S._client.rows(1, "users", page_size=1000)
    check("page_size зажат до 500",
          int(page.get("page_size") or 0) == 500, str(page.get("page_size")))

    # SELECT при включённом PDF: limit = max_rows сервера (в заглушке 5000);
    # больше сервера передать нельзя — отклонит (HTTP 400 max_rows_exceeded)
    res = S.op_query("u5", 1, "SELECT * FROM users")
    check("SELECT выполнен", res["ok"], str(res.get("msg"))[:120])
    sel = [b for b in _STATE["query_bodies"]
           if str(b.get("sql") or "").upper().startswith("SELECT")]
    check("SELECT: limit=max_rows сервера (5000)",
          bool(sel) and int(sel[-1].get("limit") or 0) == 5000,
          str(sel[-1] if sel else None))
    check("кэш лимитов заполнен", S.server_limits().get("max_rows") == 5000,
          str(S.server_limits()))

    # UPDATE: лимит не передаётся (результат — счётчик, не выборка);
    # confirmed=True — как после подтверждения «да» в чате
    res = S.op_query("u5", 1, "UPDATE users SET age=1 WHERE id=1",
                     confirmed=True)
    check("UPDATE выполнен", res["ok"], str(res.get("msg"))[:120])
    upd = [b for b in _STATE["query_bodies"]
           if str(b.get("sql") or "").upper().startswith("UPDATE")]
    check("UPDATE: без limit", bool(upd) and "limit" not in upd[-1],
          str(upd[-1] if upd else None))

    # PDF выключен — обычное поведение чата: SELECT без limit
    with mock.patch.object(S, "_pdf_enabled", lambda: False):
        S.op_query("u5", 1, "SELECT * FROM users")
        sel2 = [b for b in _STATE["query_bodies"]
                if str(b.get("sql") or "").upper().startswith("SELECT")]
        check("PDF выключен: SELECT без limit",
              bool(sel2) and "limit" not in sel2[-1],
              str(sel2[-1] if sel2 else None))

    # --- веб-консоль: дефолты SQLWEB_* (задание: D-0215, admin/admin) ------
    import webapp
    check("ENV_DEFAULTS: SQLWEB_BASE_URL=http://D-0215:8000",
          webapp.ENV_DEFAULTS.get("SQLWEB_BASE_URL") == "http://D-0215:8000",
          str(webapp.ENV_DEFAULTS.get("SQLWEB_BASE_URL")))
    check("ENV_DEFAULTS: SQLWEB_LOGIN=admin",
          webapp.ENV_DEFAULTS.get("SQLWEB_LOGIN") == "admin")
    check("ENV_DEFAULTS: SQLWEB_PASSWORD=admin",
          webapp.ENV_DEFAULTS.get("SQLWEB_PASSWORD") == "admin")

    # --- endpoint POST /api/settings/test-sqlweb ---------------------------
    os.environ["WEB_UI_PASSWORD"] = "web-pass"
    from fastapi.testclient import TestClient
    import bot_manager
    with TestClient(webapp.create_app(bot_manager.BotManager())) as tc:
        r = tc.post("/api/auth/login",
                    json={"username": "", "password": "web-pass"})
        check("вход в веб-консоль (env-режим)", r.status_code == 200,
              r.text[:140])
        r = tc.post("/api/settings/test-sqlweb", json={"values": {
            "SQLWEB_BASE_URL": f"http://127.0.0.1:{_PORT}",
            "SQLWEB_LOGIN": "rocketbot", "SQLWEB_PASSWORD": "svc-pass"}})
        data = r.json() if r.status_code == 200 else {}
        check("test-sqlweb: ok", r.status_code == 200 and data.get("ok"),
              str(data)[:200])
        info = str(data.get("info") or "")
        check("test-sqlweb: версия и подключения в отчёте",
              "1.9.9" in info and "подключений: 2" in info, info)
        r = tc.post("/api/settings/test-sqlweb", json={"values": {
            "SQLWEB_BASE_URL": "http://127.0.0.1:1",
            "SQLWEB_LOGIN": "rocketbot", "SQLWEB_PASSWORD": "svc-pass"}})
        data = r.json() if r.status_code == 200 else {}
        check("test-sqlweb: недоступный сервер -> ok=false",
              r.status_code == 200 and data.get("ok") is False,
              str(data)[:200])


def main() -> int:
    server = _start_stub()
    print(f"Заглушка Sql-web-client: http://127.0.0.1:{_PORT} (pid-порт)")
    try:
        test_client()
        test_parser()
        test_service()
        test_handlers()
        test_pdf_limit_and_console()
    except Exception:
        traceback.print_exc()
        _FAILS.append("необработанное исключение")
    finally:
        server.shutdown()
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
