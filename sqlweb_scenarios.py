"""Сценарии SQL-режима: именованные SQL-шаблоны с параметрами.

Сценарий — сохранённый SQL-оператор с плейсхолдерами, который можно
запускать многократно, подставляя значения из команды:

  sql сценарий создать psidata_msk SELECT Measure_ID, N, F, R, C0, C1,
      Fmax, Fmin FROM psidata WHERE msk = :msk LIMIT 200
  sql сценарий psidata_msk 26-6537

Поддерживаются два вида плейсхолдеров (смешивать можно, но не нужно):

  :имя   — именованный параметр (WHERE msk = :msk);
  ?      — позиционный параметр, получает имя p1, p2, ... по порядку.

Подстановка выполняется на стороне бота (REST API Sql-web-client принимает
только готовый SQL), значения экранируются: числа проходят только по строгой
маске, строки обёрнуты в одинарные кавычки с удвоением кавычек и
экранированием обратных слэшей (диалект MySQL).

Хранение — JSON-файл (по умолчанию data/sqlweb_scenarios.json рядом с
main.py, настраивается SQLWEB_SCENARIOS_FILE). Файл пишется атомарно
(через tmp + os.replace). Выключатель всего механизма —
SQLWEB_SCENARIOS_ENABLED (проверяет sqlweb_service, не модуль).

Безопасность: сценарий создаёт и запускает только вошедший в SQL-режим
пользователь; сценарий с изменяющим SQL оператором выполняется через
обычный конвейер op_query с подтверждением «да»/«отмена».
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Optional, Union

from config import BASE_DIR, SETTINGS

log = logging.getLogger(__name__)

_NAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_][A-Za-zА-Яа-яЁё0-9_.-]{0,63}$")
_INT_RE = re.compile(r"^[+-]?\d{1,19}$")
_FLOAT_RE = re.compile(r"^[+-]?\d{0,10}\.\d+$|^[+-]?\d+\.\d{0,10}$"
                       r"|^[+-]?\d+(\.\d+)?[eE][+-]?\d{1,3}$")
_SQL_MAX = 4000
_WHERE_MAX = 1000


# ----------------------------------------------------------------- хранение
def _store_path() -> Path:
    return Path(SETTINGS.sqlweb_scenarios_file
                or (BASE_DIR / "data" / "sqlweb_scenarios.json"))


def _load() -> dict:
    path = _store_path()
    if not path.is_file():
        return {"version": 1, "scenarios": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.error("Сценарии: файл %s не читается (%s) — начинаю с пустого",
                  path, e)
        return {"version": 1, "scenarios": {}}
    if not isinstance(data, dict) or not isinstance(data.get("scenarios"),
                                                    dict):
        return {"version": 1, "scenarios": {}}
    return data


def _save(store: dict) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="scenarios_", suffix=".json",
                               dir=str(path.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ------------------------------------------------------------ параметры SQL
def extract_params(sql: str) -> list[dict]:
    """Плейсхолдеры SQL в порядке появления (без строковых литералов).

    :имя -> {"name": "имя"}; ? -> {"name": "p1"} (p2, p3, ...).
    Повторённое :имя даёт одну запись. Внутренности '…', "…", `…`
    не сканируются.
    """
    params: list[dict] = []
    seen: set[str] = set()
    quote = None
    i = 0
    pos = 0
    n = len(sql or "")
    while i < n:
        c = sql[i]
        if quote:
            if c == "\\" and quote == "'":
                i += 2                      # экранированный символ
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in ("'", '"', "`"):
            quote = c
            i += 1
            continue
        if c == ":" and i + 1 < n and (sql[i + 1].isalpha()
                                       or sql[i + 1] == "_"):
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            name = sql[i + 1:j]
            if name not in seen:
                seen.add(name)
                params.append({"name": name})
            i = j
            continue
        if c == "?":
            pos += 1
            params.append({"name": f"p{pos}"})
            i += 1
            continue
        i += 1
    return params


def _sql_string(value: str) -> str:
    """Строка -> SQL-литерал (кавычки удваиваются, слэши экранируются)."""
    v = value.replace("\\", "\\\\").replace("'", "''")
    v = " ".join(v.split())
    return f"'{v}'"


def sql_literal(value: Union[str, int, float], quoted: bool = False) -> str:
    """Значение из команды -> безопасный SQL-литерал.

    quoted=True — значение было в кавычках в команде, это всегда строка.
    Без кавычек распознаются NULL/ПУСТО, true/false/да/нет, целые и
    дробные числа; всё остальное — строка.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    s = str(value).strip()
    if not quoted:
        low = s.lower()
        if low in ("null", "none", "пусто", ""):
            return "NULL"
        if low in ("true", "истина", "да"):
            return "1"
        if low in ("false", "ложь", "нет"):
            return "0"
        if _INT_RE.match(s) or _FLOAT_RE.match(s):
            return s
    return _sql_string(s)


def render_sql(sql: str, values: dict) -> tuple[str, list[str]]:
    """Подставить значения в плейсхолдеры.

    values: имя параметра -> {"value": str|int|float, "quoted": bool}.
    Возвращает (готовый SQL, список ошибок). Ошибки — про отсутствующие
    значения; частично подставленный SQL при ошибках не используется.
    """
    errors: list[str] = []
    missing = [p["name"] for p in extract_params(sql)
               if p["name"] not in values]
    if missing:
        return "", [f"не задано значение параметра: {', '.join(missing)}"]

    out: list[str] = []
    quote = None
    i = 0
    pos = 0
    n = len(sql)
    while i < n:
        c = sql[i]
        if quote:
            out.append(c)
            if c == "\\" and quote == "'":
                if i + 1 < n:
                    out.append(sql[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in ("'", '"', "`"):
            quote = c
            out.append(c)
            i += 1
            continue
        if c == ":" and i + 1 < n and (sql[i + 1].isalpha()
                                       or sql[i + 1] == "_"):
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            name = sql[i + 1:j]
            out.append(sql_literal(values[name]["value"],
                                   values[name].get("quoted", False)))
            i = j
            continue
        if c == "?":
            pos += 1
            item = values.get(f"p{pos}")
            if item is None:
                errors.append(f"не задано значение параметра p{pos}")
                i += 1
                continue
            out.append(sql_literal(item["value"],
                                   item.get("quoted", False)))
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out), errors


def parse_args(body: str, params: list[dict]) -> tuple[dict, list[str]]:
    """Значения из команды -> dict для render_sql + список ошибок.

    Формат: `имя=значение` (именованные), позиционные значения по порядку
    появления параметров; значения можно брать в кавычки (тогда это всегда
    строка, включая числа и слово NULL).
    """
    tokens: list[tuple[str, bool]] = []
    for m in re.finditer(r'"([^"]*)"|\'([^\']*)\'|([^\s;,]+)', body or ""):
        if m.group(1) is not None:
            tokens.append((m.group(1), True))
        elif m.group(2) is not None:
            tokens.append((m.group(2), True))
        else:
            tokens.append((m.group(3), False))

    values: dict = {}
    errors: list[str] = []
    positional = [p["name"] for p in params]
    used: set[str] = set()
    pos_idx = 0
    pending_pos: Optional[str] = None   # имя параметра, ждущее продолжения
    for raw, quoted in tokens:
        if not quoted and "=" in raw and pending_pos is None:
            key, _, val = raw.partition("=")
            key = key.strip().strip("`\"'")
            if not key:
                errors.append(f"пустое имя параметра в «{raw}»")
                continue
            v, q = val, False
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                v, q = val[1:-1], True
            values[key] = {"value": v, "quoted": q}
            used.add(key.lower())
            continue
        if pending_pos is not None:
            # продолжение позиционного значения с пробелами
            prev = values[pending_pos]
            prev["value"] = f"{prev['value']} {raw}"
            continue
        # позиционное значение — первый незаполненный параметр по порядку
        while pos_idx < len(positional) and positional[pos_idx] in used:
            pos_idx += 1
        if pos_idx >= len(positional):
            errors.append(f"лишнее значение «{raw}» (параметров больше нет)")
            continue
        name = positional[pos_idx]
        values[name] = {"value": raw, "quoted": quoted}
        used.add(name.lower())
        pos_idx += 1
        if not quoted:
            # значение без кавычек может продолжаться на следующем токене
            # (пробел внутри значения) — но только если следующий токен
            # не имя=значение и параметры ещё не кончились
            pending_pos = name
    for p in params:
        if p["name"] not in values:
            errors.append(f"не задано значение параметра {p['name']}")
    return values, errors


# ---------------------------------------------------------------- операции
def validate_name(name: str) -> Optional[str]:
    if not name or not _NAME_RE.match(name):
        return (f"Некорректное имя сценария «{name}»: буквы/цифры/._-, "
                "до 64 символов, не с точки/дефиса.")
    return None


def validate_sql(sql: str) -> Optional[str]:
    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        return "Пустой SQL — нечего сохранять."
    if len(sql) > _SQL_MAX:
        return f"SQL слишком длинный ({len(sql)} > {_SQL_MAX} символов)."
    if ";" in sql:
        return ("В сценарии — один оператор (без «;»). Пакеты сохраняйте "
                "как отдельные сценарии или запускайте `sql скрипт`.")
    return None


def list_scenarios() -> list[dict]:
    return sorted(_load()["scenarios"].values(),
                  key=lambda s: str(s.get("name") or ""))


def get(name: str) -> Optional[dict]:
    return _load()["scenarios"].get((name or "").strip())


def find(name: str) -> tuple[Optional[dict], list[dict]]:
    """Точное совпадение или единственный префикс.

    Возвращает (сценарий, кандидаты): сценарий найден — (sc, []);
    ничего — (None, []); неоднозначно — (None, [кандидаты]).
    """
    name = (name or "").strip()
    exact = get(name)
    if exact:
        return exact, []
    low = name.lower()
    cands = [s for s in list_scenarios()
             if str(s.get("name") or "").lower().startswith(low)] if low else []
    if len(cands) == 1:
        return cands[0], []
    return None, cands


def create(name: str, sql: str, description: str = "",
           database: str = "", created_by: str = "") -> dict:
    """Создать/перезаписать сценарий. Возвращает {'ok', 'msg', 'scenario'}."""
    err = validate_name(name)
    if err:
        return {"ok": False, "msg": err}
    err = validate_sql(sql)
    if err:
        return {"ok": False, "msg": err}
    clean = sql.strip().rstrip(";").strip()
    params = extract_params(clean)
    store = _load()
    existed = store["scenarios"].get(name)
    sc = {
        "name": name,
        "sql": clean,
        "params": params,
        "description": (description or "").strip()[:300],
        "database": (database or "").strip()[:64],
        "created_by": (created_by or "").strip()[:64],
        "created_at": (existed or {}).get("created_at")
                      or time.strftime("%Y-%m-%d %H:%M:%S"),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "uses": int((existed or {}).get("uses") or 0),
    }
    store["scenarios"][name] = sc
    _save(store)
    log.info("Сценарий %s сохранён (%d параметров)", name, len(params))
    return {"ok": True, "scenario": sc,
            "msg": (f"Сценарий перезаписан" if existed
                    else f"Сценарий сохранён") + f": `{name}`"
            + (f" (параметры: {', '.join(p['name'] for p in params)})"
               if params else "")}


def delete(name: str) -> dict:
    store = _load()
    sc, cands = find(name)
    if sc is None:
        return {"ok": False, "msg": _not_found(name, cands)}
    del store["scenarios"][sc["name"]]
    _save(store)
    log.info("Сценарий %s удалён", sc["name"])
    return {"ok": True, "msg": f"Сценарий `{sc['name']}` удалён."}


def mark_used(name: str) -> None:
    try:
        store = _load()
        sc = store["scenarios"].get(name)
        if sc is not None:
            sc["uses"] = int(sc.get("uses") or 0) + 1
            _save(store)
    except Exception:                              # noqa: BLE001
        log.debug("Счётчик запусков сценария %s не обновлён", name,
                  exc_info=True)


def _not_found(name: str, cands: list[dict]) -> str:
    msg = f"Сценарий «{name}» не найден."
    if cands:
        msg += (" Похожие: "
                + ", ".join(f"`{c['name']}`" for c in cands[:10]) + ".")
    msg += " Список: `sql сценарии`."
    return msg


# ----------------------------------------------------- валидация WHERE/имён
_IDENT_RE = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_$][A-Za-zА-Яа-яЁё0-9_$.`,-]*$",
                       re.UNICODE)


def validate_identifier(value: str, what: str) -> Optional[str]:
    """Имя таблицы/колонки: без кавычек-строк, ; и прочего мусора."""
    v = (value or "").strip().strip("`\"")
    if not v:
        return f"Не указано: {what}."
    for part in v.split("."):
        if not _IDENT_RE.match(part):
            return (f"Некорректное имя {what} «{value}» "
                    "(допустимы буквы, цифры, _, ., -).")
    return None


def validate_where(where: str) -> Optional[str]:
    """WHERE-условие из команды: без ; и комментариев (остальное — как есть,
    режим только для администраторов, SELECT собирает сам бот)."""
    w = (where or "").strip()
    if not w:
        return None
    if len(w) > _WHERE_MAX:
        return f"Условие слишком длинное ({len(w)} > {_WHERE_MAX})."
    low = w.lower()
    if ";" in w or "--" in w or "/*" in w or "*/" in w:
        return ("В условии не допускаются «;» и комментарии "
                "(-- и /* */).")
    if re.search(r"\b(drop|truncate|alter|create|insert|update|delete)\b",
                 low):
        return "Условие не должно содержать изменяющих операторов."
    return None
