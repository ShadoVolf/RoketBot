"""Состояние установок W2200 (ПСИ) и метаданные скриншотов — только чтение.

Источник — таблицы сервера Main (заполняет клиент JavaSync_New, цикл
ScreenShotSync; ветка w2200-status-screens, см. W2200Status.java и
w2200Data.jsp на сервере Main):

  * ``w2200_status`` — журнал состояния камер установки, по строке на
    камеру: Program_ID, IP, Camera, Status (RUN/STOP), Set/Actual,
    SetTemp/ActualTemp, Alarm (OK/WARNING/ERROR), DateTime (время клиента),
    ServerTime (время записи на сервере);
  * ``w2200_screens`` — журнал скриншотов экрана (аннотированный PNG
    хранится на диске сервера, в БД — метаданные): Program_ID, FileName,
    Size, HasWarning/HasError, DateTime/ServerTime;
  * ``Program_Options_ID`` — справочник установок (ID = Program_ID,
    Serial = серийный номер, IP, Machine_Type, Date_Registration);
  * ``machines`` — справочник машин (ID -> Type, читаемое имя установки).

Команды бота читают таблицы напрямую из MySQL (как w2200Data.jsp) и
работают БЕЗ пароля в чате. Сам PNG-файл лежит на диске сервера
приложений Main — ОСНОВНОЕ место: папка W2200_screens в КОРНЕ сервера
(бот берёт оттуда напрямую по HTTP, без входа; сервер Main, ветка
fix/w2200-screens-webapp-root); запасной путь — w2200Shot.jsp.
Картинка ищется на ВСЕХ серверах из serverlist (Active=1, Online=1,
тип Application) и берётся у того, у которого файл есть; нет нигде —
«скрин не найден» (main_client.fetch_screenshot).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

import db
from config import SETTINGS

log = logging.getLogger(__name__)


def _table_error_hint(e: Exception) -> dict:
    """Ошибка БД -> ответ с подсказкой про миграцию (как w2200Data.jsp).

    Таблиц w2200_status/w2200_screens на стенде может не быть — сервер Main
    создаёт их скриптом sql/2026-12-21_w2200_status_screens.sql.
    """
    msg = str(e)
    hint = None
    if "doesn't exist" in msg.lower():
        hint = ("Таблицы w2200_status/w2200_screens не созданы: выполните "
                "на сервере Main скрипт "
                "sql/2026-12-21_w2200_status_screens.sql")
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
    """Последний скриншот каждой установки из w2200_screens (как screens
    в w2200Data.jsp: последние w2200_screens_limit строк по ID DESC,
    для каждого Program_ID — первый встреченный)."""
    try:
        rows = db.fetchall(
            f"SELECT `ID`, `Program_ID`, `IP`, `FileName`, `Size`, "
            f"`HasWarning`, `HasError`, `DateTime`, `ServerTime` "
            f"FROM `{SETTINGS.w2200_screens_table}` "
            f"ORDER BY `ID` DESC LIMIT {int(SETTINGS.w2200_screens_limit)}")
    except Exception as e:                      # noqa: BLE001
        return _table_error_hint(e)
    try:
        installations = _load_installations()
        machines = _load_machines()
    except Exception as e:                      # noqa: BLE001
        return _table_error_hint(e)
    by_id = {i["id"]: i for i in installations}

    last: dict[str, dict] = {}
    order: list[str] = []
    for r in rows:
        pid = str(r.get("Program_ID") or "").strip()
        if not pid or pid in last:
            continue
        last[pid] = dict(r)
        order.append(pid)

    now = datetime.now()
    fresh_edge = timedelta(minutes=SETTINGS.w2200_fresh_minutes)
    out = []
    for pid in order:
        r = last[pid]
        inst = by_id.get(pid)
        when = _parse_dt(r.get("ServerTime")) or _parse_dt(r.get("DateTime"))
        out.append({
            "id": str(r.get("ID") or "").strip(),        # ID строки w2200_screens
            "program_id": pid,
            "ip": str(r.get("IP") or "").strip(),
            "serial": inst["serial"] if inst else "",
            "machine": machines.get(inst["machine_type"]) if inst else "",
            "file_name": str(r.get("FileName") or "").strip(),
            "size": _num(r.get("Size")),
            "has_warning": str(r.get("HasWarning") or "").strip(),
            "has_error": str(r.get("HasError") or "").strip(),
            "when": when,
            "fresh": when is not None and (now - when) <= fresh_edge,
        })
    return {"screens": out, "count": len(out)}


def screen_for(query: str) -> dict:
    """ПОСЛЕДНИЙ скриншот ОДНОЙ установки: метаданные для «скрин <№>»."""
    target = str(query or "").strip()
    if not target:
        return {"error": "Не указан номер установки "
                         "(например: `скрин 76648`)"}
    res = screens_last()
    if res.get("error"):
        return res
    # установка по Serial/ID, затем её последний скрин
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
    for scr in res["screens"]:
        if scr["program_id"] == inst["id"]:
            return {"installation": inst, "screen": scr}
    return {"error": f"У установки {inst['serial']} (ID {inst['id']}) "
                     "скриншотов в w2200_screens нет"}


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
        return ("Записей в w2200_screens нет — скриншоты ещё не присылались "
                "(цикл ScreenShotSync клиента JavaSync_New).")
    lines = [f"🖼 *Последние скриншоты установок* — {res['count']} шт."]
    for s in screens:
        name = s["serial"] or s["program_id"]
        flags = []
        if str(s.get("has_error") or "").strip() not in ("", "0", "False",
                                                         "false"):
            flags.append("ошибка")
        if str(s.get("has_warning") or "").strip() not in ("", "0", "False",
                                                           "false"):
            flags.append("предупреждение")
        tail = f" · {'/'.join(flags)}" if flags else ""
        lines.append(f"  • *{name}* — `{s['file_name']}` · "
                     f"{_fmt_size(s['size'])} · {_fmt_when(s['when'])}"
                     + (f" · строка ID {s['id']}" if s.get("id") else "")
                     + tail)
    lines.append("")
    lines.append("Последний скрин одной установки: `скрин <№ установки>` "
                 "(картинка в чат, пароль не нужен).")
    return "\n".join(lines)


def format_screen_info(inst: dict, scr: dict,
                        server_note: Optional[str] = None) -> str:
    """Метаданные последнего скриншота установки (подпись к картинке).

    server_note — сервер-источник PNG (подпись вида 'MES1 (MES1:8080)'):
    скриншот ищется на всех серверах приложений из serverlist, отдаёт
    тот, у которого файл есть (main_client.fetch_screenshot).
    """
    name = inst.get("serial") or inst.get("id")
    parts = [f"ID {inst.get('id')}"] if inst.get("id") else []
    if inst.get("ip"):
        parts.append(f"IP {inst['ip']}")
    flags = []
    if str(scr.get("has_error") or "").strip() not in ("", "0", "False",
                                                       "false"):
        flags.append("ошибка на экране")
    if str(scr.get("has_warning") or "").strip() not in ("", "0", "False",
                                                        "false"):
        flags.append("предупреждение")
    lines = [f"🖼 *Последний скриншот установки {name}*"
             + (f" ({' · '.join(parts)})" if parts else ""),
             f"Файл: `{scr['file_name']}` · {_fmt_size(scr['size'])}"
             f" · получен {_fmt_when(scr['when'])}"]
    if server_note:
        lines.append(f"Сервер-источник: {server_note}")
    if flags:
        lines.append(f"⚠️ На экране: {', '.join(flags)}")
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
