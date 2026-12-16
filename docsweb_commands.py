"""Сохранённые команды режима документации (аналог сценариев SQL-режима).

Команда — именованный шаблон любой команды режима `док …` с позиционными
параметрами, который можно запускать многократно, подставляя значения
из команды запуска:

  док команда создать журнал_программы история 5
  док команда журнал_программы            (без значений)
  док команда журнал_программы 12          (позиционное значение)

Поддерживаются два вида плейсхолдеров:

  $1, $2 … — позиционный параметр (число — порядковый номер);
  $имя     — именованный параметр ($prog, $id, …).

Подстановка выполняется на стороне бота. Значения подставляются как
отдельные токены (не числовой литерал, как в SQL) — это текст команды,
экранирование не нужно; значение в кавычках — всегда строка.

Хранение — JSON-файл (по умолчанию data/docsweb_commands.json рядом с
main.py, настраивается DOCSWEB_COMMANDS_FILE). Файл пишется атомарно
(через tmp + os.replace). Выключатель всего механизма —
DOCSWEB_COMMANDS_ENABLED (проверяет docsweb_service, не модуль).

Безопасность: команду создаёт и запускает только вошедший в режим
документации пользователь; выполняется она через обычный конвейер
режима (опасные операции — с подтверждением «да»/«отмена», как всегда).
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Optional

from config import BASE_DIR, SETTINGS

log = logging.getLogger(__name__)

_NAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_][A-Za-zА-Яа-яЁё0-9_.-]{0,63}$")
_CMD_MAX = 400
# $имя — именованный плейсхолдер; $<число> — позиционный
_PARAM_RE = re.compile(r"\$([A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*|\d+)")


# ----------------------------------------------------------------- хранение
def _store_path() -> Path:
    return Path(SETTINGS.docsweb_commands_file
                or (BASE_DIR / "data" / "docsweb_commands.json"))


def _load() -> dict:
    path = _store_path()
    if not path.is_file():
        return {"version": 1, "commands": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.error("Команды документации: файл %s не читается (%s) — "
                  "начинаю с пустого", path, e)
        return {"version": 1, "commands": {}}
    if not isinstance(data, dict) or not isinstance(data.get("commands"),
                                                    dict):
        return {"version": 1, "commands": {}}
    return data


def _save(store: dict) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="docsweb_commands_", suffix=".json",
                               dir=str(path.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ------------------------------------------------------------ параметры
def extract_params(cmd: str) -> list[dict]:
    """Плейсхолдеры команды в порядке появления.

    $имя -> {"name": "имя"}; $1 -> {"name": "1"} (позиционный; повтор
    того же номера — один параметр). $0 не поддерживается (пустое значение).
    """
    params: list[dict] = []
    seen: set[str] = set()
    for m in _PARAM_RE.finditer(cmd or ""):
        name = m.group(1)
        if name not in seen:
            seen.add(name)
            params.append({"name": name})
    return params


def render_command(cmd: str, values: dict[str, str]) -> tuple[str, list[str]]:
    """Подставить значения в плейсхолдеры.

    values: имя/номер параметра -> значение (строка; уже в виде токена).
    Возвращает (готовая команда, список ошибок). Неизвестный плейсхолдер
    без значения — ошибка (частично подставленная команда не используется).
    """

    def _sub(m: re.Match) -> str:
        name = m.group(1)
        return str(values.get(name, m.group(0)))

    missing = [p["name"] for p in extract_params(cmd)
               if p["name"] not in values]
    if missing:
        return "", [f"не задано значение параметра: ${', $'.join(missing)}"]
    errors: list[str] = []
    out = _PARAM_RE.sub(_sub, cmd or "")
    return out, errors


def parse_args(body: str, params: list[dict]) -> tuple[dict[str, str], list[str]]:
    """Значения из команды запуска -> dict для render_command.

    Формат: значения по порядку появления параметров; именованные
    ``имя=значение`` тоже поддерживаются. Значения можно брать в кавычки
    (тогда это всегда строка, включая числа).
    """
    tokens: list[str] = []
    for m in re.finditer(r'"([^"]*)"|\'([^\']*)\'|([^\s;]+)', body or ""):
        val = m.group(1) if m.group(1) is not None else (
            m.group(2) if m.group(2) is not None else m.group(3))
        tokens.append(val)

    values: dict[str, str] = {}
    errors: list[str] = []
    positional = [p["name"] for p in params]
    param_names = set(positional)
    used: set[str] = set()
    pos_idx = 0
    for tok in tokens:
        # именованное значение «имя=значение»: принимается, только если
        # такое имя есть среди параметров команды
        m = re.match(r"^([A-Za-zА-Яа-яЁё0-9_]+)=(.*)$", tok)
        if m and m.group(1) in param_names and m.group(1) not in used:
            values[m.group(1)] = m.group(2)
            used.add(m.group(1))
            continue
        while pos_idx < len(positional) and positional[pos_idx] in used:
            pos_idx += 1
        if pos_idx >= len(positional):
            errors.append(f"лишнее значение «{tok}» (параметров больше нет)")
            continue
        name = positional[pos_idx]
        values[name] = tok
        used.add(name)
        pos_idx += 1
    for p in params:
        if p["name"] not in values:
            errors.append(f"не задано значение параметра ${p['name']}")
    return values, errors


# ---------------------------------------------------------------- операции
def validate_name(name: str) -> Optional[str]:
    if not name or not _NAME_RE.match(name):
        return (f"Некорректное имя команды «{name}»: буквы/цифры/._-, "
                "до 64 символов, не с точки/дефиса.")
    return None


def validate_command(cmd: str) -> Optional[str]:
    cmd = (cmd or "").strip()
    if not cmd:
        return "Пустая команда — нечего сохранять."
    if len(cmd) > _CMD_MAX:
        return f"Команда слишком длинная ({len(cmd)} > {_CMD_MAX} символов)."
    # сохраняется ТЕЛО команды без префикса «док» — проверим, что оно
    # не начинается с самого префикса (иначе двойной префикс при запуске)
    if re.match(r"^(?:док|docs?)\s", cmd, re.I):
        return ("Сохраняется тело команды без префикса «док»: например "
                "«история 5», не «док история 5».")
    return None


def list_commands() -> list[dict]:
    return sorted(_load()["commands"].values(),
                  key=lambda c: str(c.get("name") or ""))


def get(name: str) -> Optional[dict]:
    return _load()["commands"].get((name or "").strip())


def find(name: str) -> tuple[Optional[dict], list[dict]]:
    """Точное совпадение или единственный префикс.

    Возвращает (команда, кандидаты): найдена — (cmd, []); ничего —
    (None, []); неоднозначно — (None, [кандидаты]).
    """
    name = (name or "").strip()
    exact = get(name)
    if exact:
        return exact, []
    low = name.lower()
    cands = [c for c in list_commands()
             if str(c.get("name") or "").lower().startswith(low)] if low else []
    if len(cands) == 1:
        return cands[0], []
    return None, cands


def create(name: str, command: str, description: str = "",
           created_by: str = "") -> dict:
    """Создать/перезаписать команду. Возвращает {'ok', 'msg', 'command'}."""
    err = validate_name(name)
    if err:
        return {"ok": False, "msg": err}
    err = validate_command(command)
    if err:
        return {"ok": False, "msg": err}
    clean = command.strip()
    params = extract_params(clean)
    store = _load()
    existed = store["commands"].get(name)
    item = {
        "name": name,
        "command": clean,
        "params": params,
        "description": (description or "").strip()[:300],
        "created_by": (created_by or "").strip()[:64],
        "created_at": (existed or {}).get("created_at")
                      or time.strftime("%Y-%m-%d %H:%M:%S"),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "uses": int((existed or {}).get("uses") or 0),
    }
    store["commands"][name] = item
    _save(store)
    log.info("Команда документации %s сохранена (%d параметров)",
             name, len(params))
    return {"ok": True, "command": item,
            "msg": ("Команда перезаписана" if existed
                    else "Команда сохранена") + f": `{name}`"
            + (f" (параметры: {', '.join('$' + p['name'] for p in params)})"
               if params else "")}


def delete(name: str) -> dict:
    store = _load()
    cmd, cands = find(name)
    if cmd is None:
        return {"ok": False, "msg": _not_found(name, cands)}
    del store["commands"][cmd["name"]]
    _save(store)
    log.info("Команда документации %s удалена", cmd["name"])
    return {"ok": True, "msg": f"Команда `{cmd['name']}` удалена."}


def mark_used(name: str) -> None:
    try:
        store = _load()
        cmd = store["commands"].get(name)
        if cmd is not None:
            cmd["uses"] = int(cmd.get("uses") or 0) + 1
            _save(store)
    except Exception:                              # noqa: BLE001
        log.debug("Счётчик запусков команды %s не обновлён", name,
                  exc_info=True)


def _not_found(name: str, cands: list[dict]) -> str:
    msg = f"Команда «{name}» не найдена."
    if cands:
        msg += (" Похожие: "
                + ", ".join(f"`{c['name']}`" for c in cands[:10]) + ".")
    msg += " Список: `док команды`."
    return msg
