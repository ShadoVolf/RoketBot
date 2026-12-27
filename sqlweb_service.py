"""Сервис режима «SQL-сервер» в чате: права, сессии, форматирование.

Обязанности:
  * вход в режим по паролю — ТОЛЬКО роль «Администратор»
    (auth_service.authenticate_admin; без БД — SQLWEB_ADMIN_PASSWORD из .env),
    ограничение неудачных попыток входа (не более 5 в минуту на логин);
  * сессии чата: user_id -> {username, role, expires} с TTL SQLWEB_SESSION_HOURS;
  * один общий клиент Sql-web-client (sqlweb_client.get_client, ленивый);
  * выбор подключения: номер из «sql подключения» (кэш в сессии), либо
    SQLWEB_DEFAULT_CONNECTION_ID, либо единственное подключение;
  * форматирование ответов для чата (моноширинные таблицы, обрезка ячеек);
  * маскирование пароля в командах «sql вход …» — для логов и телеметрии.

Все операции возвращают {'ok': bool, 'msg': str} и при необходимости
дополнительные ключи ('confirm' — нужен диалог подтверждения, 'file' —
путь файла для отправки в чат). Пароли и токены никогда не попадают
в сообщения, логи и телеметрию.
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
import time
from typing import Any, Optional

import sqlweb_client
from sqlweb_client import SqlWebClient, SqlWebError
import pdf_render
import sqlweb_llm
import sqlweb_scenarios
import sqlweb_charts
import sqlweb_stats
from chat_parser import mask_password  # noqa: F401 — реэкспорт для тестов
from config import SETTINGS

log = logging.getLogger(__name__)

# не более стольких неудачных входов в минуту на один логин
_LOGIN_MAX_PER_MINUTE = 5
# максимальная ширина таблицы в чате (символы, моноширинный блок)
_CHAT_TABLE_WIDTH = 190
_WRITE_SQL_RE = re.compile(
    r"\b(insert|update|delete|drop|truncate|alter|create|replace|merge|"
    r"grant|revoke)\b", re.I)


class NotAuthorized(Exception):
    """Пользователь не вошёл в режим SQL (просто проверка, без текста)."""


# =============================================================== маскирование
# mask_password импортируется из chat_parser (единственный источник грамматики
# команд) — см. реэкспорт выше.


# ================================================================== сессии
_sessions: dict[int, dict] = {}
_failed_logins: dict[str, list[float]] = {}


def _session_ttl() -> float:
    try:
        hours = float(SETTINGS.sqlweb_session_hours or 4)
    except ValueError:
        hours = 4.0
    return max(0.5, hours) * 3600.0


def _prune_sessions() -> None:
    now = time.time()
    for uid, sess in list(_sessions.items()):
        if sess["expires"] < now:
            _sessions.pop(uid, None)


def session_info(user_id: Optional[int]) -> Optional[dict]:
    """Живая сессия режима SQL или None (сессия истекла)."""
    if not user_id:
        return None
    _prune_sessions()
    sess = _sessions.get(user_id)
    if sess is None:
        return None
    if sess["expires"] < time.time():
        _sessions.pop(user_id, None)
        return None
    return sess


def _touch_session(user_id: int) -> None:
    sess = _sessions.get(user_id)
    if sess:
        sess["expires"] = time.time() + _session_ttl()


def _login_throttled(login: str) -> bool:
    """Не более _LOGIN_MAX_PER_MINUTE неудачных входов в минуту на логин."""
    now = time.time()
    recent = [t for t in _failed_logins.get(login, []) if now - t < 60.0]
    _failed_logins[login] = recent
    return len(recent) >= _LOGIN_MAX_PER_MINUTE


def _register_failed_login(login: str) -> None:
    _failed_logins.setdefault(login, []).append(time.time())


def mode_enabled() -> bool:
    """Режим сконфигурирован (SQLWEB_ENABLED и SQLWEB_BASE_URL заданы)."""
    return bool(SETTINGS.sqlweb_enabled and SETTINGS.sqlweb_base_url)


# ================================================================= клиент
_client: Optional[SqlWebClient] = None
# кэш ответа GET /api/queries/limits (default_limit/max_rows/...) —
# обновляется не чаще раза в 5 минут, при ошибке сервера — пустой dict
_limits_cache: tuple[float, dict] = (0.0, {})
_LIMITS_TTL_SEC = 300.0


def client() -> SqlWebClient:
    """Общий клиент Sql-web-client (ленивый, с авто-refresh токенов)."""
    global _client
    if _client is None:
        _client = sqlweb_client.get_client()
    return _client


def drop_client() -> None:
    """Сбросить клиент (после изменения настроек .env в веб-консоли)."""
    global _client
    _client = None


def server_limits() -> dict:
    """Лимиты SQL-режима сервера (GET /api/queries/limits) с кэшем.

    Согласованность: сервер ОТКЛОНЯЕТ limit вне 1..max_rows (HTTP 400,
    max_rows_exceeded), поэтому максимум берётся именно из его ответа.
    """
    global _limits_cache
    ts, cached = _limits_cache
    if cached and time.time() - ts < _LIMITS_TTL_SEC:
        return cached
    try:
        limits = client().query_limits() or {}
    except SqlWebError:
        limits = {}
    if limits:
        _limits_cache = (time.time(), limits)
    return limits


def _server_max_rows() -> int:
    """Максимум строк SELECT на сервере (0 — неизвестен, лимит не передаём)."""
    try:
        return int(server_limits().get("max_rows") or 0)
    except (TypeError, ValueError):
        return 0


def reset_limits_cache() -> None:
    """Сбросить кэш лимитов (после смены настроек/сервера в веб-консоли)."""
    global _limits_cache
    _limits_cache = (0.0, {})


# ========================================================= вход/выход режима
def op_login(user_id: int, rc_username: str, login: str, password: str) -> dict:
    """Вход в режим: пароль и роль «Администратор» (см. authenticate_admin)."""
    if not mode_enabled():
        return {"ok": False, "msg": _config_hint()}
    login = (login or "").strip()
    if not login or not password:
        return {"ok": False, "msg": "Укажите логин и пароль: "
                 "`sql вход <логин> <пароль>`"}
    if _login_throttled(login):
        log.warning("SQL-режим: слишком много попыток входа (%s)", login)
        return {"ok": False, "msg": "Слишком много неудачных попыток входа — "
                "подождите минуту."}
    import auth_service
    res = auth_service.authenticate_admin(login, password)
    if not res.get("ok"):
        _register_failed_login(login)
        log.info("SQL-режим: отказ входа для %s (запрос от @%s)",
                 login, rc_username)
        return {"ok": False, "msg": res.get("error") or "Вход не прошёл"}
    _sessions[user_id] = {
        "username": res["username"],
        "role": res.get("role") or "Администратор",
        "mode": res.get("mode") or "db",
        "expires": time.time() + _session_ttl(),
        "conn_cache": [],          # последний список подключений (номера)
        "conn_id": None,           # выбранное подключение
        "rows_ctx": None,          # контекст постраничного просмотра
    }
    log.info("SQL-режим: вход %s (роль %s, режим %s) — пользователь @%s",
             res["username"], res.get("role"), res.get("mode"), rc_username)
    ttl_h = SETTINGS.sqlweb_session_hours
    return {"ok": True, "msg": f"Режим SQL открыт ({res.get('role')}). "
            f"Сессия: {ttl_h:g} ч. Сервер: `sql сервер`, подключения: "
            "`sql подключения`, справка: `sql help`."}


def op_logout(user_id: int) -> dict:
    """Выход из режима (сессия забывается)."""
    if session_info(user_id) is None:
        return {"ok": True, "msg": "Сессия SQL не была открыта."}
    _sessions.pop(user_id, None)
    return {"ok": True, "msg": "Режим SQL закрыт."}


def op_whoami(user_id: int) -> dict:
    sess = session_info(user_id)
    if sess is None:
        return {"ok": True, "msg": "Режим SQL закрыт. Вход: "
                "`sql вход <логин> <пароль>` (только роль «Администратор»)."}
    left_h = max(0.0, (sess["expires"] - time.time()) / 3600.0)
    return {"ok": True, "msg": f"Режим SQL: {sess['username']} "
            f"(роль: {sess['role']}, сессия ещё {left_h:.1f} ч)."}


def require_session(user_id: Optional[int]) -> dict:
    """Сессия или NotAuthorized (обработчик отвечает подсказкой о входе)."""
    sess = session_info(user_id)
    if sess is None:
        raise NotAuthorized()
    return sess


def _config_hint() -> str:
    return ("Режим SQL не настроен. Задайте в .env:\n"
            "`SQLWEB_BASE_URL` — адрес сервера Sql-web-client,\n"
            "`SQLWEB_LOGIN` / `SQLWEB_PASSWORD` — сервисная учётка,\n"
            "и перезапустите бота.")


# ======================================================= подключение по номеру
def _refresh_conn_cache(sess: dict) -> list[dict]:
    conns = client().connections()
    sess["conn_cache"] = conns
    return conns


def resolve_connection(sess: dict, num: Optional[int]) -> tuple[dict, str]:
    """Подключение для команды: (connection, '') либо ({}, текст-подсказка).

    Приоритет: явный номер из «sql подключения» -> выбранное ранее ->
    SQLWEB_DEFAULT_CONNECTION_ID -> единственное подключение.
    """
    cache = sess.get("conn_cache") or []
    if not cache:
        try:
            cache = _refresh_conn_cache(sess)
        except SqlWebError as e:
            return {}, f"[ERR] {e}"
    if not cache:
        return {}, "[ERR] В Sql-web-client нет ни одного подключения. " \
                   "Создайте его в веб-интерфейсе сервера."
    if num is not None:
        if 1 <= num <= len(cache):
            conn = cache[num - 1]
            sess["conn_id"] = conn.get("id")
            return conn, ""
        return {}, (f"Укажите номер 1-{len(cache)} из списка `sql подключения` "
                    f"(задано: {num}).")
    if sess.get("conn_id"):
        for conn in cache:
            if conn.get("id") == sess["conn_id"]:
                return conn, ""
    default_id = SETTINGS.sqlweb_default_connection or 0
    if default_id:
        for conn in cache:
            if conn.get("id") == default_id:
                sess["conn_id"] = conn.get("id")
                return conn, ""
    if len(cache) == 1:
        sess["conn_id"] = cache[0].get("id")
        return cache[0], ""
    return {}, ("Подключений несколько — укажите номер команды, например "
                f"`sql таблицы 1`, или задайте SQLWEB_DEFAULT_CONNECTION_ID.\n"
                + format_connections(cache))


# ============================================================ форматирование
def _cell(value: Any, width: int) -> str:
    """Значение ячейки для таблицы чата: строка заданной ширины."""
    if value is None:
        s = "NULL"
    elif isinstance(value, bool):
        s = "true" if value else "false"
    elif isinstance(value, float):
        s = f"{value:g}"
    else:
        s = str(value)
    s = s.replace("`", "'").replace("\r", " ").replace("\n", " ")
    if len(s) > width:
        s = s[: max(1, width - 1)] + "…"
    return s


def _columnize(headers: list[str], rows: list[list[str]],
               cell_limit: int) -> list[str]:
    """Моноширинная таблица: ширина колонки = max(заголовок, данные)."""
    widths = []
    for i, h in enumerate(headers):
        w = len(h)
        for r in rows:
            if i < len(r):
                w = max(w, len(r[i]))
        widths.append(min(w, cell_limit))
    def _fmt(r: list[str]) -> str:
        cells = [_cell(c, widths[i]).ljust(widths[i]) for i, c in enumerate(r)]
        return " | ".join(cells)
    sep = "-+-".join("-" * w for w in widths)
    out = [_fmt(headers), sep]
    out.extend(_fmt(r) for r in rows)
    return out


def _table_block(headers: list[str], rows: list[list[str]],
                 cell_limit: int, max_cols: int = 10) -> str:
    shown = headers[:max_cols]
    body = [r[:max_cols] for r in rows]
    lines = _columnize(shown, body, cell_limit)
    note = ""
    if len(headers) > max_cols:
        note = (f"\n(показаны первые {max_cols} из {len(headers)} колонок — "
                "остальное в `sql экспорт`)")
    return "```\n" + "\n".join(lines) + "\n```" + note


def format_connections(conns: list[dict]) -> str:
    """Нумерованный список подключений (номер используется в командах)."""
    rows = []
    for i, c in enumerate(conns, 1):
        st = (c.get("latest_status") or {})
        status = str(st.get("status") or "?")
        latency = st.get("latency_ms")
        st_txt = {"up": "доступно", "down": "недоступно"}.get(status, status)
        if status == "up" and latency is not None:
            st_txt += f" {int(latency)}мс"
        rows.append([
            str(i), str(c.get("name") or "?"), str(c.get("kind") or "?"),
            str(c.get("id") or "?"), st_txt,
            "только чтение" if c.get("read_only") else "чтение+запись",
        ])
    block = _table_block(["#", "подключение", "тип", "ID", "статус", "права"],
                         rows, 26)
    return f"Подключений: {len(conns)}\n{block}\n" \
           "Номер — первый аргумент команд (`sql таблицы 1`); " \
           "запомненное подключение действует до `sql выход`."


def format_databases(dbs: list[str], conn: dict) -> str:
    if not dbs:
        return f"Подключение «{conn.get('name')}»: список баз пуст."
    return (f"Подключение «{conn.get('name')}» — базы ({len(dbs)}):\n"
            + ", ".join(f"`{d}`" for d in dbs[:80])
            + ("\n…" if len(dbs) > 80 else ""))


def format_tables(tables: list[dict], conn: dict, database: str) -> str:
    """Компактный список таблиц (до 60, в 2 колонки)."""
    names = [str(t.get("name") or "?") for t in tables]
    total = len(names)
    if total > 60:
        names = names[:60]
    lines = []
    for i in range(0, len(names), 2):
        pair = names[i:i + 2]
        lines.append("  " + "  ".join(f"{n:<38}"[:38] for n in pair))
    head = f"Таблицы «{conn.get('name')}»"
    if database:
        head += f", база {database}"
    out = f"{head}: {total}\n```\n" + "\n".join(lines) + "\n```"
    if total > 60:
        out += (f"\n(показаны первые 60 из {total} — уточните: "
                "`sql таблицы поиск <текст>`)")
    return out


def format_structure(info: dict) -> str:
    """Структура таблицы: колонки, ключи, индексы + DDL."""
    pk = set(info.get("primary_key") or [])
    rows = []
    for c in info.get("columns") or []:
        name = str(c.get("name") or "?")
        rows.append([
            name + (" *" if name in pk else ""),
            str(c.get("data_type") or "?"),
            "да" if c.get("nullable") else "нет",
            str(c.get("default") or "") if c.get("default") is not None else "",
        ])
    head = (f"Структура `{info.get('table')}`"
            + (f" (база {info.get('database')})" if info.get("database") else "")
            + f" — колонок {len(rows)}; * = первичный ключ")
    out = head + "\n" + _table_block(["колонка", "тип", "NULL", "по умолчанию"],
                                     rows, 30)
    indexes = info.get("indexes") or []
    if indexes:
        idx_lines = [
            f"  {i.get('name')}: {', '.join(i.get('columns') or [])}"
            + (" (уникальный)" if i.get("unique") else "")
            + (" [PK]" if i.get("primary") else "")
            for i in indexes[:10]]
        out += "\nИндексы:\n" + "\n".join(idx_lines)
    ddl = str(info.get("ddl") or "").strip()
    if ddl:
        if len(ddl) > 1200:
            ddl = ddl[:1200] + "\n…"
        out += "\nDDL:\n```\n" + ddl + "\n```"
    return out


def format_rows_page(res: dict, ctx: dict) -> str:
    """Страница данных таблицы + подсказка листания («далее»/«назад»)."""
    cols = [str(c.get("name")) for c in (res.get("columns") or [])]
    pk = [str(x) for x in (res.get("primary_key") or [])]
    table_rows = []
    for n, row in enumerate(res.get("rows") or [], 1):
        if pk and all(k in row for k in pk):
            key = "/".join(_cell(row.get(k), 18) for k in pk)
        else:
            key = str(n)
        table_rows.append([key] + [_cell(row.get(c), 999) for c in cols])
    headers = ([("ключ" if pk else "#")] + cols) if table_rows else cols
    total = int(res.get("total") or 0)
    page = int(res.get("page") or ctx.get("page") or 1)
    page_size = int(res.get("page_size") or ctx.get("page_size") or 1)
    pages = max(1, -(-total // page_size)) if page_size else 1
    head = (f"`{res.get('table')}`"
            + (f" (база {res.get('database')})" if res.get("database") else "")
            + f": строк {total}"
            + (f", показаны {len(table_rows)}" if total else "")
            + f" | страница {page} из {pages}"
            + (f", {int(res.get('duration_ms') or 0)} мс" if res.get("duration_ms") else ""))
    body = _table_block(headers, table_rows, SETTINGS.sqlweb_cell_limit or 24)
    out = head + "\n" + body
    nav = []
    if page > 1:
        nav.append("`sql назад`")
    if page < pages:
        nav.append("`sql далее`")
    if pk:
        out += (f"\nКлюч строки — первый столбец"
                f" ({', '.join(pk)}): `sql изменить {res.get('table')} <ключ> "
                f"колонка=значение`, `sql удалить {res.get('table')} <ключ>`.")
    if nav:
        out += "\nЛистать: " + " / ".join(nav) + "."
    return out


def format_query_result(res: dict, sql: str) -> str:
    """Результат `sql запрос`: таблица SELECT или счётчики execute."""
    head = f"SQL ({int(res.get('duration_ms') or 0)} мс): {sql.strip()[:120]}"
    if res.get("warning"):
        head += f"\nВнимание: {res['warning']}"
    if res.get("kind") == "select":
        cols = [str(c) for c in (res.get("columns") or [])]
        table_rows = [[_cell(v, 999) for v in row]
                      for row in (res.get("rows") or [])]
        out = head + "\n" + _table_block(cols, table_rows,
                                         SETTINGS.sqlweb_cell_limit or 24)
        note = f"\nСтрок: {res.get('row_count')}"
        if res.get("truncated"):
            note += " (результат обрезан лимитом сервера — уточните LIMIT)"
        return out + note
    msg = str(res.get("message") or "").strip()
    out = head + (f"\n{msg}" if msg else "")
    out += f"\nЗатронуто строк: {res.get('row_count')}"
    return out


def format_script_result(res: dict) -> str:
    """Результат `sql скрипт`: построчно по операторам."""
    lines = [f"Скрипт: выполнено {res.get('executed_statements')} из "
             f"{res.get('total_statements')} операторов "
             f"({int(res.get('duration_ms') or 0)} мс)"]
    for item in (res.get("results") or [])[:15]:
        st = "ok" if item.get("status") == "ok" else "ОШИБКА"
        preview = " ".join(str(item.get("sql") or "").split())[:80]
        line = f"  {item.get('statement_index')}. [{st}] {preview}"
        if item.get("status") == "ok":
            if item.get("kind") == "select":
                line += f" — строк {item.get('row_count')}"
            else:
                line += f" — затронуто {item.get('row_count')}"
        else:
            line += f" — {item.get('error')}"
        lines.append(line)
    if len(res.get("results") or []) > 15:
        lines.append(f"  … ещё {len(res['results']) - 15} операторов")
    if res.get("warning"):
        lines.append(f"Внимание: {res['warning']}")
    return "\n".join(lines)


def format_change_result(res: dict, table: str) -> str:
    parts = []
    if res.get("updated"):
        parts.append(f"обновлено {res['updated']}")
    if res.get("inserted"):
        parts.append(f"добавлено {res['inserted']}")
    if res.get("deleted"):
        parts.append(f"удалено {res['deleted']}")
    summary = ", ".join(parts) if parts else "изменений нет"
    return f"`{table}`: {summary} ({int(res.get('duration_ms') or 0)} мс)."


def format_server_status(health: dict, me: dict) -> str:
    """Статус сервера Sql-web-client + кто мы у него."""
    lines = [
        "Сервер SQL (Sql-web-client): доступен",
        f"  версия: {health.get('version') or '?'}"
        f" (env: {health.get('app_env') or '?'})",
        f"  время работы: {health.get('uptime_seconds') or 0} с",
    ]
    if me:
        lines.append(f"  бот как пользователь: {me.get('login')} "
                     f"(роль {me.get('role')})")
    limits = server_limits()
    if limits:
        lines.append(f"  лимиты SQL: строк до {limits.get('max_rows')}, "
                     f"таймаут до {limits.get('max_timeout_ms')} мс")
    return "\n".join(lines)


# ============================================================ пары «col=знач»
def parse_pairs(body: str) -> dict[str, Any]:
    """`колонка=значение; колонка2=значение` -> dict (для insert/update).

    Разделитель — «;» или «,» перед следующим «имя=». Значение в кавычках
    очищается от них; NULL/true/false/числа конвертируются в типы JSON.
    """
    out: dict[str, Any] = {}
    for chunk in re.split(r"[;,]\s*(?=[\w\u0430-\u044f\u0401\u0451]+\s*=)",
                          body or "", flags=re.I):
        chunk = chunk.strip()
        if not chunk:
            continue
        name, sep, val = chunk.partition("=")
        if not sep:
            continue
        key = name.strip().strip("`\"' ")
        if not key:
            continue
        v = val.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        else:
            low = v.lower()
            if low in ("null", "none", "пусто"):
                out[key] = None
                continue
            if low in ("true", "истина", "да"):
                out[key] = True
                continue
            if low in ("false", "ложь", "нет"):
                out[key] = False
                continue
            num = v.replace(",", ".")
            try:
                out[key] = int(num)
                continue
            except ValueError:
                pass
            try:
                out[key] = float(num)
                continue
            except ValueError:
                pass
        out[key] = v
    return out


def _write_sql(sql: str) -> bool:
    return bool(_WRITE_SQL_RE.search(sql or ""))


# ============================================================== операции
def _conn_label(conn: dict) -> str:
    return f"«{conn.get('name')}» (ID {conn.get('id')}, {conn.get('kind')})"


def op_server(user_id: int) -> dict:
    require_session(user_id)
    try:
        health = client().health()
        me = {}
        try:
            me = client().me()
        except SqlWebError:
            pass
        return {"ok": True, "msg": format_server_status(health, me)}
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}


def op_connections(user_id: int) -> dict:
    sess = require_session(user_id)
    try:
        conns = _refresh_conn_cache(sess)
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    if not conns:
        return {"ok": False, "msg": "В Sql-web-client нет ни одного подключения."}
    return {"ok": True, "msg": format_connections(conns)}


def op_databases(user_id: int, num: Optional[int]) -> dict:
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    try:
        dbs = client().databases(int(conn["id"]))
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    sess["conn_id"] = conn.get("id")
    return {"ok": True, "msg": format_databases(dbs, conn)}


def op_tables(user_id: int, num: Optional[int], database: str = "",
              search: str = "") -> dict:
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    try:
        tables = client().tables(int(conn["id"]), database=database)
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    sess["conn_id"] = conn.get("id")
    if search:
        low = search.lower()
        tables = [t for t in tables if low in str(t.get("name") or "").lower()]
        if not tables:
            return {"ok": False, "msg": f"Таблиц с «{search}» не найдено."}
    return {"ok": True, "msg": format_tables(tables, conn, database)}


def op_structure(user_id: int, num: Optional[int], table: str,
                 database: str = "") -> dict:
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    try:
        info = client().structure(int(conn["id"]), table, database=database)
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    sess["conn_id"] = conn.get("id")
    return {"ok": True, "msg": format_structure(info)}


def op_rows(user_id: int, num: Optional[int], table: str, page: int = 1,
            search: str = "", sort: Optional[list[dict]] = None,
            database: str = "", page_size: Optional[int] = None) -> dict:
    """Страница данных + запоминание контекста для «далее»/«назад»."""
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    ctx = {
        "connection_id": int(conn["id"]),
        "table": table,
        "database": database,
        "page": max(1, page or 1),
        "page_size": int(page_size or SETTINGS.sqlweb_page_size or 10),
        "search": search or "",
        "sort": sort or [],
    }
    try:
        res = client().rows(ctx["connection_id"], table,
                            database=ctx["database"], page=ctx["page"],
                            page_size=ctx["page_size"], search=ctx["search"],
                            sort=ctx["sort"])
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    sess["conn_id"] = conn.get("id")
    sess["rows_ctx"] = ctx
    return {"ok": True, "msg": format_rows_page(res, ctx)}


def op_rows_nav(user_id: int, delta: int) -> dict:
    """«далее» / «назад» по последнему просмотру строк."""
    sess = require_session(user_id)
    ctx = sess.get("rows_ctx")
    if not ctx:
        return {"ok": False, "msg": "Нет активного просмотра. Начните: "
                "`sql строки <таблица>`."}
    ctx["page"] = max(1, int(ctx.get("page") or 1) + delta)
    try:
        res = client().rows(ctx["connection_id"], ctx["table"],
                            database=ctx.get("database") or "",
                            page=ctx["page"], page_size=ctx.get("page_size"),
                            search=ctx.get("search") or "",
                            sort=ctx.get("sort") or [])
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    sess["rows_ctx"] = ctx
    return {"ok": True, "msg": format_rows_page(res, ctx)}


# ------------------------------------------------------------- SQL и правки
def op_query(user_id: int, num: Optional[int], sql: str, database: str = "",
             confirmed: bool = False) -> dict:
    """`sql запрос`: SELECT — сразу, изменяющие операторы — с подтверждением."""
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    if _write_sql(sql) and not confirmed:
        return {"ok": False, "confirm": {
            "kind": "query",
            "connection_id": int(conn["id"]),
            "database": database,
            "sql": sql,
            "preview": (f"SQL изменяет данные:\n```\n{sql.strip()[:800]}"
                        f"\n```\nПодключение {_conn_label(conn)}.")}
    }
    # Согласованность лимитов: без limit сервер вернёт лишь default_limit
    # (обычно 500 строк), и полный результат в PDF не попадёт. Для читающих
    # SELECT при включённом PDF запрашиваем максимум сервера (max_rows из
    # /api/queries/limits); limit вне 1..max_rows сервер отклонил бы (HTTP 400).
    query_kwargs: dict[str, Any] = {
        "database": database,
        "confirm_no_where": bool(confirmed),
    }
    if not _write_sql(sql) and _pdf_enabled():
        max_rows = _server_max_rows()
        if max_rows:
            query_kwargs["limit"] = max_rows
    try:
        res = client().query(int(conn["id"]), sql, **query_kwargs)
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    sess["conn_id"] = conn.get("id")
    out = {"ok": True, "msg": format_query_result(res, sql)}
    out.update(_maybe_query_pdf(res, sql, conn))
    return out


# ------------------------------------------------ большой SELECT -> PDF
def _pdf_enabled() -> bool:
    """PDF-выгрузка больших выборок включена (SQLWEB_QUERY_PDF)."""
    return bool(SETTINGS.sqlweb_query_pdf)


def _pdf_rows_min() -> int:
    """Порог строк результата, начиная с которого результат уходит в PDF."""
    return max(1, SETTINGS.sqlweb_pdf_rows_min or 50)


def _maybe_query_pdf(res: dict, sql: str, conn: dict) -> dict:
    """Большой SELECT -> полный результат PDF-файлом (превью — в чате).

    Возвращает {'file': путь, 'msg': текст} или {} — тогда в чат уходит
    обычное сообщение целиком.
    """
    if res.get("kind") != "select" or not _pdf_enabled():
        return {}
    rows = int(res.get("row_count") or len(res.get("rows") or []))
    if rows < _pdf_rows_min():
        return {}
    limit = max(1, SETTINGS.sqlweb_max_rows_in_chat or 25)
    path = pdf_render.make_filename(
        "sql_query", re.sub(r"\s+", "_", sql.strip())[:40])
    try:
        pdf_render.query_pdf(res, sql, _conn_label(conn), path)
    except Exception:                                 # noqa: BLE001
        log.exception("SQL-режим: PDF результата не собран")
        return {}
    preview = dict(res)
    if len(preview.get("rows") or []) > limit:
        preview["rows"] = preview["rows"][:limit]
    msg = format_query_result(preview, sql)
    msg += (f"\nПолный результат ({rows} строк) отправлен PDF-файлом "
            f"(в чате — первые {min(limit, rows)}).")
    return {"file": path, "msg": msg}


# ------------------------------------------------------- LLM пишет SQL
def _llm_gen_enabled() -> bool:
    """LLM-генерация SQL включена (LLM_ENABLED и SQLWEB_LLM_SQL)."""
    return bool(SETTINGS.llm_enabled and SETTINGS.sqlweb_llm_sql)


def _schema_context(conn_id: int, tables: list[dict], phrase: str,
                    database: str) -> str:
    """Схема для LLM: имена таблиц + колонки упомянутых во фразе.

    Данные в запрос к LLM не уходят — только имена таблиц, колонки и ключи.
    Число таблиц ограничено SQLWEB_LLM_MAX_TABLES, число структур —
    SQLWEB_LLM_SCHEMA_LIMIT (каждая структура — отдельный запрос к серверу).
    """
    names = [str(t.get("name") or "") for t in tables]
    names = [n for n in names if n]
    shown = names[:max(1, SETTINGS.sqlweb_llm_max_tables or 40)]
    low = phrase.lower()
    mentioned = [n for n in names if n.lower() in low]
    limit = max(1, SETTINGS.sqlweb_llm_schema_limit or 3)
    struct_names = mentioned[:limit]
    # во фразе нет точного имени таблицы («покажи пользователей») — отдаём
    # структуру первых таблиц, чтобы LLM видел колонки
    if len(struct_names) < limit:
        for n in names:
            if len(struct_names) >= limit:
                break
            if n not in struct_names:
                struct_names.append(n)
    lines = []
    for n in shown:
        line = f"- {n}"
        if n in struct_names:
            try:
                info = client().structure(conn_id, n, database=database)
            except SqlWebError:
                info = {}
            cols = ", ".join(
                " ".join(str(x) for x in (c.get("name"),
                                           c.get("data_type") or "")).strip()
                for c in (info.get("columns") or [])[:40])
            if cols:
                line += f" (колонки: {cols})"
            pk = [str(x) for x in (info.get("primary_key") or [])]
            if pk:
                line += f" [PK: {', '.join(pk)}]"
        lines.append(line)
    if len(names) > len(shown):
        lines.append(f"- … всего таблиц {len(names)}, показаны первые "
                     f"{len(shown)}")
    return "\n".join(lines) if lines else "(таблиц не найдено)"


def op_ai_sql(user_id: int, num: Optional[int], phrase: str,
              database: str = "") -> dict:
    """`sql ai <фраза>`: LLM пишет SQL по описанию, бот выполняет его.

    SELECT выполняется сразу (большие выборки — с PDF, как у `sql запрос`),
    изменяющие операторы — через обычный диалог подтверждения «да»/«отмена».
    Сгенерированный SQL всегда показывается в чате.
    """
    sess = require_session(user_id)
    if not _llm_gen_enabled():
        return {"ok": False, "msg": "Генерация SQL через LLM выключена "
                "(SQLWEB_LLM_SQL=false)."}
    phrase = (phrase or "").strip()
    if not phrase:
        return {"ok": False, "msg": "Опишите запрос: `sql ai <что выбрать>` — "
                "например `sql ai 10 последних строк psidata по id`."}
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    conn_id = int(conn["id"])
    try:
        tables = client().tables(conn_id, database=database)
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    sess["conn_id"] = conn_id
    schema = _schema_context(conn_id, tables, phrase, database)
    gen = sqlweb_llm.generate_sql(phrase, conn, schema)
    if not gen.get("ok"):
        return {"ok": False, "msg": gen.get("msg")
                or "LLM не смогла составить SQL."}
    sql = str(gen["sql"])
    notes = str(gen.get("notes") or "").strip()
    head = (f"SQL по фразе «{phrase[:200]}»:\n```sql\n{sql}\n```"
            + (f"\nЗаметка: {notes}" if notes else ""))
    # выполнение через обычный конвейер: SELECT сразу, изменения — confirm
    res = op_query(user_id, num, sql, database=database)
    if res.get("confirm"):
        res["confirm"]["preview"] = (
            f"SQL сгенерирован LLM по фразе «{phrase[:200]}»."
            + (f"\nЗаметка: {notes}" if notes else "")
            + "\n\n" + str(res["confirm"].get("preview") or ""))
        return res
    res["msg"] = head + "\n\n" + str(res.get("msg") or "")
    res["ai_sql"] = sql
    # предложение сохранить SQL как сценарий (успешный SELECT при
    # включённых сценариях) — handlers покажет диалог сохранения
    if res.get("ok") and _scenarios_enabled() and not _write_sql(sql):
        res["save_scenario"] = {
            "sql": sql, "phrase": phrase[:200],
            "params": sqlweb_scenarios.extract_params(sql)}
    return res


def op_script(user_id: int, num: Optional[int], sql: str, database: str = "",
              confirmed: bool = False) -> dict:
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    if _write_sql(sql) and not confirmed:
        return {"ok": False, "confirm": {
            "kind": "script",
            "connection_id": int(conn["id"]),
            "database": database,
            "sql": sql,
            "preview": (f"Скрипт изменяет данные:\n```\n{sql.strip()[:800]}"
                        f"\n```\nПодключение {_conn_label(conn)}.")}
    }
    try:
        res = client().script(int(conn["id"]), sql, database=database,
                              confirm_no_where=bool(confirmed))
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    sess["conn_id"] = conn.get("id")
    return {"ok": True, "msg": format_script_result(res)}


def op_insert(user_id: int, num: Optional[int], table: str,
              pairs_body: str, database: str = "") -> dict:
    """`sql добавить <таблица> колонка=знач; ...` — вставка строки."""
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    values = parse_pairs(pairs_body)
    if not values:
        return {"ok": False, "msg": "Не разобраны пары `колонка=значение`. "
                "Пример: `sql добавить users name=Иван, age=30`."}
    preview = "\n".join(f"  {k} = {v}" for k, v in values.items())
    return {"ok": False, "confirm": {
        "kind": "changes",
        "connection_id": int(conn["id"]),
        "database": database,
        "table": table,
        "inserts": [{"values": values}],
        "preview": (f"Добавить строку в `{table}` "
                    f"({_conn_label(conn)}):\n{preview}")}}


def _pk_row_lookup(conn_id: int, table: str, key: str,
                   database: str = "") -> dict:
    """Строка по значению первичного ключа (для показа перед изменением)."""
    struct = client().structure(conn_id, table, database=database)
    pk = [str(x) for x in (struct.get("primary_key") or [])]
    if not pk:
        return {"pk": [], "row": None, "columns": []}
    filters = [{"column": pk[0], "op": "eq", "value": _coerce_like(key)}]
    res = client().rows(conn_id, table, database=database, page=1,
                        page_size=1, filters=filters)
    rows = res.get("rows") or []
    return {"pk": pk, "row": (rows[0] if rows else None),
            "columns": [c.get("name") for c in (res.get("columns") or [])]}


def _coerce_like(key: str) -> Any:
    """Значение ключа: число, если похоже на число, иначе строка."""
    s = (key or "").strip()
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return s


def op_update(user_id: int, num: Optional[int], table: str, key: str,
              pairs_body: str, database: str = "") -> dict:
    """`sql изменить <таблица> <ключ> колонка=знач; ...` — правка строки по PK."""
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    values = parse_pairs(pairs_body)
    if not values:
        return {"ok": False, "msg": "Не разобраны пары `колонка=значение`. "
                "Пример: `sql изменить users 5 age=31`."}
    conn_id = int(conn["id"])
    try:
        info = _pk_row_lookup(conn_id, table, key, database)
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    if not info["pk"]:
        return {"ok": False, "msg": f"У таблицы `{table}` нет первичного "
                "ключа — правка по ключу невозможна. Используйте "
                "`sql запрос UPDATE ...`."}
    if info["row"] is None:
        return {"ok": False, "msg": f"Строка с ключом {key} не найдена в "
                f"`{table}` ({_conn_label(conn)})."}
    pk = info["pk"]
    row = info["row"]
    diff = []
    for k, v in values.items():
        old = row.get(k, "?")
        diff.append(f"  {k}: {_cell(old, 40)} -> {_cell(v, 40)}")
    return {"ok": False, "confirm": {
        "kind": "changes",
        "connection_id": conn_id,
        "database": database,
        "table": table,
        "updates": [{"key": {k: row.get(k) for k in pk}, "values": values}],
        "preview": (f"Изменить строку `{table}` (ключ {key}, "
                    f"{_conn_label(conn)}):\n" + "\n".join(diff))}}


def op_delete(user_id: int, num: Optional[int], table: str, key: str,
              database: str = "") -> dict:
    """`sql удалить <таблица> <ключ>` — удалить строку по первичному ключу."""
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    conn_id = int(conn["id"])
    try:
        info = _pk_row_lookup(conn_id, table, key, database)
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    if not info["pk"]:
        return {"ok": False, "msg": f"У таблицы `{table}` нет первичного "
                "ключа — удаление по ключу невозможно. Используйте "
                "`sql запрос DELETE ... WHERE ...`."}
    if info["row"] is None:
        return {"ok": False, "msg": f"Строка с ключом {key} не найдена в "
                f"`{table}` ({_conn_label(conn)})."}
    pk = info["pk"]
    row = info["row"]
    cols = info["columns"] or list(row.keys())
    preview_rows = [[_cell(row.get(c), 999) for c in cols[:8]]]
    body = _table_block(cols[:8], preview_rows, SETTINGS.sqlweb_cell_limit or 24)
    return {"ok": False, "confirm": {
        "kind": "changes",
        "connection_id": conn_id,
        "database": database,
        "table": table,
        "deletes": [{"key": {k: row.get(k) for k in pk}}],
        "preview": (f"Удалить строку `{table}` (ключ {key}, "
                    f"{_conn_label(conn)}):\n{body}")}}


def op_truncate(user_id: int, num: Optional[int], table: str,
                database: str = "") -> dict:
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    return {"ok": False, "confirm": {
        "kind": "truncate",
        "connection_id": int(conn["id"]),
        "database": database,
        "table": table,
        "preview": (f"ОПУСТОШИТЬ `{table}` — удалить ВСЕ строки "
                    f"({_conn_label(conn)}). Структура сохранится.")}}


def op_drop_table(user_id: int, num: Optional[int], table: str,
                  database: str = "") -> dict:
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    return {"ok": False, "confirm": {
        "kind": "drop",
        "connection_id": int(conn["id"]),
        "database": database,
        "table": table,
        "preview": (f"УДАЛИТЬ ТАБЛИЦУ `{table}` ЦЕЛИКОМ — структура и данные "
                    f"будут потеряны безвозвратно ({_conn_label(conn)}).")}}


def op_apply_confirm(user_id: int, payload: dict) -> dict:
    """Выполнить подтверждённое действие (kind из op_* с confirm)."""
    sess = require_session(user_id)
    kind = payload.get("kind")
    conn_id = int(payload.get("connection_id") or 0)
    database = payload.get("database") or ""
    try:
        if kind == "query":
            res = client().query(conn_id, payload["sql"], database=database,
                                 confirm_no_where=True)
            return {"ok": True, "msg": format_query_result(res, payload["sql"])}
        if kind == "script":
            res = client().script(conn_id, payload["sql"], database=database,
                                  confirm_no_where=True)
            return {"ok": True, "msg": format_script_result(res)}
        if kind == "changes":
            res = client().changes(
                conn_id, payload["table"], database=database,
                updates=payload.get("updates"),
                inserts=payload.get("inserts"),
                deletes=payload.get("deletes"))
            return {"ok": True,
                    "msg": format_change_result(res, payload["table"])}
        if kind == "truncate":
            res = client().script(
                conn_id,
                f"TRUNCATE TABLE {payload['table']}", database=database)
            return {"ok": True, "msg": f"`{payload['table']}` опустошена "
                    f"({int(res.get('duration_ms') or 0)} мс)."}
        if kind == "drop":
            res = client().script(
                conn_id, f"DROP TABLE {payload['table']}", database=database)
            return {"ok": True, "msg": f"Таблица `{payload['table']}` удалена "
                    f"({int(res.get('duration_ms') or 0)} мс)."}
        return {"ok": False, "msg": "Неизвестная операция подтверждения."}
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}


def op_export(user_id: int, num: Optional[int], table: str, fmt: str = "xlsx",
              search: str = "", database: str = "") -> dict:
    """`sql экспорт xlsx|csv <таблица>` — файл в чат (путь + подпись)."""
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    conn_id = int(conn["id"])
    fmt = "csv" if fmt.lower() == "csv" else "xlsx"
    try:
        data = client().export(conn_id, table, fmt, database=database,
                               search=search)
        sess["conn_id"] = conn_id
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    os.makedirs(SETTINGS.reports_dir, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", table).strip("_") or "table"
    fd, path = tempfile.mkstemp(prefix=f"sql_{safe}_", suffix=f".{fmt}",
                                dir=str(SETTINGS.reports_dir))
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    caption = (f"Экспорт `{table}` из {conn.get('name')} "
               f"({len(data)} байт{' , поиск: ' + search if search else ''})")
    return {"ok": True, "file": path, "msg": caption}


# ================================================================ сценарии
def _scenarios_enabled() -> bool:
    """Сценарии/графики/статистика включены (SQLWEB_SCENARIOS_ENABLED)."""
    return bool(SETTINGS.sqlweb_scenarios_enabled)


def _scenario_run_sql(sc: dict, args: str) -> dict:
    """SQL сценария с подставленными значениями. {'sql'} или {'ok': False}."""
    values, errors = sqlweb_scenarios.parse_args(args or "",
                                                 sc.get("params") or [])
    if errors:
        return {"ok": False,
                "msg": "Значения параметров не приняты: "
                       + "; ".join(errors) + "."}
    sql, errors = sqlweb_scenarios.render_sql(sc.get("sql") or "", values)
    if errors:
        params = ", ".join(p["name"] for p in (sc.get("params") or []))
        return {"ok": False,
                "msg": ("Сценарию нужны значения параметров: " + params
                        + ". Передайте их после имени: "
                          "`sql сценарий <имя> <имя=значение …>` "
                          "или по порядку.")}
    return {"sql": sql}


def op_scenario_list(user_id: int) -> dict:
    """`sql сценарии` — список сохранённых сценариев."""
    require_session(user_id)
    if not _scenarios_enabled():
        return {"ok": False, "msg": _scenarios_disabled_msg()}
    items = sqlweb_scenarios.list_scenarios()
    if not items:
        return {"ok": True, "msg": (
            "Сценариев пока нет. Создайте:\n"
            "```\nsql сценарий создать <имя> <SQL с :параметрами>\n```\n"
            "Например: `sql сценарий создать psidata_msk SELECT "
            "Measure_ID, N, F, R, C0, C1, Fmax, Fmin FROM psidata "
            "WHERE msk = :msk LIMIT 200`")}
    lines = [f"Сценарии SQL-режима ({len(items)}):"]
    for s in items:
        params = ", ".join(p["name"] for p in (s.get("params") or []))
        head = " ".join(str(s.get("sql") or "").split())[:80]
        lines.append(f"  • `{s['name']}`"
                     + (f" ({params})" if params else "")
                     + f" — {head}")
        if s.get("description"):
            lines.append(f"      {str(s['description'])[:120]}")
    lines.append("")
    lines.append("Запуск: `sql сценарий <имя> [значения параметров]`.")
    return {"ok": True, "msg": "\n".join(lines)}


def _scenarios_disabled_msg() -> str:
    return ("Сценарии SQL-режима выключены (SQLWEB_SCENARIOS_ENABLED=false).")


def op_scenario_create(user_id: int, name: str, sql: str,
                       database: str = "") -> dict:
    """`sql сценарий создать <имя> <SQL>` — сохранить шаблон."""
    sess = require_session(user_id)
    if not _scenarios_enabled():
        return {"ok": False, "msg": _scenarios_disabled_msg()}
    res = sqlweb_scenarios.create(
        name, sql, database=database,
        created_by=str(sess.get("username") or ""))
    return res


def op_scenario_show(user_id: int, name: str) -> dict:
    """`sql сценарий показать <имя>` — SQL и параметры сценария."""
    require_session(user_id)
    if not _scenarios_enabled():
        return {"ok": False, "msg": _scenarios_disabled_msg()}
    sc, cands = sqlweb_scenarios.find(name)
    if sc is None:
        return {"ok": False,
                "msg": sqlweb_scenarios._not_found(name, cands)}
    params = ", ".join(p["name"] for p in (sc.get("params") or []))
    lines = [f"Сценарий `{sc['name']}`:"]
    if sc.get("description"):
        lines.append(f"  Описание: {sc['description']}")
    if params:
        lines.append(f"  Параметры: {params}")
    lines.append(f"  Запусков: {int(sc.get('uses') or 0)}; создал "
                 f"{sc.get('created_by') or '—'} "
                 f"{sc.get('created_at') or ''}")
    lines.append("```sql\n" + str(sc.get("sql") or "") + "\n```")
    lines.append("Запуск: `sql сценарий "
                 + str(sc["name"])
                 + (" <" + " ".join(p["name"] for p in sc["params"]) + ">"
                    if params else "") + "`")
    return {"ok": True, "msg": "\n".join(lines)}


def op_scenario_delete(user_id: int, name: str) -> dict:
    """`sql сценарий удалить <имя>` — убрать сценарий."""
    require_session(user_id)
    if not _scenarios_enabled():
        return {"ok": False, "msg": _scenarios_disabled_msg()}
    return sqlweb_scenarios.delete(name)


def op_scenario_run(user_id: int, name: str, args: str = "",
                    num: Optional[int] = None) -> dict:
    """`sql сценарий <имя> [значения…]` — выполнить сохранённый SQL.

    SELECT — сразу (большие выборки — PDF, как у `sql запрос`), изменяющие
    операторы — через подтверждение. Дополнительно возвращает 'scenario'
    для телеметрии и 'sql' для повторного запуска.
    """
    sess = require_session(user_id)
    if not _scenarios_enabled():
        return {"ok": False, "msg": _scenarios_disabled_msg()}
    sc, cands = sqlweb_scenarios.find(name)
    if sc is None:
        return {"ok": False,
                "msg": sqlweb_scenarios._not_found(name, cands)}
    prep = _scenario_run_sql(sc, args or "")
    if not prep.get("sql"):
        return {"ok": False, "msg": prep.get("msg") or ""}
    sql = prep["sql"]
    database = str(sc.get("database") or "")
    res = op_query(user_id, num, sql, database=database)
    if res.get("ok") and not res.get("confirm"):
        sqlweb_scenarios.mark_used(sc["name"])
        head = (f"Сценарий `{sc['name']}`:\n```sql\n{sql}\n```\n")
        res["msg"] = head + str(res.get("msg") or "")
    res["scenario"] = sc["name"]
    res["sql"] = sql
    return res


# ==================================================== графики и статистика
def _select_res(user_id: int, num: Optional[int], sql: str,
                database: str, params: dict) -> dict:
    """Выполнить SELECT для графика/статистики: {'res', 'sql'} или отказ.

    SELECT с параметрами сценария :name/? подставляет значения; PDF и
    подтверждения не нужны — для построения картинки достаточно строк.
    """
    sess = require_session(user_id)
    conn, err = resolve_connection(sess, num)
    if err:
        return {"ok": False, "msg": err}
    conn_id = int(conn["id"])
    sql_params = sqlweb_scenarios.extract_params(sql)
    if sql_params:
        values, errors = sqlweb_scenarios.parse_args(
            str(params.get("args") or ""), sql_params)
        if errors:
            return {"ok": False, "msg": "Параметры запроса: "
                    + "; ".join(errors)}
        sql, errors = sqlweb_scenarios.render_sql(sql, values)
        if errors:
            return {"ok": False, "msg": "; ".join(errors)}
    if not re.match(r"^\s*(select|with)\b", sql or "", re.I):
        return {"ok": False, "msg": "Для графика/статистики нужен SELECT "
                "(или WITH … SELECT) — изменяющие операторы не выполняются."}
    limit = _server_max_rows() or 5000
    try:
        res = client().query(conn_id, sql, database=database,
                             limit=limit)
    except SqlWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    sess["conn_id"] = conn_id
    if res.get("kind") != "select":
        return {"ok": False, "msg": "Запрос не вернул выборку данных."}
    if not (res.get("rows") or []):
        return {"ok": False, "msg": "Запрос вернул 0 строк — строить нечего."}
    return {"ok": True, "res": res, "sql": sql, "conn": conn}


def _chart_source(user_id: int, num: Optional[int], params: dict
                  ) -> dict:
    """Данные для графика/статистики: SQL из команды или сценарий."""
    scen_name = str(params.get("scenario") or "").strip()
    database = str(params.get("database") or "")
    if scen_name:
        sc, cands = sqlweb_scenarios.find(scen_name)
        if sc is None:
            return {"ok": False, "msg": sqlweb_scenarios._not_found(scen_name,
                                                                   cands)}
        prep = _scenario_run_sql(sc, str(params.get("args") or ""))
        if not prep.get("sql"):
            return {"ok": False, "msg": prep.get("msg") or ""}
        out = _select_res(user_id, num, prep["sql"],
                          str(sc.get("database") or database), params)
        if out.get("ok"):
            out["scenario"] = sc["name"]
            sqlweb_scenarios.mark_used(sc["name"])
        return out
    sql = str(params.get("sql") or "").strip()
    if not sql:
        return {"ok": False, "msg": "Укажите SELECT или сценарий: "
                "`sql график SELECT …` / `sql график сценарий <имя> "
                "[значения]`."}
    return _select_res(user_id, num, sql, database, params)


def op_chart(user_id: int, num: Optional[int], kind: str,
             params: dict) -> dict:
    """`sql график|гистограмма|плотность …` — PNG в чат.

    kind: 'line' | 'hist' | 'density'. Возвращает {'file', 'msg'}.
    """
    require_session(user_id)
    if not _scenarios_enabled():
        return {"ok": False, "msg": _scenarios_disabled_msg()}
    if kind not in sqlweb_charts.KINDS:
        return {"ok": False, "msg": f"Неизвестный вид графика «{kind}»."}
    src = _chart_source(user_id, num, params)
    if not src.get("ok"):
        return {"ok": False, "msg": str(src.get("msg") or "")}
    res, sql = src["res"], src["sql"]
    kind_name = sqlweb_charts.KINDS[kind][0]
    scen_note = (f" (сценарий `{src['scenario']}`)"
                 if src.get("scenario") else "")
    title = f"{kind_name.capitalize()} по данным SQL{scen_note}"
    chart = sqlweb_charts.build(kind, res, title,
                                x=str(params.get("x") or ""),
                                y=str(params.get("y") or ""),
                                table="", bins=int(params.get("bins") or 0))
    if chart.get("error"):
        return {"ok": False, "msg": chart["error"]}
    head = (f"Источник{scen_note}: ```sql\n{sql.strip()[:400]}\n```"
            f"({int(res.get('row_count') or len(res.get('rows') or []))} "
            f"строк, {int(res.get('duration_ms') or 0)} мс)")
    return {"ok": True, "file": chart["png"],
            "msg": f"{chart['caption']}\n{head}"}


def op_stats(user_id: int, num: Optional[int], params: dict) -> dict:
    """`sql статистика …` — описательная статистика по данным SELECT."""
    require_session(user_id)
    if not _scenarios_enabled():
        return {"ok": False, "msg": _scenarios_disabled_msg()}
    src = _chart_source(user_id, num, params)
    if not src.get("ok"):
        return {"ok": False, "msg": str(src.get("msg") or "")}
    res, sql = src["res"], src["sql"]
    calc = sqlweb_stats.compute(res, column=str(params.get("column") or ""))
    if calc.get("error"):
        return {"ok": False, "msg": calc["error"]}
    title = ("Статистика по данным SQL"
             + (f" (сценарий `{src['scenario']}`)" if src.get("scenario")
                else ""))
    single = str(params.get("column") or "").strip()
    if single:
        low = {str(c).lower(): str(c) for c in (res.get("columns") or [])}
        real = low.get(single.lower(), single)
        st = (calc.get("columns") or {}).get(real)
        if st:
            msg = sqlweb_stats.format_column_detail(st, real, title)
        else:
            msg = sqlweb_stats.format_stats(calc, title, sql)
    else:
        msg = sqlweb_stats.format_stats(calc, title, sql)
    return {"ok": True, "msg": msg}


# ================================================================ справка
SQLWEB_HELP = """*Режим SQL-сервера* — управление Sql-web-client из чата.
Доступ: только роль «Администратор», вход `sql вход <логин> <пароль>`.
Если в логине есть пробелы, заключите его в кавычки:
`sql вход "Прокофьев Д.В." <пароль>`. Пароль может содержать пробелы.

*Сессия и обзор*
  • `sql сервер` — статус сервера Sql-web-client
  • `sql подключения` — список подключений (номер = аргумент команд)
  • `sql базы [N]` — базы данных подключения
  • `sql таблицы [N] [база <имя>] [поиск <текст>]` — список таблиц
  • `sql структура [N] <таблица>` — колонки, ключи, индексы, DDL
  • `sql кто` — кто вошёл; `sql выход` — закрыть сессию

*Данные (N — номер подключения, можно опускать)*
  • `sql строки [N] <таблица> [стр <номер>] [искать <текст>] [сорт <колонка>:desc]`
  • `sql далее` / `sql назад` — листать просмотр
  • `sql найти [N] <таблица> <текст>` — поиск по таблице
  • `sql экспорт xlsx|csv [N] <таблица>` — файл в чат

*Изменение данных (всегда с подтверждением: «да» / «отмена»)*
  • `sql добавить [N] <таблица> колонка=значение; колонка2=значение2`
  • `sql изменить [N] <таблица> <ключ> колонка=новое значение`
  • `sql удалить [N] <таблица> <ключ>` — строку по первичному ключу
  • `sql опустошить [N] <таблица>` — TRUNCATE (все строки)
  • `sql удалить таблицу [N] <имя>` — DROP TABLE (безвозвратно)

*SQL*
  • `sql запрос [N] <SQL>` — один оператор (SELECT, UPDATE, ...)
  • `sql скрипт [N] <SQL; SQL; ...>` — пакет операторов

*Сценарии — именованные SQL-шаблоны с параметрами (SQLWEB_SCENARIOS_ENABLED)*
  • `sql сценарий создать <имя> <SQL с :параметрами>` — сохранить
    (например: `sql сценарий создать psidata_msk SELECT Measure_ID, N, F, R,
    C0, C1, Fmax, Fmin FROM psidata WHERE msk = :msk LIMIT 200`)
  • `sql сценарии` — список; `sql сценарий показать <имя>` — SQL и параметры
  • `sql сценарий <имя> [значения…]` — запуск: значения по имени
    (`msk=26-6537`) или по порядку (`26-6537`); `?` в SQL — позиционный
    параметр; строки можно брать в кавычки
  • `sql сценарий удалить <имя>` — удалить

*Графики и статистика по данным (SQLWEB_SCENARIOS_ENABLED)*
  • `sql график [N] <SELECT> [x=<колонка>] [y=<колонка>]` — линейный график
    числовых колонок; `sql график сценарий <имя> [значения]` — по сценарию
  • `sql гистограмма [N] <SELECT> [по <колонка>] [корзин <n>]` — гистограмма
  • `sql плотность [N] <SELECT> [по <колонка>]` — плотность распределения
    (гистограмма + KDE)
  • `sql статистика [N] <SELECT> [по <колонке>]` — N, мин/макс, среднее,
    медиана, квартили, СКО, CV, выбросы IQR по числовым колонкам

*LLM-помощники (каждый отключается в .env)*
  • `sql ai <описание>` — LLM сама напишет SQL по фразе и выполнит его;
    SELECT сразу, изменяющие операторы — после подтверждения;
    после выполнения бот предложит сохранить SQL как сценарий
    (выключатель SQLWEB_LLM_SQL)
  • обычные фразы вошедшего администратора («покажи таблицы»,
    «структура psidata») бот переводит в команды режима
    (выключатель SQLWEB_LLM_ENABLED)

Значения: текст в кавычках или без, NULL, true/false, числа.
Изменяющие SQL-операторы (UPDATE/DELETE без WHERE и т.п.) бот выполняет
только после подтверждения. Результат SELECT от SQLWEB_PDF_ROWS_MIN строк
уходит полным PDF-файлом (в чате — превью первых строк; SQLWEB_QUERY_PDF).
Пароль в чате нигде не сохраняется и не пишется
в логи — в телеметрию команда попадает в маскированном виде."""


def op_help(user_id: int) -> dict:
    # справку можно читать и без входа — там нет данных, только команды
    return {"ok": True, "msg": SQLWEB_HELP}
