"""Автотесты сохранённых команд бота (ветка feat/sqlweb-commands).

Запуск: python tests_commands.py
Настоящая MySQL не нужна: движок БД подменяется SQLite in-memory
(те же таблицы bot_commands / bot_command_categories, DDL переносимый),
клиент Sql-web-client и LLM — заглушки через unittest.mock.

Проверяются:
  * chat_parser: «Команда <имя> [<данные>]», «Команда Изменить|Удалить|
    Показать …», «Сценарий <SQL> Сохранить команду …» (включая < внутри
    SQL), «вход/выход», «список команд [категория …]», «категории»,
    «sql команды/категории/команда …», «sql ai команда …»; прежняя
    грамматика (help, sql ai, sql запрос) не задета; пароль маскируется;
  * command_service: разбор уровня доступа, плейсхолдеры {1}..{N}
    (числа, экранирование строк, ошибки), таблицы создаются, CRUD команд
    и категорий, сессии входа, проверка прав (SQL/Общая/Скрытая/Доступ),
    выполнение через клиент Sql-web-client (SELECT сразу, изменяющие —
    подтверждение, сценарий из нескольких операторов), применение
    подтверждений cmd_run/cmd_save/cmd_delete;
  * sqlweb_service.op_ai_command_create: LLM пишет сценарий -> подтверждение
    cmd_save -> команда сохранена;
  * handlers: сквозной прогон сообщений (help с общими командами,
    выполнение, вход, подтверждение «да»);
  * webapp: ключи DB_BOT_COMMANDS_TABLE / DB_BOT_CATEGORIES_TABLE.
"""
from __future__ import annotations

import os
import tempfile
import time
from unittest import mock

# --- настройки ДО импорта config (SETTINGS читает env один раз) ------------
os.environ["SQLWEB_ENABLED"] = "true"
os.environ["SQLWEB_BASE_URL"] = "http://127.0.0.1:9"
os.environ["SQLWEB_LOGIN"] = "rocketbot"
os.environ["SQLWEB_PASSWORD"] = "svc-pass"
os.environ["SQLWEB_DEFAULT_CONNECTION_ID"] = "1"
os.environ["SQLWEB_SESSION_HOURS"] = "1"
os.environ["SQLWEB_PAGE_SIZE"] = "10"
os.environ["SQLWEB_CELL_LIMIT"] = "24"
os.environ["SQLWEB_QUERY_PDF"] = "true"
os.environ["SQLWEB_PDF_ROWS_MIN"] = "50"
os.environ["SQLWEB_LLM_ENABLED"] = "true"
os.environ["SQLWEB_LLM_SQL"] = "true"
os.environ["LLM_ENABLED"] = "true"
os.environ["BOT_REPORTS_DIR"] = tempfile.mkdtemp(prefix="cmd_reports_")
os.environ["BOT_LOG_LEVEL"] = "ERROR"
os.environ["TELEMETRY_DB_PATH"] = os.path.join(
    tempfile.mkdtemp(prefix="cmd_telemetry_"), "telemetry.db")

import sqlalchemy
from sqlalchemy.pool import StaticPool

# --- заглушки: БД = SQLite in-memory, клиент Sql-web-client, LLM -----------
_ENGINE = sqlalchemy.create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool)
mock.patch("db.get_engine", return_value=_ENGINE).start()


class _FakeSqlWebClient:
    """Заглушка клиента Sql-web-client: подключения, таблицы, SQL."""

    def __init__(self):
        self.queries: list[str] = []
        self.scripts: list[str] = []

    def connections(self):
        return [{"id": 1, "name": "Производственная", "kind": "mysql",
                 "read_only": False, "latest_status": {"status": "up"}}]

    def tables(self, conn_id, database=""):
        return [{"name": "psidata"}, {"name": "specification"}]

    def structure(self, conn_id, table, database=""):
        return {"table": table, "columns": [
            {"name": "id", "data_type": "int", "nullable": False},
            {"name": "name", "data_type": "varchar", "nullable": True}],
            "primary_key": ["id"], "indexes": [], "ddl": ""}

    def query(self, conn_id, sql, **kw):
        self.queries.append(sql)
        return {"kind": "select", "columns": ["id", "name"],
                "rows": [[1, "тест"], [2, "х"]],
                "row_count": 2, "duration_ms": 7}

    def script(self, conn_id, sql, **kw):
        self.scripts.append(sql)
        stmts = [s for s in sql.split(";") if s.strip()]
        return {"executed_statements": len(stmts),
                "total_statements": len(stmts),
                "results": [{"status": "ok", "sql": s, "kind": "execute",
                             "row_count": 1, "statement_index": i + 1}
                            for i, s in enumerate(stmts)],
                "duration_ms": 11}


_FAKE = _FakeSqlWebClient()
mock.patch("sqlweb_service.client", lambda: _FAKE).start()

_LLM_SQL = {"sql": "SELECT id FROM psidata ORDER BY id DESC LIMIT {1}",
            "notes": ""}
mock.patch("sqlweb_llm.generate_sql",
           lambda phrase, conn, schema: {"ok": True, **_LLM_SQL}).start()

import auth_service
import chat_parser
import command_service
import handlers
import sqlweb_service
import webapp
from rc_client import Incoming

_FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    status = "ok" if cond else "ПРОВАЛ"
    line = f"  [{status}] {name}" + (f" — {detail}" if detail and not cond else "")
    print(line)
    if not cond:
        _FAILS.append(f"{name}: {detail}")


def _sql_session(user_id: str, username: str = "chief") -> None:
    """Сессия SQL-режима (администратор) — как после `sql вход`."""
    sqlweb_service._sessions[user_id] = {
        "username": username, "role": "Администратор", "mode": "db",
        "expires": time.time() + 3600, "conn_cache": [],
        "conn_id": None, "rows_ctx": None,
    }


def _user_session(user_id: str, role: str) -> None:
    """Сессия команд (вход для роли) — как после `вход`."""
    command_service._user_sessions[user_id] = {
        "username": user_id, "role": role,
        "expires": time.time() + 3600,
    }


def _clean_db() -> None:
    """Очистить команды/категории между секциями (таблицы остаются)."""
    command_service._ensure_tables()
    db = command_service.db
    db.execute_write(f"DELETE FROM `{command_service._table_commands()}`")
    db.execute_write(f"DELETE FROM `{command_service._table_categories()}`")
    command_service._ensure_category(command_service.DEFAULT_CATEGORY)


# ==========================================================================
# 1. chat_parser: грамматика сохранённых команд
# ==========================================================================
def test_parser() -> None:
    print("[1] chat_parser: сохранённые команды")
    from chat_parser import parse, parse_user_commands

    p = parse("Команда <последние>")
    check("Команда <имя> -> cmd_run",
          p and p["intent"] == "cmd_run"
          and p["params"]["name"] == "последние"
          and p["params"]["data"] == [] and not p["params"]["bad"], str(p))
    p = parse("команда <стат> <456> <FL>")
    check("Команда <имя> <данные> -> данные списком",
          p and p["intent"] == "cmd_run"
          and p["params"]["data"] == ["456", "FL"], str(p))
    p = parse("Команда <имя> данные без скобок")
    check("Команда + мусорный хвост -> bad",
          p and p["intent"] == "cmd_run" and p["params"]["bad"], str(p))
    p = parse("Команда бота не работает")
    check("проза «Команда …» без <> не перехватывается",
          p is None or p["intent"] != "cmd_run", str(p))

    p = parse("Команда Изменить <стат> категория <отчёты> доступ <Общая>")
    check("Команда Изменить … -> cmd_modify",
          p and p["intent"] == "cmd_modify"
          and p["params"]["name"] == "стат"
          and p["params"]["category"] == "отчёты"
          and p["params"]["access_spec"] == "Общая", str(p))
    p = parse("Команда Изменить <стат> доступ <Доступ:Администратор,Технолог>")
    check("Команда Изменить только доступ",
          p and p["params"]["access_spec"] == "Доступ:Администратор,Технолог"
          and p["params"]["category"] == "", str(p))
    p = parse("Команда изменить <стат>")
    check("Команда Изменить без опций",
          p and p["intent"] == "cmd_modify" and p["params"]["name"] == "стат",
          str(p))
    p = parse("Команда Удалить <стат>")
    check("Команда Удалить -> cmd_delete",
          p and p["intent"] == "cmd_delete", str(p))
    p = parse("Команда Показать <стат>")
    check("Команда Показать -> cmd_show",
          p and p["intent"] == "cmd_show", str(p))

    p = parse("Сценарий <SELECT * FROM psidata WHERE id < 10 AND b > 2> "
              "Сохранить команду <последние> категория <отчёты> "
              "доступ <Доступ:Администратор,Технолог>")
    check("Сценарий с < внутри SQL + опции -> cmd_save",
          p and p["intent"] == "cmd_save"
          and p["params"]["body"] == "SELECT * FROM psidata WHERE id < 10 AND b > 2"
          and p["params"]["name"] == "последние"
          and p["params"]["category"] == "отчёты"
          and p["params"]["access_spec"] == "Доступ:Администратор,Технолог",
          str(p))
    p = parse("Сценарий <SELECT 1> Сохранить команду <один>")
    check("Сценарий без опций -> дефолты (пустые)",
          p and p["intent"] == "cmd_save"
          and p["params"]["category"] == ""
          and p["params"]["access_spec"] == "", str(p))
    p = parse("Сценарий <SELECT 1>")
    check("Сценарий без «Сохранить команду» не перехватывается",
          parse_user_commands("Сценарий <SELECT 1>") is None, str(p))

    p = parse("вход ivan secret")
    check("вход <логин> <пароль> -> user_login",
          p and p["intent"] == "user_login"
          and p["params"] == {"login": "ivan", "password": "secret"}, str(p))
    p = parse('вход "Прокофьев Д.В." мой пароль')
    check("вход с логином в кавычках",
          p and p["params"]["login"] == "Прокофьев Д.В."
          and p["params"]["password"] == "мой пароль", str(p))
    p = parse("выход")
    check("выход -> user_logout",
          p and p["intent"] == "user_logout", str(p))

    p = parse("список команд")
    check("список команд -> cmd_list",
          p and p["intent"] == "cmd_list" and p["params"]["category"] == "",
          str(p))
    p = parse("список команд категория <отчёты>")
    check("список команд категория <имя>",
          p and p["params"]["category"] == "отчёты", str(p))
    p = parse("список команд отчёты")
    check("список команд <имя категории>",
          p and p["params"]["category"] == "отчёты", str(p))
    check("категории -> cmd_categories",
          parse("категории")["intent"] == "cmd_categories")
    check("список категорий -> cmd_categories",
          parse("список категорий")["intent"] == "cmd_categories")

    # --- SQL-режим ---------------------------------------------------------
    p = parse("sql команды")
    check("sql команды -> cmd_list",
          p and p["intent"] == "sqlweb"
          and p["params"]["cmd"] == "cmd_list", str(p))
    p = parse("sql команды категория <отчёты>")
    check("sql команды категория <имя>",
          p and p["params"]["category"] == "отчёты", str(p))
    check("sql категории -> cmd_categories",
          parse("sql категории")["params"]["cmd"] == "cmd_categories")
    p = parse("sql команда <последние> <10>")
    check("sql команда <имя> <данные> -> cmd_run",
          p and p["params"]["cmd"] == "cmd_run"
          and p["params"]["name"] == "последние"
          and p["params"]["data"] == ["10"], str(p))
    p = parse("sql команда изменить <стат> доступ <Скрытая>")
    check("sql команда изменить -> cmd_modify",
          p and p["params"]["cmd"] == "cmd_modify"
          and p["params"]["access_spec"] == "Скрытая", str(p))
    p = parse("sql ai команда <последние> категория <отчёты> доступ <Общая> "
              "10 последних строк psidata")
    check("sql ai команда … -> nl_cmd_create",
          p and p["params"]["cmd"] == "nl_cmd_create"
          and p["params"]["name"] == "последние"
          and p["params"]["category"] == "отчёты"
          and p["params"]["access_spec"] == "Общая"
          and p["params"]["phrase"] == "10 последних строк psidata", str(p))

    # --- прежняя грамматика не задета --------------------------------------
    check("help прежний", parse("help")["intent"] == "help")
    check("«команды» (голое) по-прежнему help",
          parse("команды")["intent"] == "help")
    check("sql help прежний",
          parse("sql help")["params"]["cmd"] == "help")
    check("sql ai прежний",
          parse("sql ai 10 строк")["params"]["cmd"] == "nl_sql")
    check("sql запрос прежний",
          parse("sql запрос SELECT 1")["params"]["cmd"] == "query")
    check("спецификация не задета",
          parse("спецификация РК507-98.415М-220")["intent"] == "spec_show")


def test_mask_password() -> None:
    print("[2] chat_parser: маскирование пароля")
    check("вход <логин> <пароль> маскируется",
          chat_parser.mask_password("вход ivan secret") == "вход ivan ***",
          chat_parser.mask_password("вход ivan secret"))
    check("sql вход прежний",
          chat_parser.mask_password("sql вход ivan secret")
          == "sql вход ivan ***")


# ==========================================================================
# 2. command_service: уровни доступа и плейсхолдеры
# ==========================================================================
def test_access_spec() -> None:
    print("[3] command_service: parse_access_spec / validate / label")
    a, r, e = command_service.parse_access_spec("SQL")
    check("SQL", a == "sql" and r == [] and e is None, str((a, r, e)))
    a, r, e = command_service.parse_access_spec("Общая")
    check("Общая", a == "public" and e is None, str((a, r, e)))
    a, r, e = command_service.parse_access_spec("общий")
    check("общий -> public", a == "public", str(a))
    a, r, e = command_service.parse_access_spec("Скрытая")
    check("Скрытая", a == "hidden", str(a))
    a, r, e = command_service.parse_access_spec("Доступ:Администратор,Технолог")
    check("Доступ:роли через запятую",
          a == "roles" and r == ["Администратор", "Технолог"] and e is None,
          str((a, r, e)))
    a, r, e = command_service.parse_access_spec("Доступ Администратор,Технолог")
    check("Доступ + пробел + роли", a == "roles" and len(r) == 2, str((a, r)))
    a, r, e = command_service.parse_access_spec("Доступ,Администратор")
    check("Доступ,роль", a == "roles" and r == ["Администратор"], str((a, r)))
    a, r, e = command_service.parse_access_spec("Доступ")
    check("Доступ без ролей -> ошибка", a == "roles" and e is not None,
          str((a, e)))
    a, r, e = command_service.parse_access_spec("Неведомо")
    check("неизвестный уровень -> ошибка", a is None and e is not None,
          str((a, e)))
    a, r, e = command_service.parse_access_spec("")
    check("пустой уровень -> ошибка", a is None and e is not None)

    check("метка Доступ с ролями",
          command_service.access_label("roles", ["А", "Б"]) == "Доступ: А, Б")
    check("метка Общая", command_service.access_label("public", []) == "Общая")
    check("имя с <имя> валидно",
          command_service.validate_name("стат-2.0") is None)
    check("пустое имя -> ошибка",
          command_service.validate_name("") is not None)
    check("имя со скобками -> ошибка",
          command_service.validate_name("<плохо>") is not None)


def test_expand_body() -> None:
    print("[4] command_service: плейсхолдеры {1}..{N}")
    sql, e = command_service.expand_body("SELECT 1", [])
    check("без плейсхолдеров и данных: как есть",
          sql == "SELECT 1" and e is None, str((sql, e)))
    sql, e = command_service.expand_body("SELECT {1}", ["456"])
    check("число подставляется без кавычек",
          sql == "SELECT 456" and e is None, str((sql, e)))
    sql, e = command_service.expand_body("SELECT {1}", ["Иван"])
    check("текст — в кавычках", sql == "SELECT 'Иван'", str(sql))
    sql, e = command_service.expand_body("SELECT {1}", ["O'Brien"])
    check("кавычка экранируется", sql == "SELECT 'O''Brien'", str(sql))
    sql, e = command_service.expand_body("SELECT {1}", ["45,6"])
    check("дробь с запятой -> 45.6", sql == "SELECT 45.6", str(sql))
    sql, e = command_service.expand_body("WHERE id={1} AND n={2}",
                                         ["7", "abc"])
    check("два плейсхолдера",
          sql == "WHERE id=7 AND n='abc'", str(sql))
    sql, e = command_service.expand_body("SELECT {1}", [])
    check("нет данных -> ошибка", e is not None and "требует" in e, e)
    sql, e = command_service.expand_body("SELECT 1", ["x"])
    check("данные без плейсхолдеров -> ошибка",
          e is not None and "не принимает" in e, e)
    sql, e = command_service.expand_body("SELECT {1}", ["1", "2"])
    check("лишние данные -> ошибка",
          e is not None and "принимает 1" in e, e)
    sql, e = command_service.expand_body("SELECT {2}", ["1", "2"])
    check("{2} берёт второе данное", sql == "SELECT 2", str(sql))


# ==========================================================================
# 3. command_service: таблицы и CRUD
# ==========================================================================
def test_crud() -> None:
    print("[5] command_service: таблицы, CRUD, категории")
    _clean_db()
    db = command_service.db
    names = [r["name"] for r in db.fetchall(
        "SELECT name FROM sqlite_master WHERE type='table'")]
    check("таблица bot_commands создана",
          command_service._table_commands() in names, str(names))
    check("таблица категорий создана",
          command_service._table_categories() in names, str(names))

    res = command_service.save_command(
        "последние", "SELECT * FROM psidata ORDER BY id DESC LIMIT 10",
        created_by="chief")
    check("сохранение новой команды", res.get("ok"), res.get("msg"))
    cmd = command_service.get_command("последние")
    check("категория по умолчанию «все»",
          cmd and cmd["category"] == "все", str(cmd))
    check("доступ по умолчанию sql",
          cmd and cmd["access"] == "sql", str(cmd))
    check("автор записан", cmd and cmd["created_by"] == "chief", str(cmd))
    check("имя ищется без учёта регистра",
          command_service.get_command("ПОСЛЕДНИЕ") is not None)

    res = command_service.save_command(
        "стат-мск", "SELECT {1} FROM psidata", category="отчёты",
        access="public", created_by="chief")
    check("сохранение с категорией и доступом", res.get("ok"), res.get("msg"))
    check("категория «отчёты» создана автоматически",
          "отчёты" in command_service.list_categories(),
          str(command_service.list_categories()))
    check("категория «все» в справочнике",
          "все" in command_service.list_categories())

    res = command_service.save_command(
        "последние", "SELECT 42", created_by="other")
    check("перезапись существующей", res.get("ok"), res.get("msg"))
    check("автор при перезаписи = последний сохранивший",
          command_service.get_command("последние")["created_by"] == "other")

    cmds = command_service.list_commands()
    check("list_commands: 2 команды", len(cmds) == 2, str(len(cmds)))
    check("list_commands отсортирован по имени",
          [c["name"] for c in cmds] == ["последние", "стат-мск"])
    check("list_commands(категория)",
          [c["name"] for c in command_service.list_commands("отчёты")]
          == ["стат-мск"])

    res = command_service.update_command("стат-мск", category="общее")
    check("изменение категории", res.get("ok")
          and "категория" in res.get("msg", ""), res.get("msg"))
    check("категория сменилась",
          command_service.get_command("стат-мск")["category"] == "общее")
    res = command_service.update_command(
        "стат-мск", access="roles", roles=["Технолог", "Администратор"])
    check("изменение доступа на Доступ",
          res.get("ok") and "доступ" in res.get("msg", ""), res.get("msg"))
    check("роли сохранились",
          command_service.get_command("стат-мск")["roles"]
          == ["Технолог", "Администратор"])
    res = command_service.update_command("стат-мск")
    check("изменение без опций -> «изменений нет»",
          res.get("ok") and "изменений нет" in res.get("msg", ""),
          res.get("msg"))

    res = command_service.delete_command("последние")
    check("удаление команды", res.get("ok"), res.get("msg"))
    check("команда удалена",
          command_service.get_command("последние") is None)


# ==========================================================================
# 4. command_service: сессии и права
# ==========================================================================
def test_sessions_access() -> None:
    print("[6] command_service: вход, сессии, check_access")
    _clean_db()
    command_service.save_command("pub", "SELECT 1", access="public")
    command_service.save_command("hid", "SELECT 2", access="hidden")
    command_service.save_command("sqlc", "SELECT 3", access="sql")
    command_service.save_command("tech", "SELECT 4", access="roles",
                                 roles=["Технолог"])

    sqlweb_service._sessions.clear()
    command_service._user_sessions.clear()

    # --- вход через мок авторизации -----------------------------------------
    with mock.patch("auth_service.authenticate_any_role",
                    return_value={"ok": True, "username": "Иван",
                                  "role": "Технолог", "mode": "db"}):
        res = command_service.op_login("u2", "@ivan", "ivan", "pass")
    check("вход: успех", res.get("ok"), res.get("msg"))
    sess = command_service.session_info("u2")
    check("сессия команд создана с ролью",
          sess and sess["role"] == "Технолог", str(sess))
    with mock.patch("auth_service.authenticate_any_role",
                    return_value={"ok": False, "error": "Неверный логин"}):
        res = command_service.op_login("u3", "@x", "x", "y")
    check("вход: неверный пароль -> отказ", not res.get("ok"))
    check("сессия не создана при отказе",
          command_service.session_info("u3") is None)

    rights = command_service.user_access("u2")
    check("user_access: роль из сессии",
          rights["role"] == "Технолог" and not rights["admin"], str(rights))

    _sql_session("adm")
    rights = command_service.user_access("adm")
    check("user_access: администратор",
          rights["admin"] and rights["role"] == "Администратор", str(rights))

    # --- check_access --------------------------------------------------------
    ok, _ = command_service.check_access("anon", command_service.get_command("pub"))
    check("Общая: доступна анониму", ok)
    ok, _ = command_service.check_access("anon", command_service.get_command("hid"))
    check("Скрытая: доступна анониму", ok)
    ok, why = command_service.check_access("anon", command_service.get_command("sqlc"))
    check("SQL: анониму отказ с подсказкой входа", not ok and "sql вход" in why,
          why)
    ok, _ = command_service.check_access("adm", command_service.get_command("sqlc"))
    check("SQL: администратору доступна", ok)
    ok, why = command_service.check_access("anon", command_service.get_command("tech"))
    check("Доступ: анониму отказ с подсказкой `вход`", not ok and "вход" in why,
          why)
    ok, _ = command_service.check_access("u2", command_service.get_command("tech"))
    check("Доступ: совпадающая роль проходит", ok)
    command_service._user_sessions["u4"] = {
        "username": "u4", "role": "Оператор", "expires": time.time() + 600}
    ok, why = command_service.check_access("u4", command_service.get_command("tech"))
    check("Доступ: чужая роль -> отказ", not ok and "Технолог" in why, why)
    ok, _ = command_service.check_access("adm", command_service.get_command("tech"))
    check("Доступ: администратору доступна", ok)

    res = command_service.op_logout("u2")
    check("выход закрывает сессию команд", res.get("ok")
          and command_service.session_info("u2") is None)
    res = command_service.op_logout("adm")
    check("выход закрывает и режим SQL",
          res.get("ok") and sqlweb_service.session_info("adm") is None)


# ==========================================================================
# 5. command_service: выполнение команд
# ==========================================================================
def test_run() -> None:
    print("[7] command_service: выполнение (SELECT/UPDATE/скрипт)")
    _clean_db()
    sqlweb_service._sessions.clear()
    command_service._user_sessions.clear()
    _FAKE.queries.clear()
    _FAKE.scripts.clear()
    command_service.save_command("pub", "SELECT id FROM psidata",
                                 access="public")
    command_service.save_command("поиск", "SELECT * FROM psidata "
                                 "WHERE name = {1}", access="public")
    command_service.save_command("del", "DELETE FROM t WHERE id = {1}",
                                 access="public")
    command_service.save_command("pack", "SELECT 1; SELECT 2",
                                 access="public")

    res = command_service.op_run("anon", "@a", "нет-такой", [])
    check("выполнение несуществующей -> ошибка", not res.get("ok")
          and "не найдена" in res.get("msg", ""), res.get("msg"))

    command_service.save_command("s", "SELECT 9", access="sql")
    res = command_service.op_run("anon", "@a", "s", [])
    check("уровень SQL без входа -> отказ", not res.get("ok")
          and "sql вход" in res.get("msg", ""), res.get("msg"))

    res = command_service.op_run("anon", "@a", "pub", [])
    check("SELECT выполняется сразу", res.get("ok")
          and "pub" in res.get("msg", "") and len(_FAKE.queries) == 1,
          res.get("msg"))
    check("SQL ушел на сервер как есть",
          _FAKE.queries[-1] == "SELECT id FROM psidata", _FAKE.queries[-1])

    res = command_service.op_run("anon", "@a", "поиск", ["Иван"])
    check("плейсхолдер подставлен (строка в кавычках)",
          res.get("ok") and _FAKE.queries[-1].endswith("= 'Иван'"),
          _FAKE.queries[-1])
    res = command_service.op_run("anon", "@a", "поиск", [])
    check("нет данных для плейсхолдера -> ошибка", not res.get("ok")
          and "требует 1 данных" in res.get("msg", ""), res.get("msg"))

    res = command_service.op_run("anon", "@a", "del", ["7"])
    check("изменяющая команда -> подтверждение",
          not res.get("ok") and res.get("confirm", {}).get("kind") == "cmd_run"
          and "DELETE" in res["confirm"]["preview"], str(res.get("confirm")))
    payload = res["confirm"]
    res2 = command_service.op_apply_confirm("anon", payload)
    check("подтверждение cmd_run выполняет SQL", res2.get("ok")
          and _FAKE.scripts or _FAKE.queries, res2.get("msg"))
    check("SQL выполнения = подставленный",
          (_FAKE.scripts[-1] if _FAKE.scripts else _FAKE.queries[-1])
          .endswith("= 7"))

    _FAKE.scripts.clear()
    res = command_service.op_run("anon", "@a", "pack", [])
    check("сценарий из нескольких операторов -> script",
          res.get("ok") and len(_FAKE.scripts) == 1, res.get("msg"))

    # команда уровня Доступ для вошедшего по роли
    command_service.save_command("tech", "SELECT 4", access="roles",
                                 roles=["Технолог"])
    res = command_service.op_run("anon", "@a", "tech", [])
    check("Доступ без входа -> отказ", not res.get("ok"))
    _user_session("u2", "Технолог")
    res = command_service.op_run("u2", "@ivan", "tech", [])
    check("Доступ с правильной ролью выполняется", res.get("ok"),
          res.get("msg"))


# ==========================================================================
# 6. command_service: сохранение, изменение, удаление, списки
# ==========================================================================
def test_save_modify_lists() -> None:
    print("[8] command_service: сохранение/изменение/удаление/списки")
    _clean_db()
    sqlweb_service._sessions.clear()
    command_service._user_sessions.clear()

    res = command_service.op_save_scenario("u9", "@a", "SELECT 1", "x", [])
    check("сохранение без сессии SQL -> отказ", not res.get("ok")
          and "sql вход" in res.get("msg", ""), res.get("msg"))

    _sql_session("adm")
    res = command_service.op_save_scenario(
        "adm", "@a", "SELECT {1} FROM psidata", "по-имени",
        category="отчёты", access="public")
    check("сохранение в SQL-режиме", res.get("ok"), res.get("msg"))
    check("подсказка выполнения с <1>",
          "Команда <по-имени> <1>" in res.get("msg", ""), res.get("msg"))
    check("команда в БД",
          command_service.get_command("по-имени") is not None)

    res = command_service.op_save_scenario(
        "adm", "@a", "SELECT 2", "по-имени", access="hidden")
    check("перезапись -> подтверждение cmd_save",
          res.get("confirm", {}).get("kind") == "cmd_save", str(res))
    res2 = command_service.op_apply_confirm("adm", res["confirm"])
    check("подтверждение cmd_save перезаписывает", res2.get("ok")
          and command_service.get_command("по-имени")["body"] == "SELECT 2",
          res2.get("msg"))

    res = command_service.op_save_scenario(
        "adm", "@a", "SELECT 3", "r", access="roles")
    check("Доступ без ролей -> ошибка", not res.get("ok"), res.get("msg"))

    res = command_service.op_save_scenario("adm", "@a", "SELECT 3", "<плохо>")
    check("плохое имя -> ошибка", not res.get("ok"))

    # --- изменение правками ---------------------------------------------------
    command_service.save_command("c1", "SELECT 1", access="public",
                                 category="общее")
    res = command_service.op_modify("anon", "c1", access="hidden")
    check("Изменить без сессии SQL -> отказ", not res.get("ok"))
    res = command_service.op_modify("adm", "c1", access="hidden")
    check("Изменить доступ", res.get("ok")
          and "Общая" in res.get("msg", "") and "Скрытая" in res.get("msg", ""),
          res.get("msg"))
    res = command_service.op_modify("adm", "нет-такой", access="hidden")
    check("Изменить несуществующую -> ошибка", not res.get("ok"))
    res = command_service.op_modify("adm", "c1", access="roles")
    check("Изменить на Доступ без ролей -> ошибка", not res.get("ok"))
    res = command_service.op_modify("adm", "c1", access=None, category=None)
    check("Изменить без опций -> подсказка", not res.get("ok")
          and "Укажите" in res.get("msg", ""), res.get("msg"))

    # --- удаление -------------------------------------------------------------
    res = command_service.op_delete_ask("anon", "c1")
    check("Удалить без сессии SQL -> отказ", not res.get("ok"))
    res = command_service.op_delete_ask("adm", "c1")
    check("Удалить -> подтверждение cmd_delete",
          res.get("confirm", {}).get("kind") == "cmd_delete", str(res))
    res2 = command_service.op_apply_confirm("adm", res["confirm"])
    check("подтверждение cmd_delete удаляет", res2.get("ok")
          and command_service.get_command("c1") is None, res2.get("msg"))

    # --- показ -----------------------------------------------------------------
    command_service.save_command("v", "SELECT 77", access="public")
    res = command_service.op_show("anon", "v")
    check("Показать: тело и параметры", res.get("ok")
          and "SELECT 77" in res.get("msg", ""), res.get("msg"))
    command_service.save_command("vs", "SELECT 78", access="sql")
    res = command_service.op_show("anon", "vs")
    check("Показать уровень SQL без входа -> отказ", not res.get("ok"))
    res = command_service.op_show("adm", "vs")
    check("Показать уровень SQL администратору", res.get("ok"))

    # --- списки ------------------------------------------------------------------
    command_service.save_command("p1", "SELECT 1", access="public",
                                 category="отчёты")
    command_service.save_command("h1", "SELECT 2", access="hidden")
    command_service.save_command("s1", "SELECT 3", access="sql")
    command_service.save_command("t1", "SELECT 4", access="roles",
                                 roles=["Технолог"])
    res = command_service.op_list("anon")
    check("список анониму: Общая+Скрытая без SQL/Доступ",
          res.get("ok") and res["msg"].count("<") >= 4
          and "p1" in res["msg"] and "h1" in res["msg"]
          and "s1" not in res["msg"] and "t1" not in res["msg"],
          res.get("msg", "")[:200])
    check("уровень доступа в списке", "Общая" in res["msg"]
          and "Скрытая" in res["msg"], "")
    _user_session("u2", "Технолог")
    res = command_service.op_list("u2")
    check("список по роли: + своя команда Доступ",
          "t1" in res["msg"] and "s1" not in res["msg"],
          res.get("msg", "")[:200])
    _sql_session("adm")
    res = command_service.op_list("adm")
    check("список администратору: все команды",
          all(x in res["msg"] for x in ("p1", "h1", "s1", "t1")),
          res.get("msg", "")[:200])
    res = command_service.op_list("anon", category="отчёты")
    check("список по категории", res.get("ok")
          and "p1" in res["msg"] and "h1" not in res["msg"],
          res.get("msg", "")[:200])
    res = command_service.op_list("anon", category="пусто-кат")
    check("пустая категория -> сообщение", not res.get("ok"))
    res = command_service.op_categories()
    check("категории со счётчиком", res.get("ok") and "отчёты" in res["msg"]
          and "все" in res["msg"], res.get("msg", ""))

    sqlweb_service._sessions.clear()
    command_service._user_sessions.clear()


# ==========================================================================
# 7. sqlweb_service.op_ai_command_create: LLM пишет и сохраняет
# ==========================================================================
def test_ai_command_create() -> None:
    print("[9] sql ai команда: LLM пишет сценарий + подтверждение")
    _clean_db()
    sqlweb_service._sessions.clear()
    command_service._user_sessions.clear()

    _sql_session("adm")
    res = sqlweb_service.op_ai_command_create(
        "adm", None, "последние", "10 последних строк psidata",
        category="отчёты", access_spec="Общая")
    check("LLM-создание: подтверждение cmd_save",
          res.get("confirm", {}).get("kind") == "cmd_save", str(res))
    payload = res.get("confirm") or {}
    check("в preview есть сценарий и параметры",
          "LIMIT {1}" in payload.get("preview", "")
          and "отчёты" in payload.get("preview", "")
          and "Общая" in payload.get("preview", ""),
          payload.get("preview", "")[:200])
    check("тело — SQL от LLM", payload.get("body") == _LLM_SQL["sql"])
    res2 = command_service.op_apply_confirm("adm", payload)
    check("«да» сохраняет команду", res2.get("ok"), res2.get("msg"))
    cmd = command_service.get_command("последние")
    check("команда сохранена с доступом Общая",
          cmd and cmd["access"] == "public" and cmd["category"] == "отчёты",
          str(cmd))

    res = sqlweb_service.op_ai_command_create(
        "adm", None, "<плохо>", "фраза")
    check("плохое имя -> ошибка", not res.get("ok"))
    res = sqlweb_service.op_ai_command_create("adm", None, "x2", "")
    check("пустое описание -> ошибка", not res.get("ok"))
    res = sqlweb_service.op_ai_command_create(
        "adm", None, "x3", "фраза", access_spec="Неведомо")
    check("плохой доступ -> ошибка", not res.get("ok"))
    sqlweb_service._sessions.clear()


# ==========================================================================
# 8. handlers: сквозной прогон
# ==========================================================================
class _FakeRC:
    def __init__(self):
        self.sent: list[tuple] = []

    def send_message(self, room_id, text):
        self.sent.append(("msg", text))

    def send_long(self, room_id, text, chunk_limit=3500):
        self.sent.append(("long", text))

    def upload_file(self, room_id, path, message=""):
        self.sent.append(("file", path))


def _inc(h, user_id, username, text, msg_id):
    return Incoming(room_id="R", room_type="dm", room_name=username,
                    user_id=user_id, username=username, text=text,
                    ts="2026-01-01T00:00:00Z", mentioned_bot=False,
                    msg_id=msg_id)


def test_handlers() -> None:
    print("[10] handlers: сообщения в чате")
    _clean_db()
    sqlweb_service._sessions.clear()
    command_service._user_sessions.clear()
    _FAKE.queries.clear()
    command_service.save_command("pub", "SELECT id FROM psidata",
                                 access="public")
    command_service.save_command("del", "DELETE FROM t WHERE id = {1}",
                                 access="public")

    rc = _FakeRC()
    h = handlers.CommandHandler(rc)

    h.handle(_inc(h, "u1", "alice", "help", "m1"))
    check("help содержит раздел общих команд",
          any("Сохранённые общие команды" in t and "pub" in t
              for _, t in rc.sent), str([t[:80] for _, t in rc.sent]))

    rc.sent.clear()
    h.handle(_inc(h, "u1", "alice", "Команда <pub>", "m2"))
    check("Команда <pub> выполняется из чата",
          any("pub" in t and "id" in t for _, t in rc.sent),
          str(rc.sent[:2]))

    rc.sent.clear()
    h.handle(_inc(h, "u1", "alice", "Команда <del> <7>", "m3"))
    check("изменяющая команда -> вопрос подтверждения",
          any("Подтвердите" in t and "DELETE" in t for _, t in rc.sent),
          str([t[:100] for _, t in rc.sent]))
    rc.sent.clear()
    h.handle(_inc(h, "u1", "alice", "да", "m4"))
    check("«да» выполняет подтверждённую команду",
          any("Команда <del>" in t for _, t in rc.sent),
          str([t[:120] for _, t in rc.sent]))
    rc.sent.clear()
    h.handle(_inc(h, "u1", "alice", "отмена", "m5"))
    check("«отмена» без активного подтверждения не ломает бота",
          not h._pending.get("R"), str(rc.sent))

    rc.sent.clear()
    with mock.patch("auth_service.authenticate_any_role",
                    return_value={"ok": True, "username": "Иван",
                                  "role": "Технолог", "mode": "db"}):
        h.handle(_inc(h, "u1", "alice", "вход иван пароль", "m6"))
    check("вход из чата приветствует с ролью",
          any("роль: Технолог" in t for _, t in rc.sent),
          str([t[:120] for _, t in rc.sent]))

    rc.sent.clear()
    h.handle(_inc(h, "u1", "alice",
                  "Сценарий <SELECT 42> Сохранить команду <новая>", "m7"))
    check("сохранение без SQL-режима -> подсказка входа",
          any("sql вход" in t for _, t in rc.sent),
          str([t[:120] for _, t in rc.sent]))

    rc.sent.clear()
    _sql_session("u1")
    h.handle(_inc(h, "u1", "alice", "sql команды", "m8"))
    check("sql команды выводит список с доступом",
          any("pub" in t and "Общая" in t for _, t in rc.sent),
          str([t[:120] for _, t in rc.sent]))
    sqlweb_service._sessions.clear()


# ==========================================================================
# 9. webapp: ключи настроек
# ==========================================================================
def test_webapp_keys() -> None:
    print("[11] webapp: ключи настроек")
    check("SETTING_KEYS: DB_BOT_COMMANDS_TABLE",
          "DB_BOT_COMMANDS_TABLE" in webapp.SETTING_KEYS)
    check("SETTING_KEYS: DB_BOT_CATEGORIES_TABLE",
          "DB_BOT_CATEGORIES_TABLE" in webapp.SETTING_KEYS)
    check("ENV_DEFAULTS: bot_commands",
          webapp.ENV_DEFAULTS.get("DB_BOT_COMMANDS_TABLE") == "bot_commands")
    check("ENV_DEFAULTS: bot_command_categories",
          webapp.ENV_DEFAULTS.get("DB_BOT_CATEGORIES_TABLE")
          == "bot_command_categories")
    check("TABLE_KEYS_NONEMPTY пополнен",
          "DB_BOT_COMMANDS_TABLE" in webapp.TABLE_KEYS_NONEMPTY
          and "DB_BOT_CATEGORIES_TABLE" in webapp.TABLE_KEYS_NONEMPTY)


# ==========================================================================
def main() -> int:
    test_parser()
    test_mask_password()
    test_access_spec()
    test_expand_body()
    test_crud()
    test_sessions_access()
    test_run()
    test_save_modify_lists()
    test_ai_command_create()
    test_handlers()
    test_webapp_keys()
    print()
    if _FAILS:
        print(f"ПРОВАЛЕНО: {len(_FAILS)}")
        for f in _FAILS:
            print("  -", f)
        return 1
    print("Все проверки пройдены.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
