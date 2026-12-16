"""Автотесты LLM-помощников SQL-режима (ветка feat/sqlweb-llm).

Запуск: python tests_sqlweb_llm.py
Поднимаются две заглушки на localhost (http.server):
  * REST API Sql-web-client (как в tests_sqlweb.py, компактно);
  * OpenAI-совместимый сервер LLM (/v1/chat/completions) — реальный
    LLM-сервер (LM Studio) не требуется.

Проверяются:
  * chat_parser: команда `sql ai <фраза>` (nl_sql) и новая
    `sql показать <фраза>` (nl_sql_show — только вывод SQL в чат,
    без выполнения), старая грамматика цела;
  * sqlweb_llm.parse_command: выключатели, белый список команд, белые
    списки параметров, сортировка, query только при включённой генерации;
  * sqlweb_llm.generate_sql: пустой SQL + notes, markdown/мусор, второй
    оператор, диалект и схема в промпте;
  * sqlweb_service.op_ai_sql: SELECT сразу, UPDATE -> подтверждение,
    подсказки при выключенной функции и пустой фразе;
  * sqlweb_service.op_ai_sql_show: LLM пишет SQL, бот выводит его
    в чат и НЕ выполняет (запросы до сервера не доходят);
  * большие выборки SELECT -> PDF (_maybe_query_pdf): порог строк,
    превью в чате, выключатель SQLWEB_QUERY_PDF;
  * handlers: фраза вошедшего администратора -> команда режима
    (LLM-фолбэк), без сессии фолбэк не срабатывает;
  * webapp: новые ключи SQLWEB_LLM_* / SQLWEB_QUERY_PDF в веб-консоли.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

# --- настройки режима ДО импорта config (SETTINGS читает env один раз) ----
_PORT = 8974            # заглушка Sql-web-client
_LLM_PORT = 8975        # заглушка LLM
_REPORTS = tempfile.mkdtemp(prefix="sqlweb_llm_reports_")
os.environ["SQLWEB_ENABLED"] = "true"
os.environ["SQLWEB_BASE_URL"] = f"http://127.0.0.1:{_PORT}"
os.environ["SQLWEB_LOGIN"] = "rocketbot"
os.environ["SQLWEB_PASSWORD"] = "svc-pass"
os.environ["SQLWEB_DEFAULT_CONNECTION_ID"] = "1"
os.environ["SQLWEB_SESSION_HOURS"] = "1"
os.environ["SQLWEB_PAGE_SIZE"] = "3"
os.environ["SQLWEB_MAX_ROWS_IN_CHAT"] = "25"
os.environ["SQLWEB_PDF_ROWS_MIN"] = "50"
os.environ["SQLWEB_LLM_ENABLED"] = "true"
os.environ["SQLWEB_LLM_SQL"] = "true"
os.environ["SQLWEB_LLM_MAX_TABLES"] = "40"
os.environ["SQLWEB_LLM_SCHEMA_LIMIT"] = "3"
os.environ["SQLWEB_QUERY_PDF"] = "true"
os.environ["LLM_ENABLED"] = "true"
os.environ["LLM_BASE_URL"] = f"http://127.0.0.1:{_LLM_PORT}"
os.environ["LLM_MODEL"] = "test-model"
os.environ["LLM_TIMEOUT"] = "5"
os.environ["BOT_REPORTS_DIR"] = _REPORTS
os.environ["BOT_LOG_LEVEL"] = "ERROR"

_FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    status = "ok" if cond else "ПРОВАЛ"
    line = f"  [{status}] {name}" + (f" — {detail}" if detail and not cond else "")
    print(line)
    if not cond:
        _FAILS.append(f"{name}: {detail}")


# ==========================================================================
# Заглушки: REST API Sql-web-client и LLM-сервер
# ==========================================================================
_CONNECTIONS = [
    {"id": 1, "name": "Производственная", "kind": "mysql", "params": {},
     "has_password": True, "read_only": False, "min_role": "viewer",
     "created_at": "2025-01-01", "updated_at": "2025-01-01",
     "latest_status": {"checked_at": "2025-01-01", "status": "up",
                       "latency_ms": 12, "error": None}},
]
_COLUMNS = [
    {"name": "id", "data_type": "int", "nullable": False, "primary_key": True,
     "default": None, "max_length": None},
    {"name": "name", "data_type": "varchar", "nullable": True,
     "primary_key": False, "default": None, "max_length": 64},
    {"name": "age", "data_type": "int", "nullable": True,
     "primary_key": False, "default": None, "max_length": None},
]
_STATE = {"tokens": {}, "refresh": {}, "login_calls": 0, "queries": []}

# очередь ответов LLM и журнал промптов (для проверки содержимого)
_LLM = {"answers": [], "prompts": []}


def _api_error(code: str, message: str, status: int = 400) -> tuple:
    return status, {"error": {"code": code, "message": message}}


class _SqlStub(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _reply(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self) -> str | None:
        header = self.headers.get("Authorization") or ""
        token = header[7:] if header.startswith("Bearer ") else ""
        return _STATE["tokens"].get(token)

    def _json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/api/health":
            self._reply(200, {"status": "ok", "app": "sqlweb",
                              "version": "1.9.9", "app_env": "prod",
                              "uptime_seconds": 1})
            return
        if self._auth() is None:
            self._reply(401, {"error": {"code": "token_expired",
                                        "message": "истёк"}})
            return
        if path == "/api/connections":
            self._reply(200, _CONNECTIONS)
            return
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "connections":
            if parts[3] == "tables":
                self._reply(200, [{"name": "users", "schema": None,
                                   "table_type": "table"},
                                  {"name": "psidata", "schema": None,
                                   "table_type": "table"}])
                return
            if parts[3] == "structure":
                self._reply(200, {
                    "table": parts[2], "database": None, "schema_name": None,
                    "columns": _COLUMNS, "primary_key": ["id"],
                    "indexes": [], "ddl": "CREATE TABLE x"})
                return
        self._reply(*_api_error("not_found", f"нет пути {path}", 404))

    def do_POST(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/api/auth/login":
            body = self._json_body()
            _STATE["login_calls"] += 1
            if (body.get("login"), body.get("password")) != ("rocketbot",
                                                             "svc-pass"):
                self._reply(*_api_error("invalid_credentials", "неверно", 401))
                return
            acc, ref = f"acc-{_STATE['login_calls']}", f"ref-{_STATE['login_calls']}"
            _STATE["tokens"][acc] = body.get("login")
            _STATE["refresh"][ref] = body.get("login")
            self._reply(200, {"access_token": acc, "refresh_token": ref,
                              "token_type": "bearer", "expires_in": 600,
                              "user": {"id": 9, "login": "rocketbot",
                                       "role": "admin", "disabled": False}})
            return
        if self._auth() is None:
            self._reply(401, {"error": {"code": "token_expired",
                                        "message": "истёк"}})
            return
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[3] == "query":
            sql = str(self._json_body().get("sql") or "")
            _STATE["queries"].append(sql)
            if sql.upper().startswith("SELECT"):
                if "MANY" in sql.upper():
                    n = 60
                    rows = [[i, f"строка {i}", i * 2] for i in range(1, n + 1)]
                else:
                    rows = [[1, "Иванов", 30], [2, "Петров", 41]]
                self._reply(200, {
                    "query_id": "q1", "status": "ok", "kind": "select",
                    "columns": ["id", "name", "age"], "rows": rows,
                    "row_count": len(rows), "truncated": False,
                    "duration_ms": 5, "message": "", "warning": None})
            else:
                self._reply(200, {
                    "query_id": "q1", "status": "ok", "kind": "execute",
                    "columns": [], "rows": [], "row_count": 1,
                    "truncated": False, "duration_ms": 4,
                    "message": "OK", "warning": None})
            return
        self._reply(*_api_error("not_found", f"нет пути {path}", 404))


class _LLMStub(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _reply(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/v1/models"):
            self._reply(200, {"data": [{"id": "test-model"}]})
            return
        self._reply(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if not self.path.startswith("/v1/chat/completions"):
            self._reply(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8")) \
            if length else {}
        _LLM["prompts"].append(body)
        if not _LLM["answers"]:
            self._reply(500, {"error": "no answer queued"})
            return
        item = _LLM["answers"].pop(0)
        if isinstance(item, dict):          # {"status": 500, ...} — ошибка
            self._reply(item["status"], item.get("payload") or {})
            return
        self._reply(200, {"choices": [{"message": {"content": item}}]})


def _start(port: int, handler) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _queue(answer) -> None:
    _LLM["answers"].append(answer)


def _prompts() -> int:
    return len(_LLM["prompts"])


def _last_prompt_text() -> str:
    body = _LLM["prompts"][-1]
    return "\n".join(str(m.get("content")) for m in body.get("messages") or [])


def _session(user_id: str = "u2") -> None:
    import sqlweb_service as S
    S._sessions[user_id] = {
        "username": "chief", "role": "Администратор", "mode": "db",
        "expires": time.time() + 3600, "conn_cache": [],
        "conn_id": None, "rows_ctx": None,
    }


# ==========================================================================
# 1. chat_parser: `sql ai`
# ==========================================================================
def test_parser() -> None:
    print("[1] chat_parser: sql ai")
    from chat_parser import parse, parse_sqlweb

    p = parse("sql ai 10 последних строк psidata")
    check("парсер: sql ai -> nl_sql",
          p and p["intent"] == "sqlweb"
          and p["params"] == {"cmd": "nl_sql",
                              "phrase": "10 последних строк psidata"},
          str(p))
    for word in ("sql ии", "sql llm", "sql напиши"):
        p = parse(f"{word} покажи таблицы")
        check(f"парсер: {word} -> nl_sql",
              p and p["params"]["cmd"] == "nl_sql"
              and p["params"]["phrase"] == "покажи таблицы", str(p))
    p = parse("sql ai")
    check("парсер: sql ai без фразы -> пустая phrase",
          p and p["params"].get("phrase") == "", str(p))
    # фраза может начинаться с числа — номер подключения не съедается
    p = parse_sqlweb("sql ai 5 строк")
    check("парсер: числовое начало фразы не тронуто",
          p["params"]["phrase"] == "5 строк" and "num" not in p["params"],
          str(p))
    # старая грамматика не задета
    p = parse("sql запрос SELECT 1")
    check("парсер: sql запрос прежний",
          p and p["params"] == {"cmd": "query", "sql": "SELECT 1"}, str(p))
    p = parse("sql таблицы 1")
    check("парсер: sql таблицы прежний",
          p and p["params"].get("num") == 1, str(p))

    # `sql показать <фраза>` — LLM пишет SQL, бот выводит его без выполнения
    p = parse("sql показать 10 последних строк psidata")
    check("парсер: sql показать -> nl_sql_show",
          p and p["intent"] == "sqlweb"
          and p["params"] == {"cmd": "nl_sql_show",
                              "phrase": "10 последних строк psidata"},
          str(p))
    for word in ("sql покажи", "sql показ", "sql show"):
        p = parse(f"{word} топ пользователей")
        check(f"парсер: {word} -> nl_sql_show",
              p and p["params"]["cmd"] == "nl_sql_show"
              and p["params"]["phrase"] == "топ пользователей", str(p))
    p = parse("sql показать")
    check("парсер: sql показать без фразы -> пустая phrase",
          p and p["params"].get("phrase") == "", str(p))
    p = parse_sqlweb("sql показать 5 строк")
    check("парсер: числовое начало фразы не тронуто (показать)",
          p["params"]["phrase"] == "5 строк" and "num" not in p["params"],
          str(p))


# ==========================================================================
# 2. sqlweb_llm.parse_command
# ==========================================================================
def test_parse_command() -> None:
    print("[2] sqlweb_llm.parse_command")
    import sqlweb_llm

    # выключено — без обращения к LLM
    before = _prompts()
    with mock.patch("sqlweb_llm._nl_enabled", return_value=False):
        check("выключено -> None, LLM не вызывается",
              sqlweb_llm.parse_command("покажи таблицы") is None
              and _prompts() == before)
    # включено: команда tables + параметры
    _queue('{"cmd": "tables", "database": "resonator", "num": 2, "junk": "x"}')
    p = sqlweb_llm.parse_command("покажи таблицы базы resonator")
    check("фраза -> cmd tables",
          p and p["intent"] == "sqlweb"
          and p["params"] == {"cmd": "tables", "database": "resonator",
                              "num": 2}, str(p))
    # мусорные параметры отфильтрованы, числа сконвертированы
    _queue('{"cmd": "rows", "table": "users", "page": "2", "page_size": "25", '
           '"sort_column": "id", "sort_direction": "desc"}')
    p = sqlweb_llm.parse_command("строки users")
    check("фраза -> rows со сортировкой",
          p and p["params"]["cmd"] == "rows"
          and p["params"]["page"] == 2 and p["params"]["page_size"] == 25
          and p["params"]["sort"] == [{"column": "id", "direction": "desc"}]
          and "sort_column" not in p["params"], str(p))
    # markdown-блок и мусор вокруг JSON
    _queue('```json\n{"cmd": "structure", "table": "psidata"}\n```')
    p = sqlweb_llm.parse_command("структура psidata")
    check("markdown вокруг JSON срезан",
          p and p["params"] == {"cmd": "structure", "table": "psidata"},
          str(p))
    # unknown -> None
    _queue('{"cmd": "unknown"}')
    check("unknown -> None", sqlweb_llm.parse_command("что на обед") is None)
    # команда вне белого списка (login) -> None
    _queue('{"cmd": "login", "login": "a", "password": "b"}')
    check("login вне белого списка -> None",
          sqlweb_llm.parse_command("войти админом") is None)
    # не-JSON -> None
    _queue("не JSON вообще")
    check("не-JSON -> None", sqlweb_llm.parse_command("фраза") is None)
    # ошибка LLM -> None
    _queue({"status": 500, "payload": {"error": "boom"}})
    check("ошибка LLM -> None", sqlweb_llm.parse_command("фраза") is None)
    # обязательные параметры: rows без таблицы -> None
    _queue('{"cmd": "rows", "page": 1}')
    check("rows без таблицы -> None", sqlweb_llm.parse_command("строки") is None)
    # query требует включённую генерацию SQL
    _queue('{"cmd": "query", "sql": "SELECT 1"}')
    with mock.patch("sqlweb_llm._gen_enabled", return_value=False):
        check("query при выключенной генерации -> None",
              sqlweb_llm.parse_command("select 1") is None)
    _queue('{"cmd": "query", "sql": "SELECT id FROM users"}')
    p = sqlweb_llm.parse_command("select id from users")
    check("query при включённой генерации проходит",
          p and p["params"]["cmd"] == "query"
          and p["params"]["sql"] == "SELECT id FROM users", str(p))
    # фраза уходит в промпт, системный промпт описывает команды
    check("фраза и системный промпт в запросе",
          "покажи таблицы" in _last_prompt_text()
          and "Доступные команды" in _last_prompt_text(), _last_prompt_text()[:200])


# ==========================================================================
# 3. sqlweb_llm.generate_sql
# ==========================================================================
def test_generate_sql() -> None:
    print("[3] sqlweb_llm.generate_sql")
    import sqlweb_llm

    conn = {"id": 1, "name": "Производственная", "kind": "mysql"}
    schema = "- users (колонки: id int, name varchar) [PK: id]\n- psidata"

    # выключено
    with mock.patch("sqlweb_llm._gen_enabled", return_value=False):
        res = sqlweb_llm.generate_sql("фраза", conn, schema)
        check("generate_sql выключен -> ok False с подсказкой",
              not res["ok"] and "SQLWEB_LLM_SQL" in res["msg"], str(res))

    # нормальный ответ
    _queue('{"sql": "SELECT id, name FROM users ORDER BY id DESC LIMIT 10", '
           '"notes": "выборка по PK"}')
    res = sqlweb_llm.generate_sql("10 последних строк users", conn, schema)
    check("generate_sql: SQL и заметка",
          res["ok"] and res["sql"].startswith("SELECT id, name")
          and res["notes"] == "выборка по PK", str(res))
    prompt = _last_prompt_text()
    check("промпт: диалект и схема переданы",
          "mysql" in prompt and "users" in prompt and "psidata" in prompt,
          prompt[:300])

    # markdown и точка с запятой срезаются
    _queue('```sql\nSELECT * FROM users;\n```')
    res = sqlweb_llm.generate_sql("все строки users", conn, schema)
    check("generate_sql: markdown/; срезаны",
          res["ok"] and res["sql"] == "SELECT * FROM users", str(res))

    # второй оператор -> отказ
    _queue('{"sql": "SELECT 1; DROP TABLE users", "notes": ""}')
    res = sqlweb_llm.generate_sql("фраза", conn, schema)
    check("generate_sql: второй оператор -> отказ",
          not res["ok"], str(res))

    # пустой SQL с причиной
    _queue('{"sql": "", "notes": "таблицы invoices нет в схеме"}')
    res = sqlweb_llm.generate_sql("покажи invoices", conn, schema)
    check("generate_sql: пустой SQL -> отказ с причиной",
          not res["ok"] and "invoices нет в схеме" in res["msg"], str(res))

    # не-JSON ответ
    _queue("просто текст без JSON")
    res = sqlweb_llm.generate_sql("фраза", conn, schema)
    check("generate_sql: не-JSON -> отказ", not res["ok"], str(res))


# ==========================================================================
# 4. sqlweb_service.op_ai_sql + большие выборки -> PDF
# ==========================================================================
def test_service() -> None:
    print("[4] sqlweb_service: op_ai_sql + PDF")
    import sqlweb_service as S
    from sqlweb_client import SqlWebClient

    S._sessions.clear()
    S._client = SqlWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot",
                             "svc-pass")

    # без сессии
    try:
        S.op_ai_sql("nobody", 1, "фраза")
        check("op_ai_sql без сессии -> NotAuthorized", False)
    except S.NotAuthorized:
        check("op_ai_sql без сессии -> NotAuthorized", True)

    _session("u2")
    S.session_info("u2")

    # выключенная функция
    with mock.patch("sqlweb_service._llm_gen_enabled", return_value=False):
        res = S.op_ai_sql("u2", 1, "фраза")
        check("op_ai_sql выключен -> подсказка",
              not res["ok"] and "SQLWEB_LLM_SQL" in res["msg"], str(res))

    # пустая фраза
    res = S.op_ai_sql("u2", 1, "")
    check("op_ai_sql: пустая фраза -> подсказка",
          not res["ok"] and "sql ai" in res["msg"], str(res))

    # SELECT: LLM пишет SQL, бот выполняет сразу
    _queue('{"sql": "SELECT id, name FROM users WHERE age > 25 LIMIT 10", '
           '"notes": "фильтр по возрасту"}')
    res = S.op_ai_sql("u2", 1, "покажи пользователей старше 25")
    check("op_ai_sql SELECT: выполнен",
          res["ok"] and res.get("ai_sql", "").startswith("SELECT id, name"),
          str(res)[:300])
    check("op_ai_sql SELECT: SQL и результат в сообщении",
          "SQL по фразе" in res["msg"] and "```sql" in res["msg"]
          and "Иванов" in res["msg"] and "Заметка: фильтр" in res["msg"],
          res["msg"][:400])
    check("op_ai_sql SELECT: SQL дошёл до сервера",
          any("WHERE age > 25" in q for q in _STATE["queries"]),
          str(_STATE["queries"]))
    check("op_ai_sql: схема в промпте",
          "users" in _last_prompt_text() and "PK: id" in _last_prompt_text(),
          _last_prompt_text()[:300])

    # UPDATE: LLM пишет изменяющий SQL -> диалог подтверждения
    _queue('{"sql": "UPDATE users SET age=42 WHERE id=2", "notes": ""}')
    res = S.op_ai_sql("u2", 1, "измени возраст Петрова на 42")
    check("op_ai_sql UPDATE -> подтверждение с пометкой LLM",
          "confirm" in res and "SQL сгенерирован LLM" in res["confirm"]["preview"]
          and "UPDATE users" in res["confirm"]["preview"], str(res)[:300])
    res2 = S.op_apply_confirm("u2", res["confirm"])
    check("op_ai_sql UPDATE: подтверждён и выполнен",
          res2["ok"] and "Затронуто строк: 1" in res2["msg"], str(res2))

    # ошибка выполнения сгенерированного SQL: SQL всё равно показан
    _queue('{"sql": "SELECT * FROM nosuchtable", "notes": ""}')
    res = S.op_ai_sql("u2", 1, "выбери всё из nosuchtable")
    # заглушка вернёт select-ответ (не проверяет таблицу) — проверим хоть
    # что SQL показан и выполнение прошло через конвейер
    check("op_ai_sql: сгенерированный SQL виден в ответе",
          "SQL по фразе" in res.get("msg", ""), str(res)[:200])

    # ------------------------------------------------------------- PDF
    # маленький результат — без PDF
    res = S.op_query("u2", 1, "SELECT id, name FROM users")
    check("маленький SELECT: без файла", res["ok"] and "file" not in res,
          str(res)[:200])
    # большой результат (MANY -> 60 строк) — PDF-файл
    res = S.op_query("u2", 1, "SELECT MANY id, name FROM users")
    check("большой SELECT: файл отправлен",
          res["ok"] and res.get("file") and os.path.isfile(res["file"]),
          str(res)[:300])
    check("большой SELECT: сообщение про PDF",
          "PDF-файлом" in res["msg"] and "60 строк" in res["msg"], res["msg"][-200:])
    check("большой SELECT: PDF не пуст",
          res.get("file") and os.path.getsize(res["file"]) > 1000,
          str(os.path.getsize(res.get("file") or 0)))
    if res.get("file") and os.path.isfile(res["file"]):
        os.remove(res["file"])
    # порог выключен — файла нет
    with mock.patch("sqlweb_service._pdf_enabled", return_value=False):
        res = S.op_query("u2", 1, "SELECT MANY id, name FROM users")
        check("SQLWEB_QUERY_PDF=false: файла нет",
              res["ok"] and "file" not in res, str(res)[:200])
    with mock.patch("sqlweb_service._pdf_rows_min", return_value=1000):
        res = S.op_query("u2", 1, "SELECT MANY id, name FROM users")
        check("высокий порог: файла нет",
              res["ok"] and "file" not in res, str(res)[:200])

    # op_ai_sql с большим результатом тоже получает PDF
    _queue('{"sql": "SELECT MANY id, name FROM users LIMIT 60", "notes": ""}')
    res = S.op_ai_sql("u2", 1, "много строк users")
    check("op_ai_sql большой SELECT: PDF приложен",
          res["ok"] and res.get("file") and os.path.isfile(res["file"])
          and "PDF-файлом" in res["msg"], str(res)[:300])
    if res.get("file") and os.path.isfile(res["file"]):
        os.remove(res["file"])

    # ------------------------------------------------ sql показать (без выполнения)
    # LLM пишет SQL, бот выводит его в чат и НЕ выполняет
    _STATE["queries"].clear()
    _queue('{"sql": "SELECT id, name FROM users WHERE age > 25 LIMIT 10", '
           '"notes": "фильтр по возрасту"}')
    res = S.op_ai_sql_show("u2", 1, "пользователи старше 25")
    check("op_ai_sql_show: SQL показан в чате",
          res["ok"] and "```sql" in res["msg"] and "не выполнен" in res["msg"]
          and res.get("ai_sql", "").startswith("SELECT id, name"),
          str(res)[:300])
    check("op_ai_sql_show: SQL НЕ выполнен",
          not _STATE["queries"], str(_STATE["queries"]))
    check("op_ai_sql_show: заметка и подсказка как выполнить",
          "Заметка: фильтр" in res["msg"] and "sql запрос" in res["msg"]
          and "sql ai" in res["msg"], res["msg"][-300:])

    # пустая фраза -> подсказка с именем команды
    res = S.op_ai_sql_show("u2", 1, "")
    check("op_ai_sql_show: пустая фраза -> подсказка",
          not res["ok"] and "sql показать" in res["msg"], str(res))

    # выключенная генерация
    with mock.patch("sqlweb_service._llm_gen_enabled", return_value=False):
        res = S.op_ai_sql_show("u2", 1, "фраза")
        check("op_ai_sql_show выключен -> подсказка",
              not res["ok"] and "SQLWEB_LLM_SQL" in res["msg"], str(res))

    # LLM не смогла составить SQL -> причина в сообщении
    _queue('{"sql": "", "notes": "таблицы invoices нет в схеме"}')
    res = S.op_ai_sql_show("u2", 1, "покажи invoices")
    check("op_ai_sql_show: отказ LLM -> причина",
          not res["ok"] and "invoices нет в схеме" in res["msg"], str(res))

    # без сессии -> NotAuthorized
    try:
        S.op_ai_sql_show("nobody", 1, "фраза")
        check("op_ai_sql_show без сессии -> NotAuthorized", False)
    except S.NotAuthorized:
        check("op_ai_sql_show без сессии -> NotAuthorized", True)

    # справка упоминает новую команду
    check("SQLWEB_HELP: sql показать",
          "sql показать" in S.SQLWEB_HELP)

    # выход из сессии
    S.op_logout("u2")


# ==========================================================================
# 5. handlers: NL-фолбэк вошедшего администратора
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
    print("[5] handlers: NL-фолбэк")
    from handlers import CommandHandler
    from rc_client import Incoming
    import sqlweb_service as S
    from sqlweb_client import SqlWebClient

    S._sessions.clear()
    S._client = SqlWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot",
                             "svc-pass")
    fake = _FakeRc()
    h = CommandHandler(fake)  # type: ignore[arg-type]

    def _make(uid: str, text: str, msg_id: str) -> Incoming:
        return Incoming(room_id="r1", room_type="dm", room_name="op",
                        user_id=uid, username="op", text=text,
                        ts="2025-01-01T00:00:00Z", mentioned_bot=False,
                        msg_id=msg_id)

    counter = [0]

    def _send(text: str, uid: str = "u1") -> None:
        counter[0] += 1
        fake.sent.clear()
        h.handle(_make(uid, text, f"m{counter[0]}"))

    # без сессии: фраза не попадает в SQL-режим -> обычный LLM-фолбэк
    _queue('{"intent": "unknown", "params": {}}')
    _send("покажи таблицы", uid="u_nosess")
    check("без сессии фраза не уходит в SQL-режим",
          any("Не удалось обработать" in t for t in fake.sent), str(fake.sent))

    # сессия есть: фраза -> команда SQL-режима через LLM
    _session("u1")
    _queue('{"cmd": "tables", "database": ""}')
    counter[0] += 1
    fake.sent.clear()
    inc = _make("u1", "покажи таблицы базы", f"m{counter[0]}")
    h._handle_inner(inc, "покажи таблицы базы")
    check("фраза вошедшего -> список таблиц",
          any("Таблицы" in t and "users" in t for t in fake.sent),
          str(fake.sent))
    check("телометрия пометила LLM", h._used_llm is True, str(h._used_llm))

    # полная команда через handle(): `sql ai`
    _queue('{"sql": "SELECT id, name FROM users LIMIT 5", "notes": ""}')
    _send("sql ai первые пять пользователей")
    check("sql ai в чате: SQL и результат",
          any("SQL по фразе" in t and "Иванов" in t for t in fake.sent),
          str(fake.sent))

    # полная команда через handle(): `sql показать` — SQL в чате, без выполнения
    n_queries = len(_STATE["queries"])
    _queue('{"sql": "SELECT id, name FROM users LIMIT 5", "notes": ""}')
    _send("sql показать первые пять пользователей")
    check("sql показать в чате: сам SQL без выполнения",
          any("SQL по фразе" in t and "не выполнен" in t
              and "```sql" in t for t in fake.sent)
          and not any("Иванов" in t for t in fake.sent),
          str(fake.sent))
    check("sql показать: на сервер не ушло ни одного запроса",
          len(_STATE["queries"]) == n_queries, str(_STATE["queries"]))

    # HELP_TEXT упоминает новую команду
    from handlers import HELP_TEXT
    check("HELP_TEXT: sql показать",
          "sql показать" in HELP_TEXT)

    # LLM-фолбэк не мешает детерминированным командам SQL-режима
    _send("sql подключения")
    check("детерминированные команды работают как раньше",
          any("Производственная" in t for t in fake.sent), str(fake.sent))
    S.op_logout("u1")


# ==========================================================================
# 6. webapp: новые ключи в веб-консоли
# ==========================================================================
def test_webapp_keys() -> None:
    print("[6] webapp: ключи SQLWEB_LLM_* / SQLWEB_QUERY_PDF")
    import webapp
    for key in ("SQLWEB_LLM_ENABLED", "SQLWEB_LLM_SQL", "SQLWEB_QUERY_PDF",
                "SQLWEB_PDF_ROWS_MIN", "SQLWEB_LLM_MAX_TABLES",
                "SQLWEB_LLM_SCHEMA_LIMIT"):
        check(f"SETTING_KEYS: {key}", key in webapp.SETTING_KEYS)
        check(f"ENV_DEFAULTS: {key}", key in webapp.ENV_DEFAULTS)
    check("секреты не задеты", "SQLWEB_PASSWORD" in webapp.SECRET_KEYS)


def main() -> int:
    sql_server = _start(_PORT, _SqlStub)
    llm_server = _start(_LLM_PORT, _LLMStub)
    print(f"Заглушка Sql-web-client: http://127.0.0.1:{_PORT}")
    print(f"Заглушка LLM:            http://127.0.0.1:{_LLM_PORT}")
    try:
        test_parser()
        test_parse_command()
        test_generate_sql()
        test_service()
        test_handlers()
        test_webapp_keys()
    except Exception:
        traceback.print_exc()
        _FAILS.append("необработанное исключение")
    finally:
        sql_server.shutdown()
        llm_server.shutdown()
        shutil.rmtree(_REPORTS, ignore_errors=True)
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
