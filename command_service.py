"""Сохранённые команды бота: SQL-запросы и сценарии как команды чата.

Администратор сохраняет SQL-запрос или сценарий под коротким именем
(`Сценарий <SQL> Сохранить команду <имя> …` в режиме SQL или
`sql ai команда <имя> <описание>` — сценарий пишет LLM), после чего
команду можно выполнять из чата: `Команда <имя> [<данные> …]` — и в
обычном режиме, и в режиме SQL.

Уровни доступа команды (поле access):
  * sql    — «SQL»: доступна только в режиме SQL (вошёл «Администратор»);
  * public — «Общая»: доступна всем и выводится в HELP чата;
  * hidden — «Скрытая»: доступна всем, но в HELP не выводится;
  * roles  — «Доступ»: доступна пользователям с перечисленными ролями
    (несколько ролей через запятую); вход — `вход <логин> <пароль>`
    (логин/пароль из таблицы пользователей, как вход в SQL-режим).
    Вошедший в SQL-режим администратор имеет доступ ко всем командам.

Категории (поле category) — произвольные ярлыки для группировки команд,
создаются автоматически при сохранении; по умолчанию «все». Список команд
категории: `список команд категория <имя>` / `sql команды категория <имя>`.

Хранение — производственная MySQL (db.py): таблицы bot_commands
(имя, тело, категория, доступ, роли, автор) и bot_command_categories
(справочник категорий). Обе таблицы создаются автоматически.

Сценарий может содержать плейсхолдеры {1}, {2}, … — при выполнении в них
подставляются данные `Команда <имя> <данные1> <данные2>` (каждое данное в
своих угловых скобках). Значение, похожее на число, подставляется как
число, остальное — как экранированная строка в одинарных кавычках.

Все операции возвращают {'ok': bool, 'msg': str} (+ 'confirm' — нужен
диалог подтверждения «да»/«отмена», как в sqlweb_service).
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Optional

import db
from config import SETTINGS

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- константы
# уровни доступа
ACCESS_SQL = "sql"          # только режим SQL
ACCESS_PUBLIC = "public"    # всем + HELP
ACCESS_HIDDEN = "hidden"    # всем, без HELP
ACCESS_ROLES = "roles"      # перечисленным ролям
ACCESS_ALL = (ACCESS_SQL, ACCESS_PUBLIC, ACCESS_HIDDEN, ACCESS_ROLES)

ACCESS_LABELS = {
    ACCESS_SQL: "SQL",
    ACCESS_PUBLIC: "Общая",
    ACCESS_HIDDEN: "Скрытая",
    ACCESS_ROLES: "Доступ",
}

# категория, если не указана при сохранении
DEFAULT_CATEGORY = "все"

# валидное имя команды / категории
NAME_RE = re.compile(r"^[\w\-. ]{1,64}$", re.UNICODE)

# плейсхолдеры {1}..{N} в теле команды
PLACEHOLDER_RE = re.compile(r"\{(\d{1,3})\}")

# «изменяющий» SQL — те же слова, что в sqlweb_service._WRITE_SQL_RE
_WRITE_SQL_RE = re.compile(
    r"\b(insert|update|delete|drop|truncate|alter|create|replace|merge|"
    r"grant|revoke)\b", re.I)


def _write_sql(sql: str) -> bool:
    """Сценарий изменяет данные (INSERT/UPDATE/DELETE/DDL)?"""
    return bool(_WRITE_SQL_RE.search(sql or ""))


# число в кавычках или без (подстановка данных)
_NUM_RE = re.compile(r"^-?\d+(?:[.,]\d+)?$")

# сессии пользователей (вход `вход <логин> <пароль>` для команд «Доступ»)
_LOGIN_MAX_PER_MINUTE = 5


# ================================================================ таблицы
def _engine():
    engine = db.get_engine()
    if engine is None:
        raise ConnectionError("БД недоступна (проверьте DB_URL)")
    return engine


def _table_commands() -> str:
    return SETTINGS.bot_commands_table


def _table_categories() -> str:
    return SETTINGS.bot_categories_table


_tables_ready = False


def _ensure_tables() -> None:
    """Создать bot_commands / bot_command_categories, если их нет (однократно).

    DDL зависит от диалекта: MySQL — производственный вариант, SQLite —
    для автотестов (db.get_engine подменяется движком sqlite).
    """
    global _tables_ready
    if _tables_ready:
        return
    engine = _engine()
    cmds, cats = _table_commands(), _table_categories()
    if engine.dialect.name == "mysql":
        ddl = [
            f"""CREATE TABLE IF NOT EXISTS `{cmds}` (
              `id` INT AUTO_INCREMENT PRIMARY KEY,
              `name` VARCHAR(64) NOT NULL UNIQUE,
              `body` TEXT NOT NULL,
              `category` VARCHAR(64) NOT NULL DEFAULT '{DEFAULT_CATEGORY}',
              `access` VARCHAR(12) NOT NULL DEFAULT '{ACCESS_SQL}',
              `roles` TEXT NULL,
              `created_by` VARCHAR(128) NULL,
              `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
              `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
            f"""CREATE TABLE IF NOT EXISTS `{cats}` (
              `id` INT AUTO_INCREMENT PRIMARY KEY,
              `name` VARCHAR(64) NOT NULL UNIQUE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        ]
    else:
        # SQLite (автотесты): те же колонки, переносимый DDL
        ddl = [
            f"""CREATE TABLE IF NOT EXISTS {cmds} (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              name TEXT NOT NULL UNIQUE,
              body TEXT NOT NULL,
              category TEXT NOT NULL DEFAULT '{DEFAULT_CATEGORY}',
              access TEXT NOT NULL DEFAULT '{ACCESS_SQL}',
              roles TEXT,
              created_by TEXT,
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""",
            f"""CREATE TABLE IF NOT EXISTS {cats} (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              name TEXT NOT NULL UNIQUE
            )""",
        ]
    with engine.begin() as conn:
        from sqlalchemy import text
        for stmt in ddl:
            conn.execute(text(stmt))
    _ensure_category(DEFAULT_CATEGORY)
    _tables_ready = True


def reset_tables_cache() -> None:
    """Сброс кэша «таблицы созданы» (после смены имён таблиц в .env)."""
    global _tables_ready
    _tables_ready = False


def _ensure_category(name: str) -> None:
    """Категория существует (создаётся, если её нет)."""
    name = (name or "").strip()
    if not name:
        return
    cats = _table_categories()
    if db.fetchone(f"SELECT id FROM `{cats}` WHERE name = :n", {"n": name}) is None:
        try:
            db.execute_write(
                f"INSERT INTO `{cats}` (name) VALUES (:n)", {"n": name})
        except Exception:                            # noqa: BLE001
            # гонка с параллельной вставкой — категория уже создана
            pass


# ============================================================ валидация
def validate_name(name: str, what: str = "имя команды") -> Optional[str]:
    """Текст ошибки или None, если имя корректно."""
    name = (name or "").strip()
    if not name:
        return f"Не указано {what}."
    if len(name) > 64:
        return f"{what.capitalize()} длиннее 64 символов."
    if not NAME_RE.match(name):
        return (f"Некорректное {what} «{name}»: допустимы буквы, цифры, "
                "дефис, подчёркивание, точка и пробелы.")
    return None


_ACCESS_WORDS = {
    "sql": ACCESS_SQL, "скл": ACCESS_SQL,
    "общая": ACCESS_PUBLIC, "общий": ACCESS_PUBLIC, "общие": ACCESS_PUBLIC,
    "public": ACCESS_PUBLIC,
    "скрытая": ACCESS_HIDDEN, "скрытый": ACCESS_HIDDEN, "скрытые": ACCESS_HIDDEN,
    "hidden": ACCESS_HIDDEN,
    "доступ": ACCESS_ROLES, "доступы": ACCESS_ROLES, "роль": ACCESS_ROLES,
    "роли": ACCESS_ROLES, "roles": ACCESS_ROLES, "role": ACCESS_ROLES,
}


def parse_access_spec(spec: str) -> tuple[Optional[str], list[str], Optional[str]]:
    """Спецификация доступа «<SQL|Общая|Скрытая|Доступ[:Роли]>» -> разбор.

    Поддерживаются варианты записи уровня «Доступ» с ролями:
      «Доступ:Роль1,Роль2», «Доступ Роль1,Роль2», «Доступ,Роль1,Роль2».
    Возвращает (access, roles, текст_ошибки).
    """
    s = (spec or "").strip().strip("<>")
    if not s:
        return None, [], "Не указан уровень доступа."
    low = s.lower()
    # «доступ» может быть с ролями в той же строке
    m = re.match(r"^(доступ|доступы|roles|роль|роли)\s*[:,]?\s*(.*)$", low)
    if m:
        rest = s[len(m.group(1)):].lstrip(" \t:,")
        roles = [r.strip() for r in re.split(r"[;,]", rest) if r.strip()]
        if not roles:
            return ACCESS_ROLES, [], ("Для уровня «Доступ» укажите роли: "
                                      "`доступ <Доступ:Роль1,Роль2>`.")
        bad = [r for r in roles if len(r) > 128]
        if bad:
            return ACCESS_ROLES, roles, "Слишком длинное имя роли."
        return ACCESS_ROLES, roles, None
    access = _ACCESS_WORDS.get(low)
    if access is None:
        return None, [], ("Неизвестный уровень доступа «%s». Доступно: "
                          "SQL, Общая, Скрытая, Доступ:Роль1,Роль2." % s)
    return access, [], None


def access_label(access: str, roles: Optional[list]) -> str:
    """Человекочитаемый уровень доступа («Доступ: Админ, Технолог»)."""
    access = access or ACCESS_SQL
    label = ACCESS_LABELS.get(access, access)
    if access == ACCESS_ROLES and roles:
        label += ": " + ", ".join(roles)
    return label


# ============================================================ сессии
# вход `вход <логин> <пароль>` — роль пользователя для команд «Доступ»
_user_sessions: dict[Any, dict] = {}
_failed_logins: dict[str, list[float]] = {}


def _session_ttl() -> float:
    """TTL сессии команд — как у сессии SQL-режима (SQLWEB_SESSION_HOURS)."""
    try:
        hours = float(SETTINGS.sqlweb_session_hours or 4)
    except ValueError:
        hours = 4.0
    return max(0.5, hours) * 3600.0


def _prune_sessions() -> None:
    now = time.time()
    for uid, sess in list(_user_sessions.items()):
        if sess["expires"] < now:
            _user_sessions.pop(uid, None)


def session_info(user_id) -> Optional[dict]:
    """Живая сессия пользователя (вход `вход …`) или None."""
    if user_id is None:
        return None
    _prune_sessions()
    sess = _user_sessions.get(user_id)
    if sess is None:
        return None
    if sess["expires"] < time.time():
        _user_sessions.pop(user_id, None)
        return None
    return sess


def _login_throttled(login: str) -> bool:
    now = time.time()
    recent = [t for t in _failed_logins.get(login, []) if now - t < 60.0]
    _failed_logins[login] = recent
    return len(recent) >= _LOGIN_MAX_PER_MINUTE


def _register_failed_login(login: str) -> None:
    _failed_logins.setdefault(login, []).append(time.time())


def op_login(user_id, rc_username: str, login: str, password: str) -> dict:
    """`вход <логин> <пароль>` — сессия для команд уровня «Доступ».

    Логин и пароль — как у входа в SQL-режим (таблица пользователей
    MySQL), но роль допустима любая: список ролей хранится в команде.
    """
    import auth_service
    import sqlweb_service
    login = (login or "").strip()
    if not login or not password:
        return {"ok": False, "msg": "Укажите логин и пароль: "
                "`вход <логин> <пароль>`"}
    if _login_throttled(login):
        return {"ok": False, "msg": "Слишком много неудачных попыток входа — "
                "подождите минуту."}
    res = auth_service.authenticate_any_role(login, password)
    if not res.get("ok"):
        _register_failed_login(login)
        log.info("Вход для команд: отказ для %s (запрос от @%s)",
                 login, rc_username)
        return {"ok": False, "msg": res.get("error") or "Вход не прошёл"}
    _user_sessions[user_id] = {
        "username": res["username"],
        "role": res.get("role") or "",
        "expires": time.time() + _session_ttl(),
    }
    log.info("Вход для команд: %s (роль %s) — пользователь @%s",
             res["username"], res.get("role"), rc_username)
    # админ в SQL-режиме уже и так может всё
    sql_sess = sqlweb_service.session_info(user_id)
    extra = ""
    if sql_sess is not None:
        extra = " (у вас уже открыт режим SQL — команды доступны и так)"
    return {"ok": True, "msg": f"Вы вошли: {res['username']} "
            f"(роль: {res.get('role') or '—'}). Команды уровня «Доступ» "
            f"для вашей роли теперь доступны{extra}. Выход: `выход`."}


def op_logout(user_id) -> dict:
    """`выход` — закрыть сессию пользователя (и сессию SQL, если есть)."""
    import sqlweb_service
    closed = []
    if session_info(user_id) is not None:
        _user_sessions.pop(user_id, None)
        closed.append("сессия команд")
    if sqlweb_service.session_info(user_id) is not None:
        sqlweb_service.op_logout(user_id)
        closed.append("режим SQL")
    if not closed:
        return {"ok": True, "msg": "Сессий не было."}
    return {"ok": True, "msg": "Закрыто: " + ", ".join(closed) + "."}


def user_access(user_id) -> dict:
    """Права пользователя на сохранённые команды.

    {'admin': bool, 'username': str|None, 'role': str|None}:
      * admin — активная сессия SQL-режима (доступ ко всем командам);
      * role — роль из сессии `вход` (для команд «Доступ»).
    """
    import sqlweb_service
    sql_sess = sqlweb_service.session_info(user_id)
    if sql_sess is not None:
        return {"admin": True, "username": sql_sess.get("username"),
                "role": sql_sess.get("role")}
    sess = session_info(user_id)
    if sess is not None:
        return {"admin": False, "username": sess.get("username"),
                "role": sess.get("role")}
    return {"admin": False, "username": None, "role": None}


def check_access(user_id, cmd: dict) -> tuple[bool, str]:
    """Доступ пользователя к команде: (ok, причина отказа)."""
    access = cmd.get("access") or ACCESS_SQL
    if access in (ACCESS_PUBLIC, ACCESS_HIDDEN):
        return True, ""
    rights = user_access(user_id)
    if access == ACCESS_SQL:
        if rights["admin"]:
            return True, ""
        return False, ("Команда доступна только в режиме SQL. Вход: "
                       "`sql вход <логин> <пароль>`.")
    if access == ACCESS_ROLES:
        if rights["admin"]:
            return True, ""
        roles = cmd.get("roles") or []
        user_role = (rights.get("role") or "").strip().lower()
        if not user_role:
            return False, ("Команда доступна по роли (нужна одна из: "
                           f"{', '.join(roles)}). Вход: `вход <логин> <пароль>`.")
        for r in roles:
            if r.strip().lower() == user_role:
                return True, ""
        return False, (f"Команда доступна ролям: {', '.join(roles)} "
                       f"(ваша роль: {rights.get('role')}).")
    return False, "Неизвестный уровень доступа."


# ============================================================ CRUD
def _row_to_cmd(row: dict) -> dict:
    roles = []
    if row.get("roles"):
        try:
            data = json.loads(row["roles"])
            if isinstance(data, list):
                roles = [str(r) for r in data]
        except ValueError:
            roles = [r.strip() for r in str(row["roles"]).split(",") if r.strip()]
    return {
        "id": row.get("id"),
        "name": str(row.get("name") or ""),
        "body": str(row.get("body") or ""),
        "category": str(row.get("category") or DEFAULT_CATEGORY),
        "access": str(row.get("access") or ACCESS_SQL),
        "roles": roles,
        "created_by": row.get("created_by"),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
    }


def get_command(name: str) -> Optional[dict]:
    """Команда по имени (без учёта регистра) или None."""
    _ensure_tables()
    name = (name or "").strip()
    if not name:
        return None
    cmds = _table_commands()
    row = db.fetchone(
        f"SELECT * FROM `{cmds}` WHERE name = :n LIMIT 1", {"n": name})
    if row is None:
        # регистронезависимый поиск: LOWER() в SQLite не умеет кириллицу,
        # поэтому сравниваем в Python (команд немного — дёшево)
        low = name.casefold()
        for r in db.fetchall(f"SELECT * FROM `{cmds}`"):
            if str(r.get("name") or "").casefold() == low:
                row = r
                break
    return _row_to_cmd(row) if row else None


def save_command(name: str, body: str, category: str = "",
                 access: str = "", roles: Optional[list] = None,
                 created_by: str = "") -> dict:
    """Сохранить/перезаписать команду. Категория создаётся при отсутствии."""
    err = validate_name(name)
    if err:
        return {"ok": False, "msg": err}
    body = (body or "").strip()
    if not body:
        return {"ok": False, "msg": "Пустой сценарий — нечего сохранять."}
    if len(body) > 8000:
        return {"ok": False, "msg": "Сценарий длиннее 8000 символов."}
    category = (category or "").strip() or DEFAULT_CATEGORY
    err = validate_name(category, "имя категории")
    if err:
        return {"ok": False, "msg": err}
    if not access:
        access = ACCESS_SQL
    if access not in ACCESS_ALL:
        return {"ok": False, "msg": "Неизвестный уровень доступа."}
    if access == ACCESS_ROLES and not roles:
        return {"ok": False, "msg": "Для уровня «Доступ» укажите роли: "
                "`доступ <Доступ:Роль1,Роль2>`."}
    roles = [str(r).strip() for r in (roles or []) if str(r).strip()]
    _ensure_tables()
    cmds = _table_commands()
    _ensure_category(category)
    existing = get_command(name)
    params = {
        "n": name.strip(), "b": body, "c": category, "a": access,
        "r": json.dumps(roles, ensure_ascii=False) if roles else None,
        "u": (created_by or "")[:128] or None,
    }
    if existing:
        db.execute_write(
            f"UPDATE `{cmds}` SET body = :b, category = :c, access = :a, "
            f"roles = :r, created_by = COALESCE(:u, created_by), "
            f"updated_at = CURRENT_TIMESTAMP WHERE id = :id",
            {**params, "id": existing["id"]})
    else:
        db.execute_write(
            f"INSERT INTO `{cmds}` (name, body, category, access, roles, "
            f"created_by) VALUES (:n, :b, :c, :a, :r, :u)", params)
    label = access_label(access, roles)
    action = "обновлена" if existing else "сохранена"
    return {"ok": True, "msg": f"Команда <{name}> {action}: категория "
            f"«{category}», доступ «{label}».",
            "cmd": get_command(name)}


def update_command(name: str, category: Optional[str] = None,
                   access: Optional[str] = None,
                   roles: Optional[list] = None) -> dict:
    """`Команда Изменить <имя> [категория <кат>] [доступ <доступ>]`."""
    cmd = get_command(name)
    if cmd is None:
        return {"ok": False, "msg": f"Команда <{name}> не найдена. Список: "
                "`sql команды`."}
    changes: list[str] = []
    new_category = cmd["category"]
    new_access = cmd["access"]
    new_roles = cmd["roles"]
    if category is not None:
        category = (category or "").strip() or DEFAULT_CATEGORY
        err = validate_name(category, "имя категории")
        if err:
            return {"ok": False, "msg": err}
        if category != cmd["category"]:
            _ensure_category(category)
            new_category = category
            changes.append(f"категория: «{cmd['category']}» -> «{category}»")
    if access is not None:
        if access not in ACCESS_ALL:
            return {"ok": False, "msg": "Неизвестный уровень доступа."}
        if access == ACCESS_ROLES and not roles:
            return {"ok": False, "msg": "Для уровня «Доступ» укажите роли: "
                    "`доступ <Доступ:Роль1,Роль2>`."}
        if access != cmd["access"] or (access == ACCESS_ROLES
                                       and roles != cmd["roles"]):
            old = access_label(cmd["access"], cmd["roles"])
            new_roles = roles if roles is not None else cmd["roles"]
            new_access = access
            changes.append(f"доступ: «{old}» -> "
                           f"«{access_label(access, new_roles)}»")
    if not changes:
        return {"ok": True, "msg": f"Команда <{cmd['name']}>: изменений нет "
                f"(категория «{cmd['category']}», доступ "
                f"«{access_label(cmd['access'], cmd['roles'])}»)."}
    cmds = _table_commands()
    db.execute_write(
        f"UPDATE `{cmds}` SET category = :c, access = :a, roles = :r, "
        f"updated_at = CURRENT_TIMESTAMP WHERE id = :id",
        {"c": new_category, "a": new_access,
         "r": json.dumps(new_roles, ensure_ascii=False) if new_roles else None,
         "id": cmd["id"]})
    return {"ok": True, "msg": f"Команда <{cmd['name']}> изменена: "
            + "; ".join(changes) + "."}


def delete_command(name: str) -> dict:
    """`Команда Удалить <имя>` (с подтверждением в обработчике)."""
    cmd = get_command(name)
    if cmd is None:
        return {"ok": False, "msg": f"Команда <{name}> не найдена. Список: "
                "`sql команды`."}
    cmds = _table_commands()
    db.execute_write(f"DELETE FROM `{cmds}` WHERE id = :id",
                     {"id": cmd["id"]})
    return {"ok": True, "msg": f"Команда <{cmd['name']}> удалена "
            f"(категория «{cmd['category']}», доступ "
            f"«{access_label(cmd['access'], cmd['roles'])}»)."}


def list_commands(category: str = "") -> list[dict]:
    """Все команды (или команды одной категории), отсортированы по имени."""
    _ensure_tables()
    cmds = _table_commands()
    rows = db.fetchall(f"SELECT * FROM `{cmds}` ORDER BY name")
    out = [_row_to_cmd(r) for r in rows]
    if category:
        low = (category or "").strip().casefold()
        out = [c for c in out if c["category"].casefold() == low]
    return out


def list_categories() -> list[str]:
    """Список категорий (справочник, по алфавиту)."""
    _ensure_tables()
    cats = _table_categories()
    rows = db.fetchall(f"SELECT name FROM `{cats}` ORDER BY name")
    return [str(r["name"]) for r in rows]


def public_commands() -> list[dict]:
    """Команды уровня «Общая» — для HELP чата (БД недоступна -> [])."""
    try:
        return [c for c in list_commands() if c["access"] == ACCESS_PUBLIC]
    except Exception as e:                             # noqa: BLE001
        log.debug("HELP: список общих команд не получен: %s", e)
        return []


def known_roles() -> list[str]:
    """Имена ролей из справочника (users_roles_id), если он доступен."""
    try:
        import auth_service
        env = {"roles_table": _env_roles_table()}
        engine = _engine()
        from sqlalchemy import text
        with engine.connect() as conn:
            columns = auth_service._table_columns(conn, env["roles_table"])
            if not columns:
                return []
            id_col = auth_service._pick_column(columns, "id", ("id",))
            name_col = auth_service._pick_column(
                columns, "name", ("name", "название", "имя"))
            if not id_col or not name_col:
                return []
            rows = conn.execute(text(
                f"SELECT `{name_col}` AS role_name FROM "
                f"`{env['roles_table']}` ORDER BY `{id_col}`")).fetchall()
            return [str(r[0]) for r in rows if r[0] is not None]
    except Exception:                                  # noqa: BLE001
        return []


def _env_roles_table() -> str:
    import auth_service
    return auth_service._get_env_value("DB_AUTH_ROLES_TABLE", "users_roles_id")


# ============================================================ плейсхолдеры
def expand_body(body: str, data: Optional[list]) -> tuple[str, Optional[str]]:
    """Подставить данные в плейсхолдеры {1}..{N}.

    Возвращает (sql, текст_ошибки|None). Числоподобное данное подставляется
    как есть, остальное — как экранированная строка в одинарных кавычках.
    """
    body = (body or "").strip()
    data = [str(d).strip() for d in (data or []) if str(d).strip()]
    ph_nums = sorted({int(n) for n in PLACEHOLDER_RE.findall(body)})
    if ph_nums:
        needed = max(ph_nums)
        if len(data) < needed:
            args = " ".join(f"<{i}>" for i in range(1, needed + 1))
            return "", (f"Команда требует {needed} данных — подставьте их: "
                        f"`Команда <имя> {args}`.")
    if data and not ph_nums:
        return "", ("Команда не принимает данные (в сценарии нет "
                    "плейсхолдеров {1}, {2}, …).")
    if ph_nums and len(data) > max(ph_nums):
        return "", (f"Команда принимает {max(ph_nums)} данных, "
                    f"передано {len(data)}.")

    def _subst(m: re.Match) -> str:
        idx = int(m.group(1))
        if idx > len(data):
            return m.group(0)
        return _sql_literal(data[idx - 1])

    sql = PLACEHOLDER_RE.sub(_subst, body)
    return sql, None


def _sql_literal(value: str) -> str:
    """Данное пользователя -> безопасный SQL-литерал."""
    v = (value or "").strip()
    if _NUM_RE.match(v):
        return v.replace(",", ".")
    return "'" + v.replace("'", "''") + "'"


# ============================================================ выполнение
def _sqlweb_ready() -> tuple[bool, str]:
    import sqlweb_service
    if not sqlweb_service.mode_enabled():
        return False, ("Выполнение команд требует настроенного сервера "
                       "Sql-web-client (SQLWEB_BASE_URL в .env).")
    return True, ""


def _resolve_connection(user_id) -> tuple[Optional[dict], str]:
    """Подключение для выполнения команды: выбор SQL-сессии или дефолт."""
    import sqlweb_service
    sess = sqlweb_service.session_info(user_id)
    if sess is not None:
        return sqlweb_service.resolve_connection(sess, None)
    # без SQL-сессии: подключение по умолчанию или единственное
    try:
        conns = sqlweb_service.client().connections()
    except sqlweb_service.SqlWebError as e:
        return None, f"[ERR] {e}"
    if not conns:
        return None, "[ERR] В Sql-web-client нет ни одного подключения."
    default_id = SETTINGS.sqlweb_default_connection or 0
    if default_id:
        for conn in conns:
            if conn.get("id") == default_id:
                return conn, ""
    if len(conns) == 1:
        return conns[0], ""
    return None, ("Подключений несколько — задайте SQLWEB_DEFAULT_CONNECTION_ID "
                  "в .env (выполнение команд вне режима SQL).")


def _is_script(body: str) -> bool:
    """Тело с несколькими операторами (разделитель «;») -> скрипт."""
    stripped = (body or "").strip().rstrip(";").strip()
    return ";" in stripped


def op_run(user_id, rc_username: str, name: str,
           data: Optional[list]) -> dict:
    """`Команда <имя> [<данные> …]` — выполнить сохранённую команду."""
    ready, msg = _sqlweb_ready()
    if not ready:
        return {"ok": False, "msg": msg}
    cmd = get_command(name)
    if cmd is None:
        return {"ok": False, "msg": f"Команда <{name or '…'}> не найдена. "
                "Список: `список команд` (в режиме SQL — `sql команды`)."}
    ok, why = check_access(user_id, cmd)
    if not ok:
        return {"ok": False, "msg": why}
    sql, err = expand_body(cmd["body"], data)
    if err:
        return {"ok": False, "msg": f"Команда <{cmd['name']}>: {err}"}
    conn, cerr = _resolve_connection(user_id)
    if conn is None:
        return {"ok": False, "msg": cerr}
    conn_id = int(conn["id"])
    if _write_sql(sql):
        # изменяющий сценарий — подтверждение, как у `sql запрос`/`sql скрипт`
        return {"ok": False, "confirm": {
            "kind": "cmd_run",
            "name": cmd["name"],
            "sql": sql,
            "connection_id": conn_id,
            "preview": _run_preview(cmd, sql, conn),
        }}
    return _execute(user_id, cmd, sql, conn)


def _run_preview(cmd: dict, sql: str, conn: dict) -> str:
    label = access_label(cmd["access"], cmd["roles"])
    return (f"Команда <{cmd['name']}> (категория «{cmd['category']}», "
            f"доступ {label}) изменяет данные:\n```sql\n{sql.strip()[:800]}\n```"
            f"\nПодключение «{conn.get('name')}» (ID {conn.get('id')}, "
            f"{conn.get('kind')}).")


def _execute(user_id, cmd: dict, sql: str, conn: dict) -> dict:
    """Выполнить SQL команды (права уже проверены, данные подставлены).

    confirm_no_where=True: изменяющие операторы доходят сюда только после
    явного подтверждения «да» (см. op_run), поэтому повторный вопрос
    сервера об UPDATE/DELETE без WHERE не нужен.
    """
    import sqlweb_service
    from sqlweb_client import SqlWebError
    conn_id = int(conn["id"])
    try:
        if _is_script(sql):
            res = sqlweb_service.client().script(
                conn_id, sql, confirm_no_where=True)
            msg = sqlweb_service.format_script_result(res)
            return {"ok": True, "msg": f"Команда <{cmd['name']}>:\n{msg}"}
        res = sqlweb_service.client().query(
            conn_id, sql, confirm_no_where=True)
        msg = sqlweb_service.format_query_result(res, sql)
        out = {"ok": True,
               "msg": f"Команда <{cmd['name']}>\n{msg}"}
        out.update(sqlweb_service._maybe_query_pdf(res, sql, conn))
        return out
    except SqlWebError as e:
        return {"ok": False, "msg": f"Команда <{cmd['name']}>: [ERR] {e}"}


def op_apply_confirm(user_id, payload: dict) -> dict:
    """Выполнить подтверждённое действие с командой («да» в диалоге).

    kind == 'cmd_run' — выполнить изменяющий сценарий команды;
    kind == 'cmd_save' — сохранить команду (из `sql ai команда` или
    подтверждения перезаписи при `Сценарий … Сохранить команду …`).
    """
    kind = payload.get("kind")
    try:
        if kind == "cmd_run":
            conn = {"id": int(payload.get("connection_id") or 0)}
            import sqlweb_service
            try:
                conn_full = next(
                    (c for c in sqlweb_service.client().connections()
                     if int(c.get("id") or 0) == conn["id"]), conn)
            except Exception:                          # noqa: BLE001
                conn_full = conn
            cmd = {"name": payload.get("name"), "category": "",
                   "access": "", "roles": []}
            return _execute(user_id, cmd, payload.get("sql") or "", conn_full)
        if kind == "cmd_save":
            res = save_command(
                name=str(payload.get("name") or ""),
                body=str(payload.get("body") or ""),
                category=str(payload.get("category") or ""),
                access=str(payload.get("access") or ACCESS_SQL),
                roles=payload.get("roles") or None,
                created_by=str(payload.get("created_by") or ""))
            if res.get("ok") and res.get("cmd"):
                cmd = res["cmd"]
                res["msg"] += _run_hint(cmd["name"], cmd["body"])
            return res
        if kind == "cmd_delete":
            return delete_command(str(payload.get("name") or ""))
        return {"ok": False, "msg": "Неизвестная операция подтверждения."}
    except ConnectionError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    except Exception as e:                             # noqa: BLE001
        log.exception("Команды: подтверждённая операция %s", kind)
        return {"ok": False, "msg": f"[ERR] {type(e).__name__}: {e}"}


def _run_hint(name: str, body: str) -> str:
    """Подсказка выполнения для ответа о сохранении команды."""
    ph = sorted({int(n) for n in PLACEHOLDER_RE.findall(body or "")})
    if ph:
        args = " ".join(f"<{i}>" for i in range(1, max(ph) + 1))
        return (f"\nВыполнение: `Команда <{name}> {args}` "
                "(данные подставляются в {1}, {2}, …).")
    return f"\nВыполнение: `Команда <{name}>`."


def op_save_scenario(user_id, rc_username: str, body: str, name: str,
                     category: str = "", access: str = "",
                     roles: Optional[list] = None) -> dict:
    """`Сценарий <SQL> Сохранить команду <имя> …` — сохранение (SQL-режим).

    Новая команда сохраняется сразу; перезапись существующей — после
    подтверждения (показываем старое тело).
    """
    import sqlweb_service
    sess = sqlweb_service.session_info(user_id)
    if sess is None:
        return {"ok": False, "msg": "Сохранение команд доступно только "
                "в режиме SQL. Вход: `sql вход <логин> <пароль>`."}
    err = validate_name(name)
    if err:
        return {"ok": False, "msg": err}
    body = (body or "").strip()
    if not body:
        return {"ok": False, "msg": "Пустой сценарий — нечего сохранять."}
    access = access or ACCESS_SQL
    if access not in ACCESS_ALL:
        return {"ok": False, "msg": "Неизвестный уровень доступа."}
    if access == ACCESS_ROLES and not roles:
        return {"ok": False, "msg": "Для уровня «Доступ» укажите роли: "
                "`доступ <Доступ:Роль1,Роль2>`."}
    category = (category or "").strip() or DEFAULT_CATEGORY
    existing = get_command(name)
    username = sess.get("username") or rc_username or ""
    if existing is not None:
        old_label = access_label(existing["access"], existing["roles"])
        new_label = access_label(access, roles)
        return {"ok": False, "confirm": {
            "kind": "cmd_save",
            "name": name.strip(),
            "body": body,
            "category": category,
            "access": access,
            "roles": roles or [],
            "created_by": username,
            "preview": (f"Команда <{name}> уже существует — перезаписать?\n"
                        f"Было (категория «{existing['category']}», доступ "
                        f"{old_label}):\n```sql\n"
                        f"{existing['body'].strip()[:600]}\n```\n"
                        f"Станет (категория «{category}», доступ {new_label}):"
                        f"\n```sql\n{body.strip()[:600]}\n```"),
        }}
    res = save_command(name, body, category, access, roles,
                       created_by=username)
    if res.get("ok"):
        res["msg"] += _run_hint(res["cmd"]["name"], res["cmd"]["body"])
        if access in (ACCESS_PUBLIC, ACCESS_HIDDEN, ACCESS_ROLES):
            res["msg"] += " Список команд: `список команд`."
    return res


def op_delete_ask(user_id, name: str) -> dict:
    """`Команда Удалить <имя>` — подтверждение удаления (SQL-режим)."""
    import sqlweb_service
    if sqlweb_service.session_info(user_id) is None:
        return {"ok": False, "msg": "Удаление команд доступно только "
                "в режиме SQL. Вход: `sql вход <логин> <пароль>`."}
    cmd = get_command(name)
    if cmd is None:
        return {"ok": False, "msg": f"Команда <{name or '…'}> не найдена. "
                "Список: `sql команды`."}
    label = access_label(cmd["access"], cmd["roles"])
    return {"ok": False, "confirm": {
        "kind": "cmd_delete",
        "name": cmd["name"],
        "preview": (f"Удалить команду <{cmd['name']}> (категория "
                    f"«{cmd['category']}», доступ {label})?\n```sql\n"
                    f"{cmd['body'].strip()[:600]}\n```"),
    }}


def op_modify(user_id, name: str, category: Optional[str] = None,
              access: Optional[str] = None,
              roles: Optional[list] = None) -> dict:
    """`Команда Изменить <имя> …` — смена категории/доступа (SQL-режим)."""
    import sqlweb_service
    if sqlweb_service.session_info(user_id) is None:
        return {"ok": False, "msg": "Изменение команд доступно только "
                "в режиме SQL. Вход: `sql вход <логин> <пароль>`."}
    if category is None and access is None:
        return {"ok": False, "msg": "Укажите, что изменить: "
                "`Команда Изменить <имя> Категория <кат>` и/или "
                "`Доступ <уровень>`."}
    return update_command(name, category, access, roles)


def op_show(user_id, name: str) -> dict:
    """`Команда Показать <имя>` — тело и параметры команды."""
    cmd = get_command(name)
    if cmd is None:
        return {"ok": False, "msg": f"Команда <{name or '…'}> не найдена. "
                "Список: `список команд` (в режиме SQL — `sql команды`)."}
    ok, why = check_access(user_id, cmd)
    if not ok:
        return {"ok": False, "msg": why}
    label = access_label(cmd["access"], cmd["roles"])
    lines = [
        f"Команда <{cmd['name']}>",
        f"  категория: «{cmd['category']}»",
        f"  доступ: {label}",
        f"  автор: {cmd['created_by'] or '—'}"
        + (f", обновлена {cmd['updated_at'][:19]}" if cmd["updated_at"] else ""),
        f"  выполнение: `Команда <{cmd['name']}>"
        + (" <данные> …` (плейсхолдеры {1}, {2}, …)"
           if PLACEHOLDER_RE.search(cmd["body"]) else "`"),
        "```sql",
        cmd["body"].strip()[:2000],
        "```",
    ]
    return {"ok": True, "msg": "\n".join(lines)}


def op_list(user_id, category: str = "", in_sql_mode: bool = False) -> dict:
    """Список команд (с уровнем доступа) — доступные пользователю.

    В режиме SQL показываются все команды; вне режима — команды уровней
    «Общая»/«Скрытая» и «Доступ» для роли пользователя (уровень SQL не
    показывается — он недоступен без входа).
    """
    try:
        commands = list_commands(category)
    except ConnectionError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    if not commands:
        if category:
            return {"ok": False, "msg": f"В категории «{category}» команд нет. "
                    "Категории: `список категорий`"
                    + (" / `sql категории`" if in_sql_mode else "") + "."}
        return {"ok": False, "msg": "Сохранённых команд пока нет. Сохранение: "
                "`Сценарий <SQL> Сохранить команду <имя>` в режиме SQL."}
    rights = user_access(user_id)
    shown = []
    for cmd in commands:
        if rights["admin"]:
            shown.append(cmd)
            continue
        if cmd["access"] in (ACCESS_PUBLIC, ACCESS_HIDDEN):
            shown.append(cmd)
            continue
        if cmd["access"] == ACCESS_ROLES:
            user_role = (rights.get("role") or "").strip().lower()
            if user_role and any(r.strip().lower() == user_role
                                 for r in cmd["roles"]):
                shown.append(cmd)
    if not shown:
        if category:
            return {"ok": False, "msg": f"В категории «{category}» нет "
                    "команд, доступных вам. Вход: `вход <логин> <пароль>`."}
        return {"ok": False, "msg": "Нет команд, доступных без входа. "
                "Вход: `вход <логин> <пароль>` (или `sql вход` — режим SQL)."}
    title = "Сохранённые команды"
    if category:
        title += f" категории «{category}»"
    return {"ok": True, "msg": format_commands_list(
        shown, title, with_dates=in_sql_mode)}


def op_categories() -> dict:
    """Список категорий с числом команд."""
    try:
        cats = list_categories()
        commands = list_commands()
    except ConnectionError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    if not cats:
        return {"ok": False, "msg": "Категорий пока нет — они создаются при "
                "сохранении команды (по умолчанию «все»)."}
    counts: dict[str, int] = {}
    for cmd in commands:
        counts[cmd["category"]] = counts.get(cmd["category"], 0) + 1
    lines = ["Категории команд:"]
    for c in cats:
        n = counts.get(c, 0)
        lines.append(f"  • «{c}» — команд: {n}")
    lines.append("Список команд категории: `список команд категория <имя>` "
                 "(в режиме SQL — `sql команды категория <имя>`).")
    return {"ok": True, "msg": "\n".join(lines)}


# ============================================================ форматирование
def format_commands_list(commands: list[dict], title: str,
                         with_dates: bool = False) -> str:
    """Таблица команд для чата: имя, категория, доступ, роли."""
    import sqlweb_service
    headers = ["команда", "категория", "доступ", "роли"]
    if with_dates:
        headers.append("обновлена")
    rows = []
    for c in commands:
        row = [
            f"<{c['name']}>",
            c["category"],
            ACCESS_LABELS.get(c["access"], c["access"]),
            ", ".join(c["roles"]) if c["roles"] else "—",
        ]
        if with_dates:
            row.append((c.get("updated_at") or "")[:19])
        rows.append(row)
    block = sqlweb_service._table_block(headers, rows, 30)
    return (f"{title} — {len(commands)}:\n{block}\n"
            "Выполнение: `Команда <имя> [<данные> …]`; показать тело: "
            "`Команда Показать <имя>`.")
