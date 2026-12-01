"""Сервис протоколов: поиск и сбор данных измерений по МСК/номерам.

«Печать протокола» здесь — формирование PDF из данных БД:
  * заголовок: МСК, спецификация, дата, тип (ПСИ/ОТК), № протокола;
  * нормы спецификации (spec_service.build_norms);
  * измеренные значения резонаторов из psidata
    (Parameter -> Field через psidata_map_table, как rename_fields_to_parameters
    в Archive_View/Archive_Data.py);
  * если протокол сохранён в psi_measure_protokol_id — берём его реквизиты.

Бот ничего не мутирует: только чтение и рендер PDF.
"""
from __future__ import annotations

import logging
from typing import Optional

import db
import spec_service
from config import SETTINGS
from spec_resolver import resolve_spec_name

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Поиск сохранённых протоколов
# ---------------------------------------------------------------------------
def search_protocols(msk: Optional[str] = None,
                     spc: Optional[str] = None,
                     numbers: Optional[list[str]] = None,
                     psi_type: Optional[str] = None,
                     limit: int = 50) -> dict:
    """Поиск по psi_measure_protokol_id (+ счётчик номеров из архива)."""
    try:
        cond, params = [], {"limit": limit}
        if msk:
            cond.append("p.`MSK` LIKE :msk")
            params["msk"] = f"%{msk}%"
        if spc:
            cond.append("p.`Spc` = :spc")
            params["spc"] = spc
        if psi_type:
            cond.append("COALESCE(p.`psi_type`, 'ОТК') = :psi")
            params["psi"] = psi_type
        where = (" WHERE " + " AND ".join(cond)) if cond else ""
        rows = db.fetchall(
            f"SELECT p.`Measure_protokol_ID`, p.`ProtokolN`, p.`MSK`, p.`Spc`,"
            f"       p.`dataR`, COALESCE(p.`psi_type`, 'ОТК') AS `PsiType`,"
            f"       p.`Measure_ID`, p.`Count` AS `Total_Count`,"
            f"       (SELECT COUNT(*) FROM `psi_protokol_archive` a"
            f"         WHERE a.`Measure_Protokol_ID` = p.`Measure_protokol_ID`)"
            f"         AS `Current_Count`"
            f" FROM `{SETTINGS.protocol_header_table}` p"
            f"{where}"
            f" ORDER BY p.`dataR` DESC, p.`Measure_protokol_ID` DESC LIMIT :limit",
            params)
    except Exception as e:
        return db.db_error(e)

    if numbers:
        wanted = {str(n).upper() for n in numbers}
        rows = [r for r in rows if _protocol_has_numbers(r["Measure_protokol_ID"], wanted)]
    return {
        "count": len(rows),
        "protocols": [
            {
                "id": int(r.get("Measure_protokol_ID") or 0),
                "protokol_n": str(r.get("ProtokolN") or ""),
                "msk": str(r.get("MSK") or ""),
                "spc": str(r.get("Spc") or ""),
                "date": str(r.get("dataR") or "")[:16],
                "measure_id": int(r.get("Measure_ID") or 0),
                "type": str(r.get("PsiType") or "ОТК"),
                "count_items": int(r.get("Current_Count") or 0),
                "total_items": int(r.get("Total_Count") or 0),
            }
            for r in rows[:limit]
        ],
    }


def search_msk_variants(partial: str, limit: int = 20) -> list[str]:
    """
    Подстрочный поиск МСК в psidata — как search_archive_msk в Archive_View:
    «426-770» найдёт «25-426-770», «426-770*» и т.п.
    """
    partial = (partial or "").strip()
    if not partial:
        return []
    try:
        rows = db.fetchall(
            f"SELECT DISTINCT `MSK` FROM `{SETTINGS.psidata_table}` "
            "WHERE `MSK` IS NOT NULL AND `MSK` LIKE :pat "
            "ORDER BY `MSK` LIMIT :limit",
            {"pat": f"%{partial}%", "limit": limit})
    except Exception as e:
        log.warning("Поиск МСК %r: %s", partial, e)
        return []
    return [str(r.get("MSK") or "").strip() for r in rows
            if str(r.get("MSK") or "").strip()]


def measurements_for_msk(msk: str, limit: int = 30) -> list[dict]:
    """
    Замеры (Measure_ID) для точного МСК — как загрузка после выбора МСК
    в Archive_View. Записи без Measure_ID попадают в группу «все записи».
    """
    try:
        rows = db.fetchall(
            f"SELECT COALESCE(`Measure_ID`, 0) AS `MID`,"
            f"       MIN(`Spc`) AS `Spc`, MAX(`Date`) AS `Date`,"
            f"       COUNT(*) AS `Rows`"
            f" FROM `{SETTINGS.psidata_table}`"
            f" WHERE `MSK` = :msk"
            f" GROUP BY COALESCE(`Measure_ID`, 0)"
            f" ORDER BY `MID` LIMIT :limit",
            {"msk": msk, "limit": limit})
    except Exception as e:
        log.warning("Замеры МСК %r: %s", msk, e)
        return []
    return [{
        "measure_id": int(r.get("MID") or 0) or None,
        "msk": msk,
        "spc": str(r.get("Spc") or ""),
        "date": str(r.get("Date") or "")[:16],
        "count": int(r.get("Rows") or 0),
    } for r in rows]


def measure_summary(msk: str, measure_id: Optional[int] = None) -> dict:
    """Реквизиты замера: МСК, спецификация, дата, статусы, номера."""
    try:
        cond, params = ["`MSK` = :msk"], {"msk": msk}
        if measure_id:
            cond.append("COALESCE(`Measure_ID`, 0) = :mid")
            params["mid"] = int(measure_id)
        rows = db.fetchall(
            f"SELECT * FROM `{SETTINGS.psidata_table}` WHERE "
            + " AND ".join(cond) + " ORDER BY `N`", params)
    except Exception as e:
        return db.db_error(e)
    if not rows:
        return {"error": f"В psidata нет записей для МСК {msk}"
                         + (f" (замер {measure_id})" if measure_id else "")}
    good = sum(1 for r in rows
               if str(r.get("Status2") or "").strip().lower() == "good")
    numbers = [str(r.get("N") or "").strip() for r in rows]
    return {
        "msk": msk,
        "measure_id": measure_id,
        "spc": str(rows[0].get("Spc") or ""),
        "date": str(rows[0].get("Date") or "")[:16],
        "count": len(rows),
        "good": good,
        "bad": len(rows) - good,
        "numbers": [n for n in numbers if n],
        "protocol_n": None,
    }


def _protocol_has_numbers(pid: int, wanted: set[str]) -> bool:
    try:
        rows = db.fetchall(
            "SELECT `N` FROM `psi_protokol_archive` "
            "WHERE `Measure_Protokol_ID` = :pid",
            {"pid": pid})
    except Exception as e:
        log.warning("psi_protokol_archive: %s", e)
        return False
    existing = {str(r.get("N") or "").strip().upper() for r in rows}
    return bool(existing & wanted)


def get_protocol_info(pid: int) -> dict:
    try:
        rows = db.fetchall(
            f"SELECT * FROM `{SETTINGS.protocol_header_table}` "
            "WHERE `Measure_protokol_ID` = :pid",
            {"pid": pid})
        if not rows:
            return {"error": f"Протокол {pid} не найден"}
        header = rows[0]
        n_rows = db.fetchall(
            "SELECT `N` FROM `psi_protokol_archive` "
            "WHERE `Measure_Protokol_ID` = :pid", {"pid": pid})
    except Exception as e:
        return db.db_error(e)
    return {
        "id": pid,
        "protokol_n": header.get("ProtokolN"),
        "msk": header.get("MSK"),
        "spc": header.get("Spc"),
        "psi_type": header.get("psi_type") or "ОТК",
        "date": str(header.get("dataR") or "")[:16],
        "measure_id": header.get("Measure_ID"),
        "rows": len(n_rows),
        "numbers": [str(r.get("N")) for r in n_rows[:30]],
    }


# ---------------------------------------------------------------------------
# Сбор данных измерений (МСК + номера резонаторов)
# ---------------------------------------------------------------------------
def collect_measurements(msk: Optional[str] = None,
                         numbers: Optional[list[str]] = None,
                         spc: Optional[str] = None,
                         measure_id: Optional[int] = None,
                         max_numbers: int = 200) -> dict:
    """Данные для PDF протокола: заголовок + нормы + измерения по номерам."""
    if not msk and not numbers:
        return {"error": "Нужны МСК или номера резонаторов",
                "hint": "Пример: протокол pdf мск 456 номера JN4450-JN4455"}
    try:
        cond, params = [], {}
        if msk:
            cond.append("`MSK` = :msk")
            params["msk"] = msk
        if spc:
            cond.append("`Spc` = :spc")
            params["spc"] = spc
        if measure_id:
            cond.append("COALESCE(`Measure_ID`, 0) = :mid")
            params["mid"] = int(measure_id)
        if numbers:
            ph = ", ".join(f":n{i}" for i in range(len(numbers)))
            cond.append(f"UPPER(TRIM(`N`)) IN ({ph})")
            for i, n in enumerate(numbers):
                params[f"n{i}"] = str(n).strip().upper()
        rows = db.fetchall(
            f"SELECT * FROM `{SETTINGS.psidata_table}` WHERE "
            + " AND ".join(cond) + " ORDER BY `N`",
            params)
        if msk and not rows and not numbers:
            # точный МСК не нашёлся — подстрочный поиск, как в Archive_View
            variants = search_msk_variants(msk)
            if len(variants) > 1:
                return {"error": f"Подстрока «{msk}» соответствует нескольким МСК",
                        "msk_variants": variants,
                        "hint": "Укажите МСК точнее, например: "
                                f"«протокол pdf мск {variants[0]}»"}
            if variants:
                msk = variants[0]
                params["msk"] = msk
                rows = db.fetchall(
                    f"SELECT * FROM `{SETTINGS.psidata_table}` WHERE "
                    + " AND ".join(cond) + " ORDER BY `N`",
                    params)
    except Exception as e:
        return db.db_error(e)
    if not rows:
        return {"error": "В psidata нет записей для заданных МСК/номеров",
                "hint": "Проверьте номер МСК и номера резонаторов (спецификация?)"}
    if len(rows) > max_numbers:
        return {"error": f"Слишком много записей ({len(rows)} > {max_numbers})",
                "hint": "Укажите номера резонаторов или выберите конкретный замер"}

    first = rows[0]
    msk_val = msk or str(first.get("MSK") or "")
    spc_raw = spc or str(first.get("Spc") or "")

    spec: Optional[dict] = None
    if spc_raw:
        try:
            resolved = resolve_spec_name(spc_raw, spec_service.load_spec_names())
        except Exception as e:
            log.warning("resolve spec %r: %s", spc_raw, e)
            resolved = {"spc": None, "candidates": []}
        spc_name = resolved.get("spc")
        if spc_name:
            spec = spec_service.get_spec(spc_name)
            if spec.get("error"):
                spec = None

    # Parameter -> Field (колонка psidata)
    try:
        field_map = {
            str(r["Parameter"]): str(r["Field"])
            for r in db.fetchall(
                f"SELECT `Parameter`, `Field` FROM `{SETTINGS.psidata_map_table}`")
            if r.get("Parameter") and r.get("Field")
        }
    except Exception as e:
        log.warning("psidata_map_table: %s", e)
        field_map = {}

    norm_list = (spec or {}).get("norms") or []
    measured: list[dict] = []
    for row in rows:
        vals = {}
        for n in norm_list:
            field = field_map.get(n["parameter"])
            vals[n["parameter"]] = row.get(field) if field else None
        measured.append({
            "number": str(row.get("N") or ""),
            "date": str(row.get("Date") or ""),
            "time": str(row.get("Time") or ""),
            "status": str(row.get("Status2") or ""),
            "values": vals,
        })

    # Реквизиты сохранённого протокола (best effort)
    header = None
    try:
        prot = search_protocols(msk=msk_val or None, spc=spc_raw or None,
                                numbers=numbers, limit=5)
        if prot.get("protocols"):
            header = prot["protocols"][0]
    except Exception as e:
        log.warning("protocol header: %s", e)

    return {
        "msk": msk_val,
        "spc": (spec or {}).get("spc") or spc_raw,
        "spec_text": (spec or {}).get("text") or "",
        "type": (header or {}).get("type") or "ОТК",
        "protokol_n": (header or {}).get("protokol_n") or "",
        "protokol_id": (header or {}).get("id"),
        "nominal": str(first.get("Nominal") or ""),
        "date": str(first.get("Date") or ""),
        "spec": spec,
        "norms": norm_list,
        "measured": measured,
        "numbers": [m["number"] for m in measured],
    }


# ---------------------------------------------------------------------------
# Форматирование для чата
# ---------------------------------------------------------------------------
def format_protocol_info(info: dict) -> str:
    if info.get("error"):
        return f"[ERR] {info['error']}"
    return (
        f"*Протокол ID {info['id']}* ({info.get('psi_type') or 'ОТК'})\n"
        f"№: {info.get('protokol_n') or '—'}"
        f" | МСК {info.get('msk') or '—'}"
        f" | Спец {info.get('spc') or '—'}\n"
        f"Дата: {info.get('date') or '—'}"
        f" | ID замера: {info.get('measure_id') or '—'}"
        f" | Записей: {info.get('rows', 0)}"
        + (f"\nНомера: {', '.join(info['numbers'][:15])}"
           + ("…" if len(info["numbers"]) > 15 else "") if info.get("numbers") else "")
    )


def format_measure_summary(s: dict) -> str:
    if s.get("error"):
        return f"[ERR] {s['error']}"
    head = (f"*Замер МСК {s['msk']}*"
            + (f" (ID {s['measure_id']})" if s.get("measure_id") else ""))
    lines = [
        head,
        f"Спецификация: {s.get('spc') or '—'} | Дата: {s.get('date') or '—'}",
        f"Записей: {s.get('count', 0)} | Годных: {s.get('good', 0)}"
        f" | Брак: {s.get('bad', 0)}",
    ]
    if s.get("protocol_n"):
        lines.append(f"Сохранённый протокол: №{s['protocol_n']}")
    nums = s.get("numbers") or []
    if nums:
        lines.append("Номера: " + ", ".join(nums[:20])
                     + ("…" if len(nums) > 20 else ""))
    lines.append(f"PDF: «протокол pdf мск {s['msk']}»")
    return "\n".join(lines)


def format_search_result(res: dict) -> str:
    if res.get("error"):
        return f"[ERR] {res['error']}"
    protocols = res.get("protocols") or []
    head = f"Найдено протоколов: {res.get('count', 0)}"
    if not protocols:
        return head + "\nПопробуйте другие МСК/дату/тип."
    lines = [head, ""]
    for p in protocols[:50]:
        lines.append(
            f"  ID {p['id']} | {p['date'] or '—'} | {p['count_items']} шт"
            f" | МСК {p['msk'] or '—'} | {p['type'] or 'ОТК'}"
            f" | Спец {p['spc'] or '—'}")
    if len(protocols) > 50:
        lines.append(f"  … показаны первые 50 из {len(protocols)}")
    lines.append("\nPDF по протоколу: «протокол pdf ID <id>»")
    return "\n".join(lines)
