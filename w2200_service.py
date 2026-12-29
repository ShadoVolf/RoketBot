"""Состояние установок W2200 (ПСИ) и скриншоты экранов — только чтение.

Источник — таблицы сервера Main (заполняет клиент JavaSync_New, цикл
ScreenShotSync, см. W2200Status.java и w2200Data.jsp на сервере Main):

  * ``w2200_status`` — журнал состояния камер установки, по строке на
    камеру: Program_ID, IP, Camera, Status (RUN/STOP), Set/Actual,
    SetTemp/ActualTemp, Alarm (OK/WARNING/ERROR), DateTime (время клиента),
    ServerTime (время записи на сервере);
  * ``w2200_last_screen`` — ПОСЛЕДНИЙ актуальный скриншот экрана каждой
    установки: PRIMARY KEY ``Program_ID`` (одна строка на установку,
    сервер Main переписывает её при каждом новом скрине), сам PNG — прямо
    в колонке ``ScreenShot`` (MEDIUMBLOB), рядом FileName/Size/DateTime/
    ServerTime. Картинка читается ИЗ MySQL — бот НЕ ходит на серверы
    приложений (ни /W2200_screens/<имя>.png, ни w2200Shot.jsp), вход и
    пароль не нужны вовсе;
  * ``Program_Options_ID`` — справочник установок (ID = Program_ID,
    Serial = серийный номер, IP, Machine_Type, Date_Registration);
  * ``machines`` — справочник машин (ID -> Type, читаемое имя установки).

Команды бота читают таблицы напрямую из MySQL (как w2200Data.jsp) и
работают БЕЗ пароля в чате. Прежний журнал ``w2200_screens`` (метаданные,
PNG на диске серверов) ботом больше не читается — таблица
``w2200_last_screen`` заменила его целиком: «последний скрин» установки
всегда лежит в ней.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Optional

import db
from config import SETTINGS

log = logging.getLogger(__name__)

# безопасное имя файла для отправки в чат (буквы/цифры/._-; против «..»
# и служебных символов в FileName из БД)
_SAFE_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# маркер PNG-файла (первые 8 байт; ScreenShot может быть NULL/мусором)
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _table_error_hint(e: Exception) -> dict:
    """Ошибка БД -> ответ с подсказкой про миграцию (как w2200Data.jsp).

    Таблиц на стенде может не быть — сервер Main создаёт w2200_status
    скриптом sql/2026-12-21_w2200_status_screens.sql, w2200_last_screen —
    CREATE TABLE с PRIMARY KEY (Program_ID) и ScreenShot MEDIUMBLOB.
    """
    msg = str(e)
    hint = None
    if "doesn't exist" in msg.lower():
        hint = ("Таблицы w2200_status/w2200_last_screen не созданы на "
                "сервере Main: w2200_status — скрипт "
                "sql/2026-12-21_w2200_status_screens.sql, "
                "w2200_last_screen — CREATE TABLE (`Program_ID` VARCHAR(20) "
                "PRIMARY KEY, `ScreenShot` MEDIUMBLOB, `FileName`, `Size`, "
                "`Serial`, `IP`, `DateTime`, `ServerTime`)")
    return {"error": f"Ошибка БД: {e}", "hint": hint}


# --------------------------------------------------------------- справочники
def _load_installations() -> list[dict]:
    """Установки из Program_Options_ID (Serial='User' — учётки, не берём)."""
    rows = db.fetchall(
        f"SELECT `ID`, `Type`, `IP`, `Serial`, `Machine_Type`, "
        f"`Date_Registration` FROM `{SETTINGS.program_options_table}`")
    out = []
    for r in rows:
        serial = str(r.get("Serial") or "").strip()
        if not serial or serial.lower() == "user":
            continue
        out.append({
            "id": str(r.get("ID") or "").strip(),
            "type": str(r.get("Type") or "").strip(),
            "ip": str(r.get("IP") or "").strip(),
            "serial": serial,
            "machine_type": str(r.get("Machine_Type") or "").strip(),
            "date_registration": str(r.get("Date_Registration") or "").strip(),
        })
    return out


def _load_machines() -> dict:
    """machines: ID -> Type (читаемое имя установки, как psiInstallationsData)."""
    try:
        rows = db.fetchall(
            f"SELECT `ID`, `Type` FROM `{SETTINGS.machines_table}`")
        return {str(r.get("ID") or "").strip(): str(r.get("Type") or "").strip()
                for r in rows}
    except Exception as e:                      # noqa: BLE001
        log.debug("Справочник machines недоступен: %s", e)
        return {}


# ------------------------------------------------------------- состояние
def _parse_dt(s: str) -> Optional[datetime]:
    """'yyyy-MM-dd HH:mm:ss' -> datetime (None — не разбирается)."""
    s = str(s or "").strip()
    if len(s) >= 19:
        try:
            return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return None


def _num(value) -> Optional[float]:
    return db.to_num(value)


def _fmt_num(value) -> str:
    x = _num(value)
    if x is None:
        return "—"
    if float(x).is_integer():
        return str(int(x))
    return f"{x:g}"


def status_all() -> dict:
    """Последняя запись каждой камеры каждой установки из w2200_status.

    Как chamberStatus в w2200Data.jsp: читаем последние w2200_status_limit
    строк по ID DESC, для пары (Program_ID, Camera) берём первую попавшуюся
    (она и есть последняя). Свежесть — записи не старше
    SETTINGS.w2200_fresh_minutes (ServerTime приоритетнее DateTime).
    """
    try:
        rows = db.fetchall(
            f"SELECT `ID`, `Program_ID`, `IP`, `Camera`, `Status`, `Set`, "
            f"`Actual`, `SetTemp`, `ActualTemp`, `Alarm`, `DateTime`, "
            f"`ServerTime` FROM `{SETTINGS.w2200_status_table}` "
            f"ORDER BY `ID` DESC LIMIT {int(SETTINGS.w2200_status_limit)}")
    except Exception as e:                      # noqa: BLE001
        return _table_error_hint(e)

    status_map: dict[str, dict[str, dict]] = {}   # Program_ID -> Camera -> row
    install_ip: dict[str, str] = {}
    for r in rows:
        pid = str(r.get("Program_ID") or "").strip()
        cam = str(r.get("Camera") or "").strip()
        if not pid or not cam:
            continue
        per_install = status_map.setdefault(pid, {})
        if cam not in per_install:                 # уже есть — строка старее
            per_install[cam] = dict(r)
        install_ip.setdefault(pid, str(r.get("IP") or "").strip())

    try:
        installations = _load_installations()
        machines = _load_machines()
    except Exception as e:                      # noqa: BLE001
        return _table_error_hint(e)

    by_id = {i["id"]: i for i in installations}
    out = []
    now = datetime.now()
    fresh_edge = timedelta(minutes=SETTINGS.w2200_fresh_minutes)
    for pid, cams in sorted(status_map.items(),
                            key=lambda kv: (by_id.get(kv[0], {}).get("serial")
                                            or kv[0], kv[0])):
        inst = by_id.get(pid)
        cameras = []
        for cam in sorted(cams, key=_cam_sort_key):
            r = cams[cam]
            when = _parse_dt(r.get("ServerTime")) or _parse_dt(r.get("DateTime"))
            fresh = when is not None and (now - when) <= fresh_edge
            set_t, act_t = _num(r.get("SetTemp")), _num(r.get("ActualTemp"))
            diff = (abs(set_t - act_t)
                    if set_t is not None and act_t is not None else None)
            cameras.append({
                "camera": cam,
                "status": str(r.get("Status") or "").strip().upper(),
                "set": str(r.get("Set") or "").strip(),
                "actual": str(r.get("Actual") or "").strip(),
                "set_temp": set_t,
                "actual_temp": act_t,
                "diff_temp": diff,
                "alarm": str(r.get("Alarm") or "").strip().upper(),
                "when": when,
                "fresh": fresh,
            })
        out.append({
            "id": pid,
            "ip": inst["ip"] if inst else install_ip.get(pid, ""),
            "serial": inst["serial"] if inst else "",
            "machine": machines.get(inst["machine_type"]) if inst
            else "",
            "cameras": cameras,
        })
    return {"installations": out, "count": len(out)}


def _cam_sort_key(cam_no: str):
    try:
        return (0, int(float(cam_no)))
    except (TypeError, ValueError):
        return (1, 0)


def _match_installations(installs: list[dict], target: str) -> list[dict]:
    """Установки, подходящие под запрос: серийный, Program_ID или IP."""
    t = str(target or "").strip()
    return [i for i in installs
            if t == i["serial"] or t == i["id"] or t == i["ip"]]


def status_for(query: str) -> dict:
    """Состояние ОДНОЙ установки (серийный номер, Program_ID или IP)."""
    res = status_all()
    if res.get("error"):
        return res
    target = str(query or "").strip()
    if not target:
        return {"error": "Не указан номер установки"}
    matches = _match_installations(res["installations"], target)
    if not matches:
        return _not_found(target)
    if len(matches) > 1:
        return {"error": f"Номеру {target!r} соответствует несколько "
                          "установок", "candidates": _describe(matches)}
    return {"installation": matches[0], "count": 1}


def _not_found(target: str) -> dict:
    """Установка не найдена: полный список установок с данными W2200."""
    try:
        res = status_all()
    except Exception:                             # noqa: BLE001
        res = {}
    if res.get("error"):
        return {"error": f"Установка {target!r} не найдена"}
    cands = _describe(res.get("installations") or [])
    out = {"error": f"Установка {target!r} не найдена "
                    "(это серийный номер, ID или IP из Program_Options_ID)",
            "candidates": cands,
            "hint": ("Данные W2200 есть у установок: "
                     + (", ".join(cands) if cands else "нет"))}
    return out


def _describe(installs: list[dict]) -> list[str]:
    return [f"{i['serial']} (ID {i['id']})" for i in installs]


# --------------------------------------------------------------- скриншоты
def screens_last() -> dict:
    """Последний скриншот КАЖДОЙ установки из w2200_last_screen.

    Таблица — сама и есть «последний скрин» (PRIMARY KEY Program_ID,
    сервер Main переписывает строку при каждом новом скрине), поэтому
    читаются ВСЕ строки БЕЗ колонки ScreenShot (MEDIUMBLOB не тянем
    списком) и сортируются по времени свежести (ServerTime/DateTime).
    """
    try:
        rows = db.fetchall(
            f"SELECT `Program_ID`, `Serial`, `IP`, `FileName`, `Size`, "
            f"`DateTime`, `ServerTime` FROM "
            f"`{SETTINGS.w2200_last_screen_table}`")
    except Exception as e:                      # noqa: BLE001
        return _table_error_hint(e)
    try:
        installations = _load_installations()
        machines = _load_machines()
    except Exception as e:                      # noqa: BLE001
        return _table_error_hint(e)
    by_id = {i["id"]: i for i in installations}

    out = []
    for r in rows:
        pid = str(r.get("Program_ID") or "").strip()
        if not pid:
            continue
        inst = by_id.get(pid)
        when = _parse_dt(r.get("ServerTime")) or _parse_dt(r.get("DateTime"))
        out.append({
            "program_id": pid,
            "ip": str(r.get("IP") or "").strip(),
            "serial": inst["serial"] if inst
            else str(r.get("Serial") or "").strip(),
            "machine": machines.get(inst["machine_type"]) if inst else "",
            "file_name": str(r.get("FileName") or "").strip(),
            "size": _num(r.get("Size")),
            "when": when,
        })
    # свежие сверху; без времени — в конец (по Program_ID для порядка)
    out.sort(key=lambda s: (s["when"] is None, -(s["when"].timestamp()
                        if s["when"] else 0), s["program_id"]))
    return {"screens": out, "count": len(out)}


def screen_for(query: str) -> dict:
    """ПОСЛЕДНИЙ скриншот ОДНОЙ установки: строка w2200_last_screen
    С бинарником ScreenShot (PNG) — всё для «скрин <№>»."""
    target = str(query or "").strip()
    if not target:
        return {"error": "Не указан номер установки "
                         "(например: `скрин 76648`)"}
    # установка по Serial/Program_ID/IP
    try:
        installations = _load_installations()
    except Exception as e:                      # noqa: BLE001
        return _table_error_hint(e)
    matches = _match_installations(installations, target)
    if not matches:
        matches = [i for i in installations
                   if target.lower() in i["serial"].lower()]
    if not matches:
        return _not_found(target)
    if len(matches) > 1:
        return {"error": f"Номеру {target!r} соответствует несколько "
                          "установок", "candidates": _describe(matches)}
    inst = matches[0]
    # строка последнего скрина установки — С картинкой (ScreenShot)
    try:
        rows = db.fetchall(
            f"SELECT `Program_ID`, `Serial`, `IP`, `FileName`, `Size`, "
            f"`ScreenShot`, `DateTime`, `ServerTime` FROM "
            f"`{SETTINGS.w2200_last_screen_table}` "
            f"WHERE `Program_ID` = :pid LIMIT 1",
            {"pid": inst["id"]})
        machines = _load_machines()
    except Exception as e:                      # noqa: BLE001
        return _table_error_hint(e)
    if not rows:
        return {"error": f"У установки {inst['serial']} (ID {inst['id']}) "
                         "нет скриншота в w2200_last_screen (установка ещё "
                         "не присылала скрины)"}
    r = rows[0]
    png = _blob_bytes(r.get("ScreenShot"))
    when = _parse_dt(r.get("ServerTime")) or _parse_dt(r.get("DateTime"))
    return {"installation": inst, "screen": {
        "program_id": str(r.get("Program_ID") or "").strip() or inst["id"],
        "ip": str(r.get("IP") or "").strip() or inst["ip"],
        "serial": inst["serial"],
        "machine": machines.get(inst["machine_type"]),
        "file_name": str(r.get("FileName") or "").strip(),
        "size": _num(r.get("Size")) or (len(png) if png else None),
        "when": when,
        "png": png,
    }}


def _blob_bytes(value) -> Optional[bytes]:
    """ScreenShot (MEDIUMBLOB) -> bytes: None/пусто -> None.

    Драйверы MySQL отдают bytes; на случай memoryview/bytearray —
    приведение к bytes.
    """
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
    else:                                       # экзотика (строка?)
        data = str(value).encode("utf-8", "replace")
    return data or None


def screenshot_file_name(serial: str, program_id: str,
                         file_name: str) -> str:
    """Имя PNG-файла для отправки в чат: FileName из w2200_last_screen
    (только безопасные символы), иначе w2200_<серийный|Program_ID>.png."""
    name = str(file_name or "").strip()
    if name and _SAFE_FILE_NAME.match(name):
        return name
    clean = re.sub(r"[^0-9A-Za-z_-]", "",
                   str(serial or "")) or str(program_id or "") or "inst"
    return f"w2200_{clean}.png"


def is_png(data: Optional[bytes]) -> bool:
    """ScreenShot из БД — действительно PNG? (первые 8 байт)."""
    return bool(data) and data[:8] == _PNG_MAGIC


# ----------------------------------------------------------- форматирование
def _fmt_when(when: Optional[datetime]) -> str:
    if when is None:
        return "—"
    return when.strftime("%d.%m.%Y %H:%M")


def _fmt_size(size: Optional[float]) -> str:
    if size is None or size <= 0:
        return "—"
    v = float(size)
    for u in ("Б", "КБ", "МБ", "ГБ"):
        if v < 1024 or u == "ГБ":
            return (f"{int(v)} {u}" if v >= 10 or u == "Б"
                    else f"{v:.1f} {u}")
        v /= 1024.0
    return f"{v:.1f} Б"


_STATUS_RU = {"RUN": "Работаем", "STOP": "Стоим"}


def format_status(res: dict, one: bool = False) -> str:
    """Таблица состояния установок для чата (w2200_status)."""
    if res.get("error"):
        return format_error(res)
    installs = [res["installation"]] if one else res.get("installations") or []
    if not installs:
        return ("Записей в w2200_status нет — установки ещё не присылали "
                "состояние (цикл ScreenShotSync клиента JavaSync_New).")
    lines = []
    if one:
        i = installs[0]
        head = f"🖥 *Установка {i['serial'] or i['id']}*"
        parts = []
        if i.get("id"):
            parts.append(f"ID {i['id']}")
        if i.get("ip"):
            parts.append(f"IP {i['ip']}")
        if i.get("machine"):
            parts.append(i["machine"])
        lines.append(head + (f" ({' · '.join(parts)})" if parts else "")
                     + " — состояние камер")
    else:
        lines.append(f"🖥 *Состояние установок W2200 (ПСИ)* — {res['count']} шт.")
        lines.append(f"Свежесть: записи не старше "
                     f"{int(SETTINGS.w2200_fresh_minutes)} мин")
    for i in installs:
        if not one:
            head = f"*Установка {i['serial'] or i['id']}" \
                   + (f" (ID {i['id']})" if i.get("id") else "") + "*"
            parts = []
            if i.get("ip"):
                parts.append(f"IP {i['ip']}")
            if i.get("machine"):
                parts.append(i["machine"])
            lines.append("")
            lines.append(head + (f" ({' · '.join(parts)})" if parts else ""))
        rows = []
        for c in i["cameras"]:
            status = _STATUS_RU.get(c["status"], c["status"] or "—")
            if not c["fresh"]:
                status += " (устарело)"
            diff = "—" if c["diff_temp"] is None else f"{c['diff_temp']:g}"
            alarm = c["alarm"] or "OK"
            rows.append([
                f"Кам. {c['camera']}",
                status,
                c["set"] or "—",
                c["actual"] or "—",
                f"{_fmt_num(c['set_temp'])}/{_fmt_num(c['actual_temp'])}",
                diff,
                alarm,
                _fmt_when(c["when"]),
            ])
        from spec_service import _aligned_table
        lines.append("```")
        lines.append(_aligned_table(
            ["Камера", "Статус", "Set", "Actual", "T set/факт, °C",
             "Δ, °C", "Сигнал", "Обновлено"],
            rows))
        lines.append("```")
    return "\n".join(lines)


def format_screens_list(res: dict) -> str:
    """Список последних скриншотов всех установок (для «скрины»)."""
    if res.get("error"):
        return format_error(res)
    screens = res.get("screens") or []
    if not screens:
        return ("Записей в w2200_last_screen нет — скриншоты ещё не "
                "присылались (цикл ScreenShotSync клиента JavaSync_New).")
    lines = [f"🖼 *Последние скриншоты установок* — {res['count']} шт."]
    for s in screens:
        name = s["serial"] or s["program_id"]
        lines.append(f"  • *{name}* — `{s['file_name']}` · "
                     f"{_fmt_size(s['size'])} · {_fmt_when(s['when'])}")
    lines.append("")
    lines.append("Последний скрин одной установки: `скрин <№ установки>` "
                 "(PNG читается из MySQL-таблицы w2200_last_screen, "
                 "пароль не нужен).")
    return "\n".join(lines)


def format_screen_info(inst: dict, scr: dict) -> str:
    """Метаданные последнего скриншота установки (подпись к картинке).

    Картинка — из w2200_last_screen.ScreenShot (MEDIUMBLOB): сервер Main
    переписывает строку установки при каждом новом скрине, бот читает PNG
    из MySQL напрямую (HTTP к серверам приложений не выполняется).
    """
    name = inst.get("serial") or inst.get("id")
    parts = [f"ID {inst.get('id')}"] if inst.get("id") else []
    if inst.get("ip"):
        parts.append(f"IP {inst['ip']}")
    lines = [f"🖼 *Последний скриншот установки {name}*"
             + (f" ({' · '.join(parts)})" if parts else ""),
             f"Файл: `{scr['file_name']}` · {_fmt_size(scr['size'])}"
             f" · получен {_fmt_when(scr['when'])}",
             "Источник: MySQL `w2200_last_screen` (ScreenShot)"]
    return "\n".join(lines)


def format_error(res: dict) -> str:
    """Ответ-ошибка сервиса в текст для чата (err/hint/candidates)."""
    msg = f"[ERR] {res.get('error')}"
    if res.get("hint"):
        msg += f"\n  → {res['hint']}"
    candidates = res.get("candidates") or []
    if candidates:
        msg += "\n  Варианты: " + ", ".join(str(c) for c in candidates[:10])
    return msg
