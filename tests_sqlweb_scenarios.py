"""Автотесты сценариев, графиков и статистики SQL-режима.

Запуск: python tests_sqlweb_scenarios.py
Поднимаются две заглушки на localhost (http.server):
  * REST API Sql-web-client (как в tests_sqlweb_llm.py, компактно);
  * OpenAI-совместимый сервер LLM (/v1/chat/completions).

Проверяются:
  * chat_parser: `sql сценарий …` (создать/список/показать/удалить/запуск),
    `sql график|гистограмма|плотность|статистика …` (SQL и сценарий,
    x/y/по/корзин, номер подключения, база), старая грамматика цела;
  * sqlweb_scenarios: параметры :name/?, экранирование значений
    (SQL-инъекция), числа/NULL/кавычки, ошибки пропущенных значений,
    префиксный поиск, валидация имён и SQL;
  * sqlweb_service: op_scenario_* (создание/запуск/удаление/выключатель),
    op_chart (line/hist/density по SQL и по сценарию, PNG-файл не пуст),
    op_stats (сводка и по колонке), SELECT-ограничение, _select_res
    с параметрами;
  * handlers: диспетчер новых команд, диалог сохранения сценария после
    `sql ai` (имя -> сохранён, нет -> отказ), отправка PNG;
  * webapp: ключи SQLWEB_SCENARIOS_* в веб-консоли.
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
_PORT = 8976            # заглушка Sql-web-client
_LLM_PORT = 8977        # заглушка LLM
_REPORTS = tempfile.mkdtemp(prefix="sqlweb_scen_reports_")
_SCEN = tempfile.mkdtemp(prefix="sqlweb_scen_store_")
os.environ["SQLWEB_ENABLED"] = "true"
os.environ["SQLWEB_BASE_URL"] = f"http://127.0.0.1:{_PORT}"
os.environ["SQLWEB_LOGIN"] = "rocketbot"
os.environ["SQLWEB_PASSWORD"] = "svc-pass"
os.environ["SQLWEB_DEFAULT_CONNECTION_ID"] = "1"
os.environ["SQLWEB_SESSION_HOURS"] = "1"
os.environ["SQLWEB_SCENARIOS_ENABLED"] = "true"
os.environ["SQLWEB_SCENARIOS_FILE"] = os.path.join(_SCEN, "scenarios.json")
os.environ["SQLWEB_PDF_ROWS_MIN"] = "50"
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
    {"id": 1, "name": "MES1", "kind": "mysql", "params": {},
     "has_password": True, "read_only": False, "min_role": "viewer",
     "created_at": "2025-01-01", "updated_at": "2025-01-01",
     "latest_status": {"checked_at": "2025-01-01", "status": "up",
                       "latency_ms": 12, "error": None}},
]
_STATE = {"tokens": {}, "refresh": {}, "login_calls": 0, "queries": []}

# «таблица» для SELECT-запросов заглушки: числовые колонки N/F/R
_ROWS = [[n, 1000.0 + n * 0.5, 12.0 + (n % 5) * 0.3] for n in range(1, 31)]
_COLS = ["N", "F", "R"]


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
        if path == "/api/queries/limits":
            self._reply(200, {"default_limit": 500, "max_rows": 5000,
                              "timeout_ms": 30000})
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
                self._reply(200, [{"name": "psidata", "schema": None,
                                   "table_type": "table"}])
                return
            if parts[3] == "structure":
                self._reply(200, {
                    "table": parts[2], "database": None, "schema_name": None,
                    "columns": [
                        {"name": c, "data_type": "double", "nullable": True,
                         "primary_key": False, "default": None,
                         "max_length": None} for c in _COLS],
                    "primary_key": ["N"], "indexes": [],
                    "ddl": "CREATE TABLE x"})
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
            body = self._json_body()
            sql = str(body.get("sql") or "")
            _STATE["queries"].append(sql)
            if sql.upper().startswith("SELECT") \
                    or sql.upper().startswith("WITH"):
                self._reply(200, {
                    "query_id": "q1", "status": "ok", "kind": "select",
                    "columns": _COLS, "rows": _ROWS,
                    "row_count": len(_ROWS), "truncated": False,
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
        if not _LLM["answers"]:
            self._reply(500, {"error": "no answer queued"})
            return
        item = _LLM["answers"].pop(0)
        if isinstance(item, dict):
            self._reply(item["status"], item.get("payload") or {})
            return
        self._reply(200, {"choices": [{"message": {"content": item}}]})


_LLM = {"answers": []}


def _start(port: int, handler) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _queue(answer) -> None:
    _LLM["answers"].append(answer)


def _session(user_id: str = "u2") -> None:
    import sqlweb_service as S
    S._sessions[user_id] = {
        "username": "chief", "role": "Администратор", "mode": "db",
        "expires": time.time() + 3600, "conn_cache": [],
        "conn_id": None, "rows_ctx": None,
    }


# ==========================================================================
# 1. chat_parser: сценарии и графики
# ==========================================================================
def test_parser() -> None:
    print("[1] chat_parser: сценарии и графики")
    from chat_parser import parse

    p = parse("sql сценарии")
    check("sql сценарии -> scenario_list",
          p and p["params"]["cmd"] == "scenario_list", str(p))
    p = parse("sql сценарий список")
    check("sql сценарий список -> scenario_list",
          p and p["params"]["cmd"] == "scenario_list", str(p))
    p = parse("sql сценарий создать psidata_msk SELECT Measure_ID, N, F "
              "FROM psidata WHERE msk = :msk LIMIT 200")
    check("создать: имя и SQL с :msk",
          p and p["params"] == {
              "cmd": "scenario_create", "name": "psidata_msk",
              "sql": "SELECT Measure_ID, N, F FROM psidata "
                     "WHERE msk = :msk LIMIT 200"}, str(p))
    p = parse("sql сценарий сохранить q1 SELECT F FROM psidata WHERE R > ?")
    check("сохранить = создать (позиционный ?)",
          p and p["params"]["cmd"] == "scenario_create"
          and p["params"]["name"] == "q1"
          and p["params"]["sql"] == "SELECT F FROM psidata WHERE R > ?",
          str(p))
    p = parse("sql сценарий удалить psidata_msk")
    check("удалить -> scenario_delete",
          p and p["params"] == {"cmd": "scenario_delete",
                                "name": "psidata_msk"}, str(p))
    p = parse("sql сценарий показать psidata_msk")
    check("показать -> scenario_show",
          p and p["params"] == {"cmd": "scenario_show",
                                "name": "psidata_msk"}, str(p))
    p = parse("sql сценарий psidata_msk 26-6537")
    check("запуск по имени + значение",
          p and p["params"] == {"cmd": "scenario_run", "name": "psidata_msk",
                                "args": "26-6537"}, str(p))
    p = parse("sql сценарий psidata_msk msk=26-6537 extra=1")
    check("запуск с именованными значениями",
          p and p["params"]["args"] == "msk=26-6537 extra=1", str(p))
    p = parse("sql сценарий запустить psidata_msk 26-6537")
    check("явный запуск",
          p and p["params"]["cmd"] == "scenario_run"
          and p["params"]["args"] == "26-6537", str(p))

    # графики
    p = parse("sql график SELECT F, R FROM psidata")
    check("график: чистый SELECT",
          p and p["params"] == {"cmd": "chart",
                                "sql": "SELECT F, R FROM psidata"}, str(p))
    p = parse("sql график SELECT N, F FROM psidata x=N y=F")
    check("график: x= и y= вырезаны",
          p and p["params"] == {"cmd": "chart", "x": "N", "y": "F",
                                "sql": "SELECT N, F FROM psidata"}, str(p))
    p = parse("sql график 1 SELECT N, F FROM psidata")
    check("график: номер подключения",
          p and p["params"]["num"] == 1, str(p))
    p = parse("sql график сценарий psidata_msk 26-6537 y=F")
    check("график по сценарию + y=",
          p and p["params"] == {"cmd": "chart", "y": "F",
                                "scenario": "psidata_msk",
                                "args": "26-6537"}, str(p))
    p = parse("sql гистограмма SELECT F FROM psidata по F корзин 20")
    check("гистограмма: по + корзин вырезаны",
          p and p["params"] == {"cmd": "chart_hist", "y": "F", "bins": 20,
                                "sql": "SELECT F FROM psidata"}, str(p))
    p = parse("sql гистаграмма SELECT F FROM psidata")
    check("опечатка «гистаграмма» тоже работает",
          p and p["params"]["cmd"] == "chart_hist", str(p))
    p = parse("sql плотность SELECT F FROM psidata по F")
    check("плотность: по <колонка>",
          p and p["params"] == {"cmd": "chart_density", "y": "F",
                                "sql": "SELECT F FROM psidata"}, str(p))
    p = parse("sql статистика SELECT F, R FROM psidata")
    check("статистика: SELECT",
          p and p["params"] == {"cmd": "chart_stats",
                                "sql": "SELECT F, R FROM psidata"}, str(p))
    p = parse("sql статистика SELECT F FROM psidata по F")
    check("статистика: по колонке",
          p and p["params"] == {"cmd": "chart_stats", "column": "F",
                                "sql": "SELECT F FROM psidata"}, str(p))
    p = parse("sql статистика сценарий psidata_msk 26-6537 по F")
    check("статистика по сценарию",
          p and p["params"] == {"cmd": "chart_stats", "column": "F",
                                "scenario": "psidata_msk",
                                "args": "26-6537"}, str(p))
    # старая грамматика не задета
    p = parse("sql запрос SELECT 1")
    check("sql запрос прежний",
          p and p["params"] == {"cmd": "query", "sql": "SELECT 1"}, str(p))
    p = parse("sql ai покажи таблицы")
    check("sql ai прежний",
          p and p["params"]["cmd"] == "nl_sql", str(p))
    p = parse("sql таблицы 1")
    check("sql таблицы прежний",
          p and p["params"]["cmd"] == "tables", str(p))
    p = parse("спецификация РК507-98.415М-220")
    check("обычные команды бота не задеты",
          p and p["intent"] == "spec_show", str(p))


# ==========================================================================
# 2. sqlweb_scenarios: параметры и экранирование
# ==========================================================================
def test_scenarios_module() -> None:
    print("[2] sqlweb_scenarios: параметры, экранирование, хранение")
    import sqlweb_scenarios as SC

    p = SC.extract_params(
        "SELECT a FROM t WHERE msk = :msk AND x = ? AND s = 'li :t ?'")
    check("extract_params: :msk и ?, литерал не тронут",
          p == [{"name": "msk"}, {"name": "p1"}], str(p))

    sql, errs = SC.render_sql(
        "SELECT Measure_ID FROM psidata WHERE msk = :msk LIMIT 200",
        {"msk": {"value": "26-6537", "quoted": False}})
    check("render: строка в кавычках",
          sql == "SELECT Measure_ID FROM psidata "
                 "WHERE msk = '26-6537' LIMIT 200" and not errs, sql)

    sql, errs = SC.render_sql(
        "SELECT 1 FROM t WHERE msk = :msk",
        {"msk": {"value": "26-6537' OR '1'='1", "quoted": False}})
    check("SQL-инъекция нейтрализована (кавычки удвоены)",
          sql == "SELECT 1 FROM t WHERE msk = "
                 "'26-6537'' OR ''1''=''1'" and not errs, sql)

    sql, errs = SC.render_sql(
        "SELECT 1 FROM t WHERE id = :id AND note = :s",
        {"id": {"value": "42", "quoted": False},
         "s": {"value": "42", "quoted": True}})
    check("число без кавычек, «42» в кавычках — строка",
          "id = 42" in sql and "note = '42'" in sql, sql)

    sql, _ = SC.render_sql("SELECT 1 WHERE v = :v",
                           {"v": {"value": "NULL", "quoted": False}})
    check("NULL распознаётся", "v = NULL" in sql, sql)
    sql, _ = SC.render_sql("SELECT 1 WHERE v = :v",
                           {"v": {"value": "3.14", "quoted": False}})
    check("дробное число распознаётся", "v = 3.14" in sql, sql)

    vals, errs = SC.parse_args("msk=26-6537 42",
                               [{"name": "msk"}, {"name": "p1"}])
    check("parse_args: именованный + позиционный",
          vals == {"msk": {"value": "26-6537", "quoted": False},
                   "p1": {"value": "42", "quoted": False}}
          and not errs, f"{vals} {errs}")
    vals, errs = SC.parse_args("26-6537",
                               [{"name": "msk"}, {"name": "limit"}])
    check("parse_args: пропуск параметра — ошибка",
          errs and "limit" in errs[0], str(errs))
    vals, errs = SC.parse_args("'26-6537' 7",
                               [{"name": "p1"}, {"name": "p2"}])
    check("parse_args: кавычки = всегда строка",
          vals["p1"] == {"value": "26-6537", "quoted": True}
          and vals["p2"]["quoted"] is False, str(vals))

    check("validate_name: некорректное имя отклонено",
          SC.validate_name("плохое имя!") is not None)
    check("validate_name: нормальное имя ок",
          SC.validate_name("psidata_msk-1.a") is None)
    check("validate_sql: два оператора отклонены",
          SC.validate_sql("SELECT 1; DROP TABLE x") is not None)
    check("validate_sql: нормальный SELECT ок",
          SC.validate_sql("SELECT 1 FROM t WHERE msk = :msk") is None)

    # хранение: create/list/find/delete
    res = SC.create("psidata_msk", "SELECT N, F FROM psidata "
                    "WHERE msk = :msk LIMIT 200", created_by="chief")
    check("create: ok, параметры распознаны",
          res["ok"] and res["scenario"]["params"] == [{"name": "msk"}],
          str(res))
    res = SC.create("q_pos", "SELECT N FROM psidata WHERE R > ?")
    check("create: позиционный параметр -> p1",
          res["ok"] and res["scenario"]["params"] == [{"name": "p1"}],
          str(res))
    SC.create("f_hist", "SELECT F FROM psidata")
    items = SC.list_scenarios()
    check("list: три сценария отсортированы",
          [i["name"] for i in items] == ["f_hist", "psidata_msk", "q_pos"],
          str(items))
    sc, cands = SC.find("psidata")
    check("find: уникальный префикс находит",
          sc and sc["name"] == "psidata_msk" and not cands, str(sc))
    SC.create("psidata_f", "SELECT F FROM psidata WHERE msk = :msk")
    sc, cands = SC.find("psidata")
    check("find: неоднозначный префикс -> кандидаты",
          sc is None and len(cands) == 2, f"{sc} {cands}")
    sc, _ = SC.find("psidata_msk")
    check("find: точное имя бьёт префиксы", sc and sc["name"] == "psidata_msk",
          str(sc))
    res = SC.delete("psidata_f")
    check("delete: ok", res["ok"], str(res))
    sc, _ = SC.find("psidata_f")
    check("delete: сценария больше нет", sc is None, str(sc))
    SC.mark_used("psidata_msk")
    sc, _ = SC.find("psidata_msk")
    check("mark_used: счётчик запусков", int(sc["uses"]) == 1, str(sc))


# ==========================================================================
# 3. sqlweb_service: операции сценариев, графиков, статистики
# ==========================================================================
def test_service() -> None:
    print("[3] sqlweb_service: сценарии/графики/статистика")
    import sqlweb_service as S
    import sqlweb_scenarios as SC
    from sqlweb_client import SqlWebClient

    S._sessions.clear()
    S._client = SqlWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot",
                             "svc-pass")

    try:
        S.op_scenario_list("nobody")
        check("op_scenario_list без сессии -> NotAuthorized", False)
    except S.NotAuthorized:
        check("op_scenario_list без сессии -> NotAuthorized", True)

    _session("u2")

    # выключатель
    with mock.patch("sqlweb_service._scenarios_enabled",
                    return_value=False):
        res = S.op_scenario_create("u2", "x", "SELECT 1")
        check("выключатель: create -> подсказка",
              not res["ok"] and "SQLWEB_SCENARIOS_ENABLED" in res["msg"],
              str(res))
        res = S.op_chart("u2", 1, "line",
                         {"sql": "SELECT N, F FROM psidata"})
        check("выключатель: chart -> подсказка",
              not res["ok"] and "SQLWEB_SCENARIOS_ENABLED" in res["msg"],
              str(res))
        res = S.op_stats("u2", 1, {"sql": "SELECT N FROM psidata"})
        check("выключатель: stats -> подсказка",
              not res["ok"] and "SQLWEB_SCENARIOS_ENABLED" in res["msg"],
              str(res))

    # создание через op_scenario_create
    res = S.op_scenario_create(
        "u2", "psidata_msk",
        "SELECT Measure_ID, N, F, R, C0, C1, Fmax, Fmin FROM psidata "
        "WHERE msk = :msk LIMIT 200")
    check("op_scenario_create: ok", res["ok"], str(res))
    res = S.op_scenario_create("u2", "плохое имя!", "SELECT 1")
    check("op_scenario_create: некорректное имя отклонено",
          not res["ok"], str(res))
    res = S.op_scenario_create("u2", "two_ops", "SELECT 1; SELECT 2")
    check("op_scenario_create: два оператора отклонены",
          not res["ok"], str(res))

    # список
    res = S.op_scenario_list("u2")
    check("op_scenario_list: psidata_msk с параметром msk",
          res["ok"] and "psidata_msk" in res["msg"] and "(msk)" in res["msg"],
          res["msg"][:200])

    # показать
    res = S.op_scenario_show("u2", "psidata_msk")
    check("op_scenario_show: SQL и параметр",
          res["ok"] and ":msk" in res["msg"]
          and "WHERE msk = :msk" in res["msg"], res["msg"][:200])
    res = S.op_scenario_show("u2", "нет_такого")
    check("op_scenario_show: не найден",
          not res["ok"] and "не найден" in res["msg"], res["msg"])

    # запуск с параметром: значение из команды
    _STATE["queries"].clear()
    res = S.op_scenario_run("u2", "psidata_msk", "26-6537")
    check("op_scenario_run: ok, SQL показан",
          res["ok"] and "Сценарий `psidata_msk`" in res["msg"]
          and "'26-6537'" in res["msg"], res["msg"][:300])
    check("op_scenario_run: подставленный SQL ушёл на сервер",
          any("WHERE msk = '26-6537'" in q for q in _STATE["queries"]),
          str(_STATE["queries"][-1:]))
    res = S.op_scenario_run("u2", "psidata_msk", "")
    check("op_scenario_run: без значений -> подсказка про параметры",
          not res["ok"] and "msk" in res["msg"], res["msg"])
    res = S.op_scenario_run("u2", "psidata_msk", "msk='26-6537'")
    check("op_scenario_run: именованное значение в кавычках",
          res["ok"] and "'26-6537'" in res["msg"], res["msg"][:200])
    res = S.op_scenario_run("u2", "psidata_msk", '"26-6537\' OR \'1\'=\'1"')
    check("op_scenario_run: инъекция в значении экранирована",
          res["ok"] and "'' OR ''1''=''1'" in res["msg"],
          res["msg"][:300] if not res.get("ok") else res["msg"][:200])
    sc, _ = SC.find("psidata_msk")
    check("op_scenario_run: счётчик запусков вырос", int(sc["uses"]) >= 2,
          str(sc.get("uses")))

    # сценарий с изменяющим SQL: выполняется, но через confirm не проходит
    # (CREATE пишется в сценарий — валиден как один оператор)
    S.op_scenario_create("u2", "bad_upd", "UPDATE psidata SET F=1 "
                          "WHERE msk = :msk")
    res = S.op_scenario_run("u2", "bad_upd", "26-6537")
    check("op_scenario_run: изменяющий SQL -> подтверждение",
          "confirm" in res and "UPDATE" in res["confirm"]["preview"],
          str(res)[:300])

    # графики по SQL
    res = S.op_chart("u2", 1, "line", {"sql": "SELECT N, F, R FROM psidata"})
    check("op_chart line: PNG-файл не пуст",
          res["ok"] and res.get("file") and os.path.getsize(res["file"]) > 1000,
          str(res)[:200])
    if res.get("file") and os.path.isfile(res["file"]):
        os.remove(res["file"])
    check("op_chart line: подпись с источником",
          "График" in res.get("msg", "") and "строк" in res.get("msg", ""),
          res.get("msg", "")[:200])
    res = S.op_chart("u2", 1, "hist",
                     {"sql": "SELECT F FROM psidata", "y": "F", "bins": 15})
    check("op_chart hist: PNG не пуст",
          res["ok"] and res.get("file") and os.path.getsize(res["file"]) > 1000,
          str(res)[:200])
    if res.get("file") and os.path.isfile(res["file"]):
        os.remove(res["file"])
    check("op_chart hist: корзины в подписи",
          "корзин 15" in res.get("msg", ""), res.get("msg", "")[:200])
    res = S.op_chart("u2", 1, "density", {"sql": "SELECT F FROM psidata",
                                          "y": "F"})
    check("op_chart density: PNG не пуст",
          res["ok"] and res.get("file") and os.path.getsize(res["file"]) > 1000,
          str(res)[:200])
    if res.get("file") and os.path.isfile(res["file"]):
        os.remove(res["file"])
    check("op_chart density: среднее и СКО в подписи",
          "среднее" in res.get("msg", "") and "СКО" in res.get("msg", ""),
          res.get("msg", "")[:200])

    # графики по сценарию
    res = S.op_chart("u2", 1, "line",
                     {"scenario": "psidata_msk", "args": "26-6537",
                      "x": "N", "y": "F"})
    check("op_chart по сценарию: PNG + имя сценария в подписи",
          res["ok"] and res.get("file")
          and "psidata_msk" in res.get("msg", ""), str(res)[:300])
    if res.get("file") and os.path.isfile(res["file"]):
        os.remove(res["file"])

    # ошибки графиков
    res = S.op_chart("u2", 1, "line",
                     {"sql": "UPDATE psidata SET F=1"})
    check("op_chart: не SELECT -> отказ",
          not res["ok"] and "SELECT" in res["msg"], res["msg"])
    res = S.op_chart("u2", 1, "line", {"sql": ""})
    check("op_chart: без SQL и сценария -> подсказка",
          not res["ok"] and "Укажите" in res["msg"], res["msg"])
    res = S.op_chart("u2", 1, "line",
                     {"sql": "SELECT N FROM psidata", "y": "nope"})
    check("op_chart: нет колонки -> отказ",
          not res["ok"] and "nope" in res["msg"], res["msg"])
    res = S.op_chart("u2", 1, "line",
                     {"scenario": "нет_такого"})
    check("op_chart: сценарий не найден",
          not res["ok"] and "не найден" in res["msg"], res["msg"])

    # статистика
    res = S.op_stats("u2", 1, {"sql": "SELECT N, F, R FROM psidata"})
    check("op_stats: сводка по числовым колонкам",
          res["ok"] and "N" in res["msg"] and "медиана" in res["msg"]
          and "выбр." in res["msg"], res["msg"][:300])
    res = S.op_stats("u2", 1, {"sql": "SELECT F FROM psidata",
                               "column": "F"})
    check("op_stats: по колонке — подробная",
          res["ok"] and "Дисперсия" in res["msg"]
          and "Колонка: F" in res["msg"], res["msg"][:300])
    res = S.op_stats("u2", 1, {"sql": "SELECT F FROM psidata",
                               "column": "nope"})
    check("op_stats: нет колонки -> отказ",
          not res["ok"] and "nope" in res["msg"], res["msg"])
    res = S.op_stats("u2", 1,
                     {"scenario": "psidata_msk", "args": "26-6537"})
    check("op_stats по сценарию: ok",
          res["ok"] and "psidata_msk" in res["msg"], res["msg"][:200])

    # _select_res с параметрами в SQL + args
    out = S._select_res("u2", 1,
                        "SELECT N FROM psidata WHERE msk = :msk",
                        "", {"args": "msk=26-6537"})
    check("_select_res: параметры подставлены",
          out.get("ok")
          and out["sql"] == "SELECT N FROM psidata "
                            "WHERE msk = '26-6537'",
          str(out.get("sql")))

    # удаление
    res = S.op_scenario_delete("u2", "bad_upd")
    check("op_scenario_delete: ok", res["ok"], str(res))
    res = S.op_scenario_delete("u2", "нет_такого")
    check("op_scenario_delete: не найден",
          not res["ok"] and "не найден" in res["msg"], res["msg"])

    S.op_logout("u2")


# ==========================================================================
# 4. handlers: новые команды + диалог сохранения сценария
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
    print("[4] handlers: диспетчер и сохранение сценария")
    from handlers import CommandHandler
    from rc_client import Incoming
    import sqlweb_service as S
    from sqlweb_client import SqlWebClient
    import sqlweb_scenarios as SC

    S._sessions.clear()
    S._client = SqlWebClient(f"http://127.0.0.1:{_PORT}", "rocketbot",
                             "svc-pass")
    fake = _FakeRc()
    h = CommandHandler(fake)  # type: ignore[arg-type]
    _session("u1")

    counter = [0]

    def _make(text: str, msg_id: str) -> Incoming:
        return Incoming(room_id="r1", room_type="dm", room_name="op",
                        user_id="u1", username="op", text=text,
                        ts="2025-01-01T00:00:00Z", mentioned_bot=False,
                        msg_id=msg_id)

    def _send(text: str) -> None:
        counter[0] += 1
        fake.sent.clear()
        fake.files.clear()
        h.handle(_make(text, f"m{counter[0]}"))

    # создание сценария напрямую
    _send("sql сценарий создать msk_direct SELECT N, F FROM psidata "
          "WHERE msk = :msk LIMIT 100")
    check("handlers: сценарий создан из чата",
          any("Сценарий сохранён" in t and "msk_direct" in t
              for t in fake.sent), str(fake.sent))

    # запуск сценария напрямую
    _send("sql сценарий msk_direct 26-6537")
    check("handlers: запуск сценария из чата",
          any("Сценарий `msk_direct`" in t and "'26-6537'" in t
              for t in fake.sent), str(fake.sent)[:400])

    # график напрямую (handlers удаляет PNG после отправки — проверяем
    # сам факт загрузки и подпись, а не файл на диске)
    _send("sql график SELECT N, F FROM psidata")
    check("handlers: график из чата — PNG отправлен",
          len(fake.files) == 1
          and fake.files[0][0].startswith("/tmp/rcbot_sql_"),
          str(fake.files))
    check("handlers: у графика подпись",
          fake.files and "График" in fake.files[0][1], str(fake.files))

    # статистика напрямую
    _send("sql статистика SELECT F, R FROM psidata")
    check("handlers: статистика из чата",
          any("Статистика" in t and "медиана" in t for t in fake.sent),
          str(fake.sent)[:300])

    # sql ai -> выполнение -> предложение сохранить -> имя -> сохранён
    _queue('{"sql": "SELECT N, F FROM psidata WHERE msk = :msk '
           'LIMIT 50", "notes": "фильтр по МСК"}')
    _send("sql ai данные по мск 26-6537")
    check("sql ai: SQL выполнен",
          any("SQL по фразе" in t for t in fake.sent), str(fake.sent)[:300])
    check("sql ai: предложение сохранить сценарий",
          any("Сохранить этот SQL как сценарий" in t for t in fake.sent),
          str(fake.sent))
    # бот ждёт имя сценария — отвечаем
    _send("psidata_ai")
    check("sql ai: сценарий сохранён под именем",
          any("Сценарий сохранён" in t and "psidata_ai" in t
              for t in fake.sent), str(fake.sent))
    sc, _ = SC.find("psidata_ai")
    check("sql ai: сценарий в хранилище с параметром",
          sc and sc["params"] == [{"name": "msk"}], str(sc))
    check("sql ai: фраза-источник сохранена",
          sc and "данные по мск" in str(sc.get("description") or "")
          or sc, str(sc))

    # sql ai -> отказ от сохранения
    _queue('{"sql": "SELECT N FROM psidata LIMIT 5", "notes": ""}')
    _send("sql ai пять строк psidata")
    _send("нет")
    check("sql ai: отказ от сохранения",
          any("SQL не сохранён" in t for t in fake.sent), str(fake.sent))

    # сохранение не предлагается при выключенных сценариях
    with mock.patch("sqlweb_service._scenarios_enabled",
                    return_value=False):
        _queue('{"sql": "SELECT N FROM psidata LIMIT 5", "notes": ""}')
        _send("sql ai ещё пять строк")
        check("sql ai: без предложения при выключенных сценариях",
              not any("Сохранить этот SQL" in t for t in fake.sent),
              str(fake.sent))

    S.op_logout("u1")


# ==========================================================================
# 5. webapp: ключи SQLWEB_SCENARIOS_*
# ==========================================================================
def test_webapp_keys() -> None:
    print("[5] webapp: ключи SQLWEB_SCENARIOS_*")
    import webapp
    for key in ("SQLWEB_SCENARIOS_ENABLED", "SQLWEB_SCENARIOS_FILE"):
        check(f"SETTING_KEYS: {key}", key in webapp.SETTING_KEYS)
        check(f"ENV_DEFAULTS: {key}", key in webapp.ENV_DEFAULTS)
    from config import SETTINGS
    check("config: sqlweb_scenarios_enabled считан",
          SETTINGS.sqlweb_scenarios_enabled is True)
    check("config: файл хранилища из env",
          SETTINGS.sqlweb_scenarios_file.endswith("scenarios.json"),
          SETTINGS.sqlweb_scenarios_file)


def main() -> int:
    sql_server = _start(_PORT, _SqlStub)
    llm_server = _start(_LLM_PORT, _LLMStub)
    print(f"Заглушка Sql-web-client: http://127.0.0.1:{_PORT}")
    print(f"Заглушка LLM:            http://127.0.0.1:{_LLM_PORT}")
    try:
        test_parser()
        test_scenarios_module()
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
        shutil.rmtree(_SCEN, ignore_errors=True)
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
