"""Авторизация веб-консоли RocketBot.

Режимы входа (выбирается автоматически):
  * MySQL (основная БД подключена) — логин и пароль проверяются по таблице
    пользователей (по умолчанию `пользователи`; если её нет — пробуется
    `users`). Доступ даётся:
      - пользователям с ролью «Администратор»: поле Role таблицы пользователей
        содержит id из users_roles_id, у которого name = 'Администратор';
      - пользователям любой другой роли, у которой в users_roles_data есть
        включённое право Rocket_Chat_Bot: строка с name = 'Rocket_Chat_Bot'
        и Status = 1;
  * локальный пароль (соединения с MySQL нет) — вход по общему паролю
    из .env (WEB_UI_PASSWORD), логин не запрашивается и не проверяется.

Сессии: случайный токен в HttpOnly-cookie `rb_session` + серверный словарь
с TTL (WEB_UI_SESSION_HOURS, по умолчанию 12 часов). Перезапуск приложения
сбрасывает все сессии. Попытки входа ограничены: не более 8 за минуту с
одного IP (защита от перебора).

Пароли в таблице пользователей: сравнивается открытым текстом, а если в БД
хранится hex-хеш длиной 32/40/64 символа — по MD5/SHA-1/SHA-256. Пустой
пароль в БД не даёт войти.

Имена таблиц и ключевые значения настраиваются в .env:
  DB_AUTH_USERS_TABLE      — таблица пользователей (по умолчанию «пользователи»);
  DB_AUTH_ROLES_TABLE      — справочник ролей (users_roles_id);
  DB_AUTH_ROLES_DATA_TABLE — права ролей (users_roles_data);
  DB_AUTH_ADMIN_ROLE       — имя роли с полным доступом («Администратор»);
  DB_AUTH_BOT_FEATURE      — имя права в users_roles_data (Rocket_Chat_Bot);
  DB_AUTH_COL_LOGIN / DB_AUTH_COL_PASSWORD / DB_AUTH_COL_ROLE — колонки
                             таблицы пользователей (пусто = подобрать
                             автоматически: login/логин/username/...,
                             password/пароль/..., Role/роль/role_id/...).
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import time
from typing import Optional

from sqlalchemy import text

import db
from config import SETTINGS

log = logging.getLogger(__name__)

SESSION_COOKIE = "rb_session"
_LOGIN_MAX_PER_MINUTE = 8


class AuthUnavailable(Exception):
    """Схема авторизации в БД не готова (нет таблиц/колонок) — фолбэк на .env."""


# --------------------------------------------------------------- настройки
_AUTH_ENV_DEFAULTS = {
    "users_table": ("DB_AUTH_USERS_TABLE", "пользователи"),
    "roles_table": ("DB_AUTH_ROLES_TABLE", "users_roles_id"),
    "roles_data_table": ("DB_AUTH_ROLES_DATA_TABLE", "users_roles_data"),
    "admin_role": ("DB_AUTH_ADMIN_ROLE", "Администратор"),
    "bot_feature": ("DB_AUTH_BOT_FEATURE", "Rocket_Chat_Bot"),
    "col_login": ("DB_AUTH_COL_LOGIN", ""),
    "col_password": ("DB_AUTH_COL_PASSWORD", ""),
    "col_role": ("DB_AUTH_COL_ROLE", "Role"),
}

# кандидаты колонок, если DB_AUTH_COL_* не заданы в .env
_LOGIN_CANDIDATES = ("login", "логин", "username", "user", "name", "имя",
                     "email", "почта")
_PASSWORD_CANDIDATES = ("password", "пароль", "pass", "passwd", "pwd")
_ROLE_CANDIDATES = ("role", "роль", "role_id", "id_role", "users_roles_id")


def _get_env_value(name: str, default: str = "") -> str:
    val = os.environ.get(name)
    if val is None or str(val).strip() == "":
        return default
    return str(val).strip()


def _auth_env() -> dict:
    return {key: _get_env_value(env_name, default)
            for key, (env_name, default) in _AUTH_ENV_DEFAULTS.items()}


def preferred_mode() -> str:
    """'db', если сконфигурирована и подключена MySQL, иначе 'env'."""
    if SETTINGS.db_url.startswith("mysql") and db.get_engine() is not None:
        return "db"
    return "env"


# ------------------------------------------------------------- сессии
_sessions: dict[str, dict] = {}


def session_ttl_seconds() -> int:
    try:
        hours = float(_get_env_value("WEB_UI_SESSION_HOURS", "12") or "12")
    except ValueError:
        hours = 12.0
    return max(1, int(hours * 3600))


def _prune_sessions() -> None:
    now = time.time()
    for token, session in list(_sessions.items()):
        if session["expires"] < now:
            _sessions.pop(token, None)


def create_session(username: str, role: Optional[str], mode: str) -> str:
    _prune_sessions()
    token = secrets.token_urlsafe(32)
    _sessions[token] = {
        "username": username,
        "role": role,
        "mode": mode,
        "expires": time.time() + session_ttl_seconds(),
    }
    return token


def get_session(token: Optional[str]) -> Optional[dict]:
    if not token:
        return None
    session = _sessions.get(token)
    if session is None:
        return None
    if session["expires"] < time.time():
        _sessions.pop(token, None)
        return None
    return dict(session)


def drop_session(token: Optional[str]) -> None:
    if token:
        _sessions.pop(token, None)


# ------------------------------------------------------- ограничение попыток
_login_attempts: dict[str, list[float]] = {}


def login_allowed(ip: str) -> bool:
    """Не более _LOGIN_MAX_PER_MINUTE попыток входа в минуту с одного IP."""
    now = time.time()
    recent = [t for t in _login_attempts.get(ip, []) if now - t < 60.0]
    if len(recent) >= _LOGIN_MAX_PER_MINUTE:
        _login_attempts[ip] = recent
        return False
    recent.append(now)
    _login_attempts[ip] = recent
    return True


# ------------------------------------------------- проверка через MySQL
def _table_columns(conn, table: str) -> list[str]:
    """Колонки таблицы в текущей схеме (пустой список = таблицы нет)."""
    rows = conn.execute(text(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t"),
        {"t": table}).fetchall()
    return [str(r[0]) for r in rows]


def _pick_column(columns: list[str], configured: str,
                 candidates: tuple) -> Optional[str]:
    """Колонка по имени из .env (без учёта регистра) или по списку синонимов."""
    if configured:
        for col in columns:
            if col.lower() == configured.strip().lower():
                return col
    lowered = {col.lower(): col for col in columns}
    for cand in candidates:
        got = lowered.get(cand.lower())
        if got:
            return got
    return None


def _verify_password(stored: str, given: str) -> bool:
    stored = str(stored or "")
    if not stored.strip():
        return False  # пустой пароль в БД не даёт войти
    if secrets.compare_digest(stored.encode("utf-8"), given.encode("utf-8")):
        return True
    h = stored.strip().lower()
    algo = {32: "md5", 40: "sha1", 64: "sha256"}.get(len(h))
    if algo and all(c in "0123456789abcdef" for c in h):
        digest = hashlib.new(algo, given.encode("utf-8")).hexdigest()
        return secrets.compare_digest(h, digest)
    return False


def _resolve_role_name(conn, env: dict, role_id) -> Optional[str]:
    """Имя роли из users_roles_id по id (None, если справочника нет)."""
    try:
        columns = _table_columns(conn, env["roles_table"])
        if not columns:
            return None
        id_col = _pick_column(columns, "id", ("id",))
        name_col = _pick_column(columns, "name", ("name", "название", "имя"))
        if not id_col or not name_col:
            return None
        row = conn.execute(
            text(f"SELECT `{name_col}` AS role_name FROM `{env['roles_table']}` "
                 f"WHERE `{id_col}` = :rid LIMIT 1"),
            {"rid": role_id}).mappings().first()
        if row and row["role_name"] is not None:
            return str(row["role_name"]).strip()
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось получить имя роли (id=%s): %s", role_id, e)
    return None


def _role_has_bot_feature(conn, env: dict, role_id) -> bool:
    """users_roles_data: есть строка name=Rocket_Chat_Bot со Status=1?"""
    try:
        columns = _table_columns(conn, env["roles_data_table"])
        if not columns:
            return False
        role_col = _pick_column(columns, "Role",
                                ("role", "roles", "role_id", "id_role",
                                 "users_roles_id"))
        name_col = _pick_column(columns, "name", ("name",))
        status_col = _pick_column(columns, "Status", ("status",))
        if not role_col or not name_col or not status_col:
            log.warning("В %r не найдены колонки роли/имени/статуса — право %s "
                        "не проверяется", env["roles_data_table"],
                        env["bot_feature"])
            return False
        row = conn.execute(
            text(f"SELECT 1 FROM `{env['roles_data_table']}` "
                 f"WHERE `{role_col}` = :rid AND `{name_col}` = :fname "
                 f"AND `{status_col}` IN (1, '1') LIMIT 1"),
            {"rid": role_id, "fname": env["bot_feature"]}).first()
        return row is not None
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось проверить право %s: %s", env["bot_feature"], e)
        return False


def _authenticate_db(engine, username: str, password: str) -> dict:
    env = _auth_env()
    deny = {"ok": False, "mode": "db"}
    with engine.connect() as conn:
        users_table = env["users_table"]
        columns = _table_columns(conn, users_table)
        if not columns and users_table.lower() != "users":
            users_table = "users"
            columns = _table_columns(conn, users_table)
        if not columns:
            raise AuthUnavailable(
                f"Таблица пользователей {env['users_table']!r} не найдена в БД")
        login_col = _pick_column(columns, env["col_login"], _LOGIN_CANDIDATES)
        password_col = _pick_column(columns, env["col_password"],
                                    _PASSWORD_CANDIDATES)
        role_col = _pick_column(columns, env["col_role"], _ROLE_CANDIDATES)
        if not login_col or not password_col:
            raise AuthUnavailable(
                f"В таблице {users_table!r} не найдены колонки логина/пароля "
                "(задайте DB_AUTH_COL_LOGIN / DB_AUTH_COL_PASSWORD в .env)")
        row = conn.execute(
            text(f"SELECT * FROM `{users_table}` "
                 f"WHERE `{login_col}` = :login LIMIT 1"),
            {"login": username}).mappings().first()
        if row is None or not _verify_password(str(row[password_col] or ""),
                                               password):
            return {**deny, "error": "Неверный логин или пароль"}
        role_id = row[role_col] if role_col else None
        if role_id in (None, ""):
            # без роли нет ни «Администратора», ни права Rocket_Chat_Bot
            return {**deny, "error": "Неверный логин или пароль"}
        role_name = _resolve_role_name(conn, env, role_id)
        if (role_name
                and role_name.lower() == env["admin_role"].strip().lower()):
            return {"ok": True, "mode": "db", "username": username,
                    "role": role_name}
        if _role_has_bot_feature(conn, env, role_id):
            return {"ok": True, "mode": "db", "username": username,
                    "role": role_name or str(role_id)}
        return {**deny, "error": "Недостаточно прав: нужна роль "
                f"«{env['admin_role']}» или право {env['bot_feature']} "
                "(Status=1)"}


# ------------------------------------------------- проверка без БД (.env)
def _authenticate_env(username: str, password: str,
                      notice: Optional[str] = None) -> dict:
    expected = _get_env_value("WEB_UI_PASSWORD")
    if not expected:
        return {"ok": False, "mode": "env",
                "error": "БД недоступна, а WEB_UI_PASSWORD в .env не задан — "
                         "вход невозможен"}
    if notice:
        log.info("Фолбэк-вход по .env (%s)", notice)
    if secrets.compare_digest(password.encode("utf-8"),
                              expected.encode("utf-8")):
        return {"ok": True, "mode": "env", "username": username or "admin",
                "role": "локальный доступ"}
    return {"ok": False, "mode": "env",
            "error": "Неверный пароль (режим без БД: сравнение с "
                     "WEB_UI_PASSWORD из .env)"}


# ------------------------------------------------------------ общий вход
def authenticate(username: str, password: str) -> dict:
    """Проверить учётные данные: MySQL-пользователи, при недоступной БД — .env.

    Возвращает {'ok': bool, 'mode': 'db'|'env', 'username', 'role',
    'error'} — при ok=False поля username/role отсутствуют.
    """
    username = (username or "").strip()[:128]
    password = password or ""
    if SETTINGS.db_url.startswith("mysql"):
        engine = db.get_engine()
        if engine is not None:
            try:
                return _authenticate_db(engine, username, password)
            except AuthUnavailable as e:
                log.warning("Авторизация через БД недоступна (%s) — "
                            "фолбэк на пароль из .env", e)
                return _authenticate_env(username, password, notice=str(e))
            except Exception as e:  # noqa: BLE001
                log.warning("Ошибка авторизации через БД: %s — "
                            "фолбэк на пароль из .env", e)
                return _authenticate_env(username, password, notice=str(e))
    return _authenticate_env(username, password)


# ------------------------------------------------- вход в SQL-режим бота
def _authenticate_admin_db(engine, username: str, password: str) -> dict:
    """Проверка по таблице пользователей: подходит ТОЛЬКО роль «Администратор».

    В отличие от _authenticate_db право Rocket_Chat_Bot не принимается.
    Схема аутентификации не готова -> AuthUnavailable (фолбэк на .env).
    """
    env = _auth_env()
    with engine.connect() as conn:
        users_table = env["users_table"]
        columns = _table_columns(conn, users_table)
        if not columns and users_table.lower() != "users":
            users_table = "users"
            columns = _table_columns(conn, users_table)
        if not columns:
            raise AuthUnavailable(
                f"Таблица пользователей {env['users_table']!r} не найдена в БД")
        login_col = _pick_column(columns, env["col_login"], _LOGIN_CANDIDATES)
        password_col = _pick_column(columns, env["col_password"],
                                    _PASSWORD_CANDIDATES)
        role_col = _pick_column(columns, env["col_role"], _ROLE_CANDIDATES)
        if not login_col or not password_col:
            raise AuthUnavailable(
                f"В таблице {users_table!r} не найдены колонки логина/пароля "
                "(задайте DB_AUTH_COL_LOGIN / DB_AUTH_COL_PASSWORD в .env)")
        row = conn.execute(
            text(f"SELECT * FROM `{users_table}` "
                 f"WHERE `{login_col}` = :login LIMIT 1"),
            {"login": username}).mappings().first()
        if row is None or not _verify_password(str(row[password_col] or ""),
                                               password):
            return {"ok": False, "error": "Неверный логин или пароль"}
        if role_col is None:
            raise AuthUnavailable(
                f"В таблице {users_table!r} не найдена колонка роли "
                "(задайте DB_AUTH_COL_ROLE в .env)")
        role_id = row[role_col]
        if role_id in (None, ""):
            return {"ok": False,
                    "error": "У пользователя не указана роль — доступ только "
                             f"у роли «{env['admin_role']}»"}
        role_name = _resolve_role_name(conn, env, role_id)
        if (role_name
                and role_name.lower() == env["admin_role"].strip().lower()):
            return {"ok": True, "mode": "db", "username": username,
                    "role": role_name}
        return {"ok": False,
                "error": "Режим SQL доступен только роли "
                         f"«{env['admin_role']}», у вас: {role_name or role_id}"}


def _authenticate_admin_env(username: str, password: str,
                            notice: Optional[str] = None) -> dict:
    """Фолбэк без БД: общий пароль SQLWEB_ADMIN_PASSWORD из .env."""
    expected = _get_env_value("SQLWEB_ADMIN_PASSWORD")
    if not expected:
        return {"ok": False,
                "error": "БД недоступна, а SQLWEB_ADMIN_PASSWORD в .env не "
                         "задан — вход в режим SQL невозможен"}
    if notice:
        log.info("Вход в SQL-режим по .env (%s)", notice)
    if secrets.compare_digest(password.encode("utf-8"),
                              expected.encode("utf-8")):
        return {"ok": True, "mode": "env", "username": username or "admin",
                "role": "Администратор (локальный доступ)"}
    return {"ok": False,
            "error": "Неверный пароль (режим без БД: сравнение с "
                     "SQLWEB_ADMIN_PASSWORD из .env)"}


def authenticate_admin(username: str, password: str) -> dict:
    """Вход в закрытый режим SQL (Sql-web-client) в чате.

    Требования: пароль из таблицы пользователей MySQL (как у веб-консоли),
    роль — только «Администратор» (users_roles_id.name). Право
    Rocket_Chat_Bot НЕ принимается. Когда БД недоступна — общий пароль
    SQLWEB_ADMIN_PASSWORD из .env (без проверки логина).

    Возвращает {'ok': True, 'mode': 'db'|'env', 'username', 'role'} или
    {'ok': False, 'error': ...}. Пароль никуда не пишется.
    """
    username = (username or "").strip()[:128]
    password = password or ""
    if not username or not password:
        return {"ok": False,
                "error": "Укажите логин и пароль: sql вход <логин> <пароль>"}
    if SETTINGS.db_url.startswith("mysql"):
        engine = db.get_engine()
        if engine is not None:
            try:
                return _authenticate_admin_db(engine, username, password)
            except AuthUnavailable as e:
                log.warning("SQL-режим: авторизация через БД недоступна (%s) "
                            "— фолбэк на SQLWEB_ADMIN_PASSWORD", e)
                return _authenticate_admin_env(username, password, notice=str(e))
            except Exception as e:  # noqa: BLE001
                log.warning("SQL-режим: ошибка авторизации через БД: %s — "
                            "фолбэк на SQLWEB_ADMIN_PASSWORD", e)
                return _authenticate_admin_env(username, password, notice=str(e))
    return _authenticate_admin_env(username, password)


# ------------------------------------- вход для сохранённых команд (роли)
def _authenticate_any_role_db(engine, username: str, password: str) -> dict:
    """Проверка по таблице пользователей: ЛЮБАЯ роль (для `вход` в чате).

    В отличие от _authenticate_admin_db роль не ограничена: команды уровня
    «Доступ» проверяются по ролям, сохранённым в самой команде. Роль из
    users_roles_id; без роли вход не проходит (нечего проверять).
    """
    env = _auth_env()
    with engine.connect() as conn:
        users_table = env["users_table"]
        columns = _table_columns(conn, users_table)
        if not columns and users_table.lower() != "users":
            users_table = "users"
            columns = _table_columns(conn, users_table)
        if not columns:
            raise AuthUnavailable(
                f"Таблица пользователей {env['users_table']!r} не найдена в БД")
        login_col = _pick_column(columns, env["col_login"], _LOGIN_CANDIDATES)
        password_col = _pick_column(columns, env["col_password"],
                                    _PASSWORD_CANDIDATES)
        role_col = _pick_column(columns, env["col_role"], _ROLE_CANDIDATES)
        if not login_col or not password_col:
            raise AuthUnavailable(
                f"В таблице {users_table!r} не найдены колонки логина/пароля "
                "(задайте DB_AUTH_COL_LOGIN / DB_AUTH_COL_PASSWORD в .env)")
        row = conn.execute(
            text(f"SELECT * FROM `{users_table}` "
                 f"WHERE `{login_col}` = :login LIMIT 1"),
            {"login": username}).mappings().first()
        if row is None or not _verify_password(str(row[password_col] or ""),
                                               password):
            return {"ok": False, "error": "Неверный логин или пароль"}
        if role_col is None:
            raise AuthUnavailable(
                f"В таблице {users_table!r} не найдена колонка роли "
                "(задайте DB_AUTH_COL_ROLE в .env)")
        role_id = row[role_col]
        if role_id in (None, ""):
            return {"ok": False,
                    "error": "У пользователя не указана роль — вход для "
                             "команд недоступен"}
        role_name = _resolve_role_name(conn, env, role_id)
        return {"ok": True, "mode": "db", "username": username,
                "role": role_name or str(role_id)}


def authenticate_any_role(username: str, password: str) -> dict:
    """Вход для сохранённых команд с доступом по роли (`вход` в чате).

    Как authenticate_admin, но роль ЛЮБАЯ: проверка прав делается по списку
    ролей самой команды (command_service). Фолбэк без БД — общий пароль
    SQLWEB_ADMIN_PASSWORD из .env, роль «Администратор (локальный доступ)».

    Возвращает {'ok': True, 'mode': 'db'|'env', 'username', 'role'} или
    {'ok': False, 'error': ...}. Пароль никуда не пишется.
    """
    username = (username or "").strip()[:128]
    password = password or ""
    if not username or not password:
        return {"ok": False,
                "error": "Укажите логин и пароль: вход <логин> <пароль>"}
    if SETTINGS.db_url.startswith("mysql"):
        engine = db.get_engine()
        if engine is not None:
            try:
                return _authenticate_any_role_db(engine, username, password)
            except AuthUnavailable as e:
                log.warning("Вход для команд: схема авторизации недоступна "
                            "(%s) — фолбэк на SQLWEB_ADMIN_PASSWORD", e)
                return _authenticate_admin_env(username, password, notice=str(e))
            except Exception as e:  # noqa: BLE001
                log.warning("Вход для команд: ошибка авторизации через БД: %s "
                            "— фолбэк на SQLWEB_ADMIN_PASSWORD", e)
                return _authenticate_admin_env(username, password, notice=str(e))
    return _authenticate_admin_env(username, password)
