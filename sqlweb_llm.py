"""LLM-помощники SQL-режима: естественные фразы и генерация SQL.

Две независимые функции, каждая выключается своей переменной .env:

  * parse_command(text) — вошедший администратор пишет фразу без префикса
    «sql», бот через LLM переводит её в команду режима. Контракт тот же,
    что у chat_parser.parse_sqlweb: {'intent': 'sqlweb', 'params': {...}}
    либо None. Вызывается ТОЛЬКО при активной сессии SQL-режима и когда
    детерминированный парсер не распознал сообщение (handlers._handle_inner).
    Выключатель: SQLWEB_LLM_ENABLED=false.

  * generate_sql(phrase, dialect, schema) — LLM сама пишет SQL по описанию
    на естественном языке (команда `sql ai <фраза>`, см.
    sqlweb_service.op_ai_sql). Выключатель: SQLWEB_LLM_SQL=false.

Безопасность:
  * права не меняются — команда проходит обычный конвейер SQL-режима
    (сессия «Администратор», подтверждение изменяющих операций «да»/«нет»);
  * модель получает ТОЛЬКО фразу пользователя и схему (имена таблиц,
    колонки, диалект) — данные БД и пароли в запросы к LLM не уходят;
  * parse_command не может открыть/закрыть сессию (login/logout/help
    исключены), сгенерированный SQL выполняется только по одному оператору.

Формат ответа модели — строгий JSON (как в ai_parser.py), мусор отрезается
_extract_json, параметры фильтруются белыми списками.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Optional

import llm_client
from config import SETTINGS

log = logging.getLogger(__name__)

# фраза длиннее этого обрезается (защита от промпта-простыни)
_PHRASE_MAX = 600
_SQL_MAX = 4000
_MAX_TOKENS_PARSE = 400
_MAX_TOKENS_SQL = 900

# модель вернула не JSON, но ответ похож на SQL — принимаем его целиком
_LOOKS_LIKE_SQL_RE = re.compile(
    r"^\s*(select|with|insert|update|delete|create|alter|drop|truncate|"
    r"replace|merge|show|desc|describe|explain)\b", re.I)


def _nl_enabled() -> bool:
    """LLM-разбор фраз включён (LLM_ENABLED и SQLWEB_LLM_ENABLED)."""
    return bool(SETTINGS.llm_enabled and SETTINGS.sqlweb_llm_enabled)


def _gen_enabled() -> bool:
    """LLM-генерация SQL включена (LLM_ENABLED и SQLWEB_LLM_SQL)."""
    return bool(SETTINGS.llm_enabled and SETTINGS.sqlweb_llm_sql)


def _extract_json(text: str) -> Optional[dict]:
    """Достать JSON-объект из ответа модели (с ограждениями от мусора)."""
    if not text:
        return None
    text = re.sub(r"```(?:json)?", "", text).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# ==========================================================================
# 1. Разбор естественных фраз -> команда SQL-режима
# ==========================================================================
# Команды, которые может выбрать LLM (login/logout/help исключены: сессией
# управляет только человек; справка отвечает детерминированный парсер).
_ALLOWED_CMDS = frozenset({
    "server", "connections", "databases", "tables", "structure", "rows",
    "next", "prev", "search", "query", "script", "insert", "update",
    "delete", "truncate", "drop", "export",
    "scenario_list", "scenario_show", "scenario_create", "scenario_delete",
    "scenario_run", "chart", "chart_hist", "chart_density", "chart_stats",
})

# белые списки параметров команд (всё прочее модель присылает зря)
_PARAM_ALLOW: dict[str, frozenset] = {
    "server": frozenset(),
    "connections": frozenset(),
    "databases": frozenset({"num"}),
    "tables": frozenset({"num", "database", "search"}),
    "structure": frozenset({"num", "table", "database"}),
    "rows": frozenset({"num", "table", "page", "page_size", "search",
                       "database", "sort_column", "sort_direction"}),
    "next": frozenset(),
    "prev": frozenset(),
    "search": frozenset({"num", "table", "search"}),
    "query": frozenset({"num", "sql", "database"}),
    "script": frozenset({"num", "sql", "database"}),
    "insert": frozenset({"num", "table", "pairs"}),
    "update": frozenset({"num", "table", "key", "pairs"}),
    "delete": frozenset({"num", "table", "key"}),
    "truncate": frozenset({"num", "table"}),
    "drop": frozenset({"num", "table"}),
    "export": frozenset({"num", "table", "fmt", "search"}),
    "scenario_list": frozenset(),
    "scenario_show": frozenset({"name"}),
    "scenario_create": frozenset({"name", "sql"}),
    "scenario_delete": frozenset({"name"}),
    "scenario_run": frozenset({"name", "args"}),
    "chart": frozenset({"num", "sql", "scenario", "args", "x", "y",
                        "database"}),
    "chart_hist": frozenset({"num", "sql", "scenario", "args", "y", "bins",
                             "database"}),
    "chart_density": frozenset({"num", "sql", "scenario", "args", "y",
                                "database"}),
    "chart_stats": frozenset({"num", "sql", "scenario", "args", "column",
                              "database"}),
}

# обязательный параметр каждой команды (нет — модель ошиблась, разбираем None)
_REQUIRED_PARAM: dict[str, tuple] = {
    "structure": ("table",),
    "rows": ("table",),
    "search": ("table",),
    "query": ("sql",),
    "script": ("sql",),
    "insert": ("table",),
    "update": ("table", "key"),
    "delete": ("table", "key"),
    "truncate": ("table",),
    "drop": ("table",),
    "export": ("table",),
    "scenario_show": ("name",),
    "scenario_create": ("name", "sql"),
    "scenario_delete": ("name",),
    "scenario_run": ("name",),
    "chart": ("sql", "scenario"),
    "chart_hist": ("sql", "scenario"),
    "chart_density": ("sql", "scenario"),
    "chart_stats": ("sql", "scenario"),
}

_INT_PARAMS = frozenset({"num", "page", "page_size", "bins"})

_COMMAND_PROMPT = """Ты — парсер команд режима SQL-сервера ассистента.
Пользователь вошёл в режим SQL и пишет фразу на естественном языке.
Преобразуй фразу в одну команду строго в формате JSON:
{"cmd": "<имя>", ...параметры...}
Доступные команды:
  server — статус SQL-сервера
  connections — список подключений
  databases — список баз данных
  tables {database, search} — список таблиц (search — поиск по имени)
  structure {table, database} — структура таблицы (колонки, ключи)
  rows {table, page, page_size, search, sort_column, sort_direction, database} — строки таблицы (sort_direction: "asc"/"desc")
  next / prev — следующая/предыдущая страница строк
  search {table, search} — поиск текста в таблице
  query {sql} — выполнить SQL; sql заполняй ТОЛЬКО если пользователь сам написал SQL-текст в команде
  script {sql} — выполнить пакет SQL; как query
  insert {table, pairs} — добавить строку; pairs — "колонка=значение; колонка2=значение2"
  update {table, key, pairs} — изменить строку по первичному ключу key
  delete {table, key} — удалить строку по первичному ключу
  truncate {table} — опустошить таблицу
  drop {table} — удалить таблицу целиком
  export {table, fmt, search} — выгрузить таблицу в файл (fmt: "xlsx"/"csv")
  scenario_list — список сохранённых SQL-сценариев
  scenario_show {name} — показать SQL и параметры сценария
  scenario_create {name, sql} — сохранить SQL-сценарий (sql — дословный SQL пользователя, может содержать :параметры)
  scenario_delete {name} — удалить сценарий
  scenario_run {name, args} — запустить сценарий; args — значения его параметров ("имя=значение" или по порядку)
  chart {sql|scenario, args, x, y, database} — линейный график по данным SELECT (x/y — имена колонок осей)
  chart_hist {sql|scenario, args, y, bins} — гистограмма колонки (bins — число корзин)
  chart_density {sql|scenario, args, y} — плотность распределения колонки
  chart_stats {sql|scenario, args, column} — статистика по данным SELECT (column — одна колонка, иначе все числовые)
Правила:
  * Отвечай ТОЛЬКО JSON, без пояснений и без markdown-блока.
  * Если фраза не про базы данных, таблицы или SQL — ответь {"cmd": "unknown"}.
  * Сам SQL не сочиняй: поле sql заполняется только дословным SQL-текстом пользователя.
  * Номер подключения указывай как num, только если пользователь назвал его явно.
  * Значения-числа передавай числами, остальное — строками.
Примеры:
  «покажи таблицы базы resonator» -> {"cmd": "tables", "database": "resonator"}
  «структура psidata» -> {"cmd": "structure", "table": "psidata"}
  «первые 20 строк psidata по убыванию id» -> {"cmd": "rows", "table": "psidata", "page": 1, "page_size": 20, "sort_column": "id", "sort_direction": "desc"}
  «дальше» -> {"cmd": "next"}
  «выгрузи csv users с текстом ван» -> {"cmd": "export", "table": "users", "fmt": "csv", "search": "ван"}
  «select id from users where age > 30» -> {"cmd": "query", "sql": "select id from users where age > 30"}
  «какие сценарии есть» -> {"cmd": "scenario_list"}
  «запусти сценарий psidata_msk со значением 26-6537» -> {"cmd": "scenario_run", "name": "psidata_msk", "args": "26-6537"}
  «построй график по сценарию psidata_msk 26-6537» -> {"cmd": "chart", "scenario": "psidata_msk", "args": "26-6537"}
  «гистограмма age из select age from users» -> {"cmd": "chart_hist", "sql": "select age from users", "y": "age"}
  «что на обед» -> {"cmd": "unknown"}"""


def parse_command(text: str) -> Optional[dict]:
    """Естественная фраза -> {'intent': 'sqlweb', 'params': {...}} или None.

    Вызывается только при активной сессии SQL-режима; при выключенном
    SQLWEB_LLM_ENABLED сразу None (без обращения к серверу LLM).
    """
    if not _nl_enabled():
        return None
    phrase = (text or "").strip()[:_PHRASE_MAX]
    if not phrase:
        return None
    messages = [
        {"role": "system", "content": _COMMAND_PROMPT},
        {"role": "user", "content": phrase},
    ]
    try:
        answer = llm_client.chat(messages, temperature=0.1,
                                 max_tokens=_MAX_TOKENS_PARSE)
    except llm_client.LLMError as e:
        log.warning("LLM-разбор фразы (SQL-режим) недоступен: %s", e)
        return None
    data = _extract_json(answer)
    if not data:
        log.warning("LLM-разбор фразы: не JSON в %r", answer[:200])
        return None
    cmd = str(data.get("cmd") or "").strip().lower()
    if cmd == "unknown":
        log.info("LLM-разбор фразы: не команда SQL-режима")
        return None
    if cmd not in _ALLOWED_CMDS:
        log.info("LLM-разбор фразы: команда %r вне белого списка", cmd)
        return None
    # LLM пишет SQL по фразе пользователя — тот же выключатель, что у `sql ai`
    if cmd in ("query", "script") and not _gen_enabled():
        log.info("LLM-разбор фразы: query/script отключён (SQLWEB_LLM_SQL=false)")
        return None
    params = _coerce_command_params(cmd, data)
    missing = [k for k in _REQUIRED_PARAM.get(cmd, ()) if not params.get(k)]
    if missing:
        log.info("LLM-разбор фразы: нет обязательных %s для %s", missing, cmd)
        return None
    log.info("LLM-разбор фразы: cmd=%s params=%s", cmd, params)
    return {"intent": "sqlweb", "params": {"cmd": cmd, **params}}


def _coerce_command_params(cmd: str, data: dict) -> dict:
    """Оставить только разрешённые параметры команды и поправить типы."""
    allowed = _PARAM_ALLOW.get(cmd, frozenset())
    out: dict = {}
    for key, val in (data.get("params") or data).items():
        if key == "cmd" or key not in allowed:
            continue
        if key in _INT_PARAMS:
            try:
                out[key] = int(float(str(val).replace(",", ".")))
            except (TypeError, ValueError):
                continue
            continue
        if key == "fmt":
            out[key] = "csv" if str(val).strip().lower() == "csv" else "xlsx"
            continue
        if key == "sort_column":
            col = str(val).strip().strip("`\"' ")
            if not col:
                continue
            out[key] = col
            continue
        if key == "sort_direction":
            d = str(val).strip().lower()
            if d.startswith("desc") or d in ("убыв", "по убыванию"):
                out[key] = "desc"
            else:
                out[key] = "asc"
            continue
        if not isinstance(val, (str, int, float)):
            continue
        sval = str(val).strip()
        if sval:
            out[key] = sval
    # сортировка: пара колонка+направление -> sort для op_rows
    if "sort_column" in out:
        out["sort"] = [{"column": out.pop("sort_column"),
                        "direction": out.pop("sort_direction", "asc")}]
    else:
        out.pop("sort_direction", None)
    # pairs перед разбором чистим от новых строк (LLM любит многострочные)
    if "pairs" in out:
        out["pairs"] = re.sub(r"\s*[\r\n]+\s*", "; ", out["pairs"])
    return out


# ==========================================================================
# 2. Генерация SQL по описанию (`sql ai <фраза>`)
# ==========================================================================
_SQL_PROMPT = """Ты — генератор SQL-запросов для СУБД {dialect}.
Схема базы ({table_count} таблиц; колонки перечислены не для всех таблиц):
{schema}
Правила:
  * Верни ТОЛЬКО JSON {{"sql": "...", "notes": "..."}} без markdown-блока.
  * Один оператор; точку с запятой в конце не ставь.
  * Используй только таблицы и колонки из схемы; если нужной таблицы нет —
    оставь sql пустым и объясни в notes.
  * Для выборок добавляй LIMIT (по умолчанию 200), если пользователь не
    попросил больше.
  * Изменяющие операторы (INSERT/UPDATE/DELETE/DDL) пиши только когда
    пользователь явно просит изменить данные.
  * Если по описанию нельзя составить корректный SQL —
    {{"sql": "", "notes": "причина"}}."""


def generate_sql(phrase: str, conn: dict, schema: str) -> dict:
    """SQL по фразе пользователя: {'ok', 'sql', 'notes'} или {'ok': False}.

    conn используется только для подписи диалекта (kind); schema — заранее
    собранный sqlweb_service текст схемы (имена таблиц/колонок, без данных).
    """
    if not _gen_enabled():
        return {"ok": False, "msg": "Генерация SQL через LLM выключена "
                "(SQLWEB_LLM_SQL=false)."}
    phrase = (phrase or "").strip()[:_PHRASE_MAX]
    if not phrase:
        return {"ok": False, "msg": "Пустая фраза — нечего превращать в SQL."}
    dialect = str(conn.get("kind") or "sql").strip().lower() or "sql"
    schema = (schema or "(схема недоступна)").strip()
    table_count = schema.count("\n") + 1
    prompt = _SQL_PROMPT.format(dialect=dialect, schema=schema,
                                table_count=table_count)
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": phrase},
    ]
    try:
        answer = llm_client.chat(messages, temperature=0.1,
                                 max_tokens=_MAX_TOKENS_SQL)
    except llm_client.LLMError as e:
        log.warning("LLM-генерация SQL недоступна: %s", e)
        return {"ok": False, "msg": f"LLM недоступна: {e}"}
    data = _extract_json(answer) or {}
    sql = _clean_sql(str(data.get("sql") or ""))
    notes = " ".join(str(data.get("notes") or "").split())
    if not sql and not data:
        # модель вернула не JSON, а готовый SQL — берём весь ответ
        raw = re.sub(r"```(?:sql)?|```", "", answer or "").strip()
        if _LOOKS_LIKE_SQL_RE.match(raw):
            sql = _clean_sql(raw)
    if not sql:
        msg = "LLM не смогла составить SQL по этой фразе."
        if notes:
            msg += f"\nПричина: {notes[:300]}"
        log.info("LLM-генерация SQL: пустой ответ (%s)", notes[:120])
        return {"ok": False, "msg": msg}
    log.info("LLM-генерация SQL: %s", " ".join(sql.split())[:160])
    return {"ok": True, "sql": sql, "notes": notes}


def _clean_sql(sql: str) -> str:
    """Очистка ответа модели: без markdown/пояснений, один оператор."""
    sql = (sql or "").strip()
    sql = re.sub(r"```(?:sql)?|```", "", sql).strip()
    sql = re.sub(r"^(?:SQL|sql)\s*[:\-]\s*", "", sql).strip()
    sql = sql.rstrip(";").strip()
    if not sql or len(sql) > _SQL_MAX:
        return ""
    if ";" in sql:
        # второй оператор или мусор — не выполняем
        return ""
    return sql
