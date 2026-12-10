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
import re
import statistics
import unicodedata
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


# Не-алфавитно-цифровые символы в МСК (тире en/em, минус, точка, слэш,
# подчёркивание, пробелы) в БД пишут по-разному — при поиске считаем их
# «разделителями» и подбираем шаблоны LIKE, не зависящие от их написания.
_MSK_SEP_RE = re.compile(r"[^0-9A-Za-zА-Яа-яЁё]+")


def _msk_like_patterns(partial: str) -> list[str]:
    """Прогрессивные LIKE-шаблоны для «неполного» МСК.

    «26-6538» -> ['%26-6538%', '%26_6538%', '%26%6538%'] — сначала точная
    подстрока, затем тире/разделители как любой ОДИН символ (ловит «26–6538»,
    «26.6538», «26 6538»), затем любые символы между частями («26 - 6538»).
    """
    p = (partial or "").strip()
    if not p:
        return []
    pats = [f"%{p}%"]
    parts = [s for s in _MSK_SEP_RE.split(p) if s]
    if len(parts) > 1:
        pats.append("%" + "_".join(parts) + "%")
        pats.append("%" + "%".join(parts) + "%")
    out: list[str] = []
    for x in pats:
        if x not in out:
            out.append(x)
    return out


def search_msk_fuzzy(partial: str, limit: int = 20) -> dict:
    """Поиск МСК, устойчивый к написанию разделителей (тире/пробелы/точки).

    Шаблоны пробуются по очереди (от точной подстроки к «свободной»), найденные
    МСК объединяются без дубликатов. Возвращает {'variants': [...],
    'patterns': [...]} — patterns для подробного лога, что пробовали.
    """
    pats = _msk_like_patterns(partial)
    if not pats:
        return {"variants": [], "patterns": []}
    found: list[str] = []
    for pat in pats:
        try:
            rows = db.fetchall(
                f"SELECT DISTINCT `MSK` FROM `{SETTINGS.psidata_table}` "
                "WHERE `MSK` IS NOT NULL AND `MSK` LIKE :pat "
                "ORDER BY `MSK` LIMIT :limit",
                {"pat": pat, "limit": limit})
        except Exception as e:
            log.warning("Поиск МСК %r (шаблон %r): %s", partial, pat, e)
            return {"variants": [], "patterns": pats}
        for r in rows or []:
            msk = str(r.get("MSK") or "").strip()
            if msk and msk not in found:
                found.append(msk)
    return {"variants": found, "patterns": pats}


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


def find_measures_by_numbers(numbers: list[str], limit: int = 20) -> list[dict]:
    """
    Все замеры (Measure_ID), содержащие указанные номера резонаторов —
    аналог find_measure_ids_by_numbers в Archive_Data.
    """
    nums = [str(n).strip().upper() for n in (numbers or []) if str(n).strip()]
    if not nums:
        return []
    try:
        ph = ", ".join(f":n{i}" for i in range(len(nums)))
        params = {f"n{i}": n for i, n in enumerate(nums)}
        params["limit"] = limit
        rows = db.fetchall(
            f"SELECT `Measure_ID` AS `MID`, MIN(`MSK`) AS `MSK`,"
            f"       MIN(`Spc`) AS `Spc`, MAX(`Date`) AS `Date`,"
            f"       COUNT(*) AS `Rows`"
            f" FROM `{SETTINGS.psidata_table}`"
            f" WHERE UPPER(TRIM(`N`)) IN ({ph}) AND `Measure_ID` IS NOT NULL"
            f" GROUP BY `Measure_ID` ORDER BY `Measure_ID` LIMIT :limit",
            params)
    except Exception as e:
        log.warning("поиск замеров по номерам: %s", e)
        return []
    return [{
        "measure_id": int(r.get("MID") or 0),
        "msk": str(r.get("MSK") or ""),
        "spc": str(r.get("Spc") or ""),
        "date": str(r.get("Date") or "")[:16],
        "count": int(r.get("Rows") or 0),
    } for r in rows]


def load_temperatures(measure_id: int, numbers: Optional[list[str]] = None,
                      limit: int = 5000) -> list[dict]:
    """
    Точки ТЧХ из psidatatemp для замера (аналог load_archive_temperatures /
    _fetch_meas_points в ResonatorGraph).
    """
    try:
        cond = ["`Measure_ID` = :m"]
        params: dict = {"m": int(measure_id), "limit": limit}
        if numbers:
            nums = [str(n).strip().upper() for n in numbers if str(n).strip()]
            ph = ", ".join(f":n{i}" for i in range(len(nums)))
            cond.append(f"UPPER(TRIM(`N`)) IN ({ph})")
            for i, n in enumerate(nums):
                params[f"n{i}"] = n
        rows = db.fetchall(
            f"SELECT `N`, `Temp`, `F`, `FL`, `R` FROM `{SETTINGS.psidatatemp_table}`"
            f" WHERE {' AND '.join(cond)}"
            f" ORDER BY `N`, `Temp` LIMIT :limit",
            params)
    except Exception as e:
        log.warning("psidatatemp (замер %s): %s", measure_id, e)
        return []
    return rows


def load_measure_rows(measure_id: int, numbers: Optional[list[str]] = None,
                      limit: int = 200) -> list[dict]:
    """
    Строки psidata замера — для столбца измеренных значений в спецификации.
    """
    try:
        cond = ["COALESCE(`Measure_ID`, 0) = :m"]
        params: dict = {"m": int(measure_id), "limit": limit}
        if numbers:
            nums = [str(n).strip().upper() for n in numbers if str(n).strip()]
            ph = ", ".join(f":n{i}" for i in range(len(nums)))
            cond.append(f"UPPER(TRIM(`N`)) IN ({ph})")
            for i, n in enumerate(nums):
                params[f"n{i}"] = n
        return db.fetchall(
            f"SELECT * FROM `{SETTINGS.psidata_table}`"
            f" WHERE {' AND '.join(cond)} ORDER BY `N` LIMIT :limit",
            params)
    except Exception as e:
        log.warning("psidata (замер %s): %s", measure_id, e)
        return []


def measured_values(measure_id: int,
                    numbers: Optional[list[str]] = None) -> dict:
    """
    Измеренные значения psidata по параметрам спецификации:
    {параметр: {номер резонатора: значение}} — те же колонки, что в протоколе.
    """
    rows = load_measure_rows(measure_id, numbers)
    if not rows:
        return {}
    try:
        spec_row = load_spec_row(str(rows[0].get("Spc") or ""))
        spc_map = build_archive_spc_map(spec_row)
        field_map = {
            str(r["Parameter"]): str(r["Field"])
            for r in db.fetchall(
                f"SELECT `Parameter`, `Field` FROM `{SETTINGS.psidata_map_table}`")
            if r.get("Parameter") and r.get("Field")
        }
    except Exception as e:
        log.warning("measured_values (замер %s): %s", measure_id, e)
        return {}
    columns = list(rows[0].keys())
    out: dict[str, dict] = {}
    for item in spc_map:
        param = item["Parameter"]
        col = resolve_param_column(columns, field_map, param, item)
        if col is None:
            continue
        vals: dict[str, object] = {}
        for r in rows:
            n = str(r.get("N") or "").strip()
            if not n:
                continue
            v = _cell_value(r, param, col)
            if v is not None:
                vals[n] = v
        if vals:
            out[param] = vals
    return out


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
# Форма протокола Archive_View (Temperature_Measure.Report.create_protocol +
# Archive_Data.build_archive_print_data / get_archive_statistics)
# ---------------------------------------------------------------------------

# Явные алиасы: имя параметра в spc_map_table -> колонка psidata
# (копия _PARAM_ALIASES из Archive_View/Archive_Data.py)
_PARAM_ALIASES = {
    "Rc_Rb": "Rc_Rbmax", "Rb/Rc": "Rc_Rbmax", "Rb_Rc": "Rc_Rbmax",
    "RbRc": "Rc_Rbmax", "Rc/Rb": "Rc_Rbmax", "RcRb": "Rc_Rbmax",
    "Rb/Rbmax": "Rc_Rbmax", "Rc/Rbmax": "Rc_Rbmax", "RcRbmax": "Rc_Rbmax",
    "Rc_Rbmax": "Rc_Rbmax",
    "ABS(Fmax, Fmin)": "Fmaxm", "Rmax-Rmin": "RR1",
    "ABS(Fmax,Fmin)": "ABS(Fmax, Fmin)", "ABS_Fmax_Fmin": "ABS(Fmax, Fmin)",
    "(Rmax-R25)/R25*100": "(Rmax-R25)/R25*100%",
    "(Rmin-R25)/R25*100": "(Rmin-R25)/R25*100%",
    "(Rmax-R25)/R25%": "(Rmax-R25)/R25*100%",
    "(Rmin-R25)/R25%": "(Rmin-R25)/R25*100%",
    "F0-Fl": "F0-FL", "F0_FL": "F0-FL", "F0-F1": "F0-FL", "F0FL": "F0-FL",
    "Fptp_2": "Fptp/2",
    "C1-2C0": "C1_2C0", "C12C0": "C1_2C0", "C0-C1": "C0_C1", "C0C1": "C0_C1",
    "Rmax_Rmin": "Rmax/Rmin", "RmaxRmin": "Rmax/Rmin",
    "Tmax": "extr_1", "T_max": "extr_1", "Tmin": "extr_2", "T_min": "extr_2",
    "extr_1": "Tmax", "extr_2": "Tmin",
    "TurnOver": "TurnOver_1", "TurnOver_1": "TurnOver",
    "Cq": "C1", "C1": "Cq",
    "L": "L1", "L1": "L",
    "F": "Fr",
}
_PARAM_ALIASES_CI = {k.casefold(): v for k, v in _PARAM_ALIASES.items()}

# Если основная колонка psidata NULL — берём значение из резервной
_PARAM_FALLBACKS = {
    "Rmax-Rmin": "RR1", "Rmax_Rmin": "RR1", "RmaxRmin": "RR1",
}

_PARAM_FUZZY_BLOCK = {"rmaxrmin"}


def _norm_param_name(s) -> str:
    s = unicodedata.normalize("NFKC", str(s or "")).casefold()
    return re.sub(r"[^a-z0-9]", "", s)


def _find_col(columns: list[str], name) -> Optional[str]:
    if not name:
        return None
    if name in columns:
        return name
    cf = str(name).strip().casefold()
    for c in columns:
        if str(c).strip().casefold() == cf:
            return c
    return None


def resolve_param_column(columns: list[str], field_map: dict,
                         param: str, spc_item: Optional[dict] = None) -> Optional[str]:
    """Колонка psidata для параметра спецификации (аналог resolve_param_column)."""
    field_map_ci = {str(p).casefold(): f for p, f in field_map.items() if p and f}
    reverse = {f: p for p, f in field_map.items() if p and f}
    reverse_ci = {str(f).casefold(): p for p, f in field_map.items() if p and f}
    candidates: list[str] = []

    def _add(x):
        if x and x not in candidates:
            candidates.append(x)

    _add(param)
    field = field_map.get(param) or field_map_ci.get(str(param).casefold())
    if field:
        _add(field)
        _add(reverse.get(field) or reverse_ci.get(str(field).casefold()))
    alias = _PARAM_ALIASES.get(param) or _PARAM_ALIASES_CI.get(str(param).casefold())
    if alias:
        _add(alias)
        _add(field_map.get(alias) or field_map_ci.get(str(alias).casefold()))
        _add(reverse.get(alias) or reverse_ci.get(str(alias).casefold()))
    if spc_item:
        for key in ("Max", "Min", "Use"):
            v = spc_item.get(key)
            if isinstance(v, str) and v:
                _add(v)
    for cand in candidates:
        hit = _find_col(columns, cand)
        if hit:
            return hit
    target = _norm_param_name(param)
    if not target or target in _PARAM_FUZZY_BLOCK:
        return None
    hits = [c for c in columns if _norm_param_name(c) == target]
    return hits[0] if len(hits) == 1 else None


def _to_int_or_none(v) -> Optional[int]:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _to_float_or_none(v) -> Optional[float]:
    try:
        f = float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return f


def load_spec_row(spc: str) -> Optional[dict]:
    """Строка specification (SELECT *), как load_specification в Archive_Data."""
    if not spc:
        return None
    try:
        rows = db.fetchall(
            f"SELECT * FROM `{SETTINGS.spec_table}` "
            "WHERE `Name` = :n OR `Text` = :n LIMIT 1",
            {"n": spc})
    except Exception as e:
        log.warning("specification %r: %s", spc, e)
        return None
    return rows[0] if rows else None


def build_archive_spc_map(spec_row: Optional[dict]) -> list[dict]:
    """
    Карта норм из spc_map_table + строки спецификации — аналог
    load_spc_map_for_archive (Use=1, Shum* исключены).
    """
    if not spec_row:
        return []
    result: list[dict] = []
    for spc_map_row in spec_service.load_spc_map():
        param = str(spc_map_row.get("Parameter_Name") or "").strip()
        if not param or param.startswith("Shum"):
            continue
        use_col = (spc_map_row.get("Use") or "").strip()
        if not use_col or _to_int_or_none(spec_row.get(use_col)) != 1:
            continue
        max_col = (spc_map_row.get("Max") or "").strip()
        min_col = (spc_map_row.get("Min") or "").strip()
        note = spc_map_row.get("Note")
        note = str(note) if note not in (None, "") else param
        note_mini = spc_map_row.get("Note_mini")
        note_mini = str(note_mini) if note_mini not in (None, "") else note
        result.append({
            "Parameter": param,
            "Max": db.to_num(spec_row.get(max_col)) if max_col else None,
            "Min": db.to_num(spec_row.get(min_col)) if min_col else None,
            "Round": _to_int_or_none(spc_map_row.get("Round")),
            "Order": _to_int_or_none(spc_map_row.get("Order")) or 999,
            "Note": note,
            "Note_mini": note_mini,
        })
    result.sort(key=lambda r: r["Order"])
    return result


def _rename_fields(rows: list[dict], field_map: dict) -> list[dict]:
    """Field -> Parameter (аналог rename_fields_to_parameters + Fmaxm)."""
    reverse = {f: p for p, f in field_map.items() if f and p}
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        if "Fmaxm" not in d:
            fmax_field = field_map.get("Fmax", "Fmax")
            fmin_field = field_map.get("Fmin", "Fmin")
            col_fmax = next((k for k in d if str(k).lower() in
                             (fmax_field.lower(), "fmax")), None)
            col_fmin = next((k for k in d if str(k).lower() in
                             (fmin_field.lower(), "fmin")), None)
            if col_fmax and col_fmin:
                a = abs(_to_float_or_none(d.get(col_fmax)) or 0)
                b = abs(_to_float_or_none(d.get(col_fmin)) or 0)
                d["Fmaxm"] = max(a, b)
        for field, param in reverse.items():
            if field in d and param not in d:
                d[param] = d.pop(field)
        if "Position" in d and "Positions" not in d:
            d["Positions"] = d.pop("Position")
        if "N" in d and "Numbers" not in d:
            d["Numbers"] = d.pop("N")
        out.append(d)
    return out


def _cell_value(row: dict, param: str, col: Optional[str]):
    v = row.get(col) if col else None
    if v is None:
        fb = _PARAM_FALLBACKS.get(param)
        if fb and fb in row:
            v = row.get(fb)
    return v


def _compute_param_data(rows: list[dict], columns: list[str],
                        spc_map: list[dict], field_map: dict) -> tuple[list, dict]:
    """
    (param_cols, masks) — аналог _compute_param_masks:
    маска годности по Min/Max, логика Rsp/SPFR.
    """
    param_cols: list[tuple[str, Optional[str]]] = []
    masks: dict[str, list] = {}
    seen: set[str] = set()
    for item in spc_map:
        param = item["Parameter"]
        if param in seen:
            continue
        col = resolve_param_column(columns, field_map, param, item)
        if col is None:
            continue
        seen.add(param)
        param_cols.append((param, col))
        mn, mx = item.get("Min"), item.get("Max")
        mask = []
        for row in rows:
            f = _to_float_or_none(_cell_value(row, param, col))
            ok = f is not None
            if ok and mn is not None:
                ok = ok and f >= float(mn)
            if ok and mx is not None:
                ok = ok and f <= float(mx)
            mask.append(ok)
        masks[param] = mask

    for rsp in [p for p in masks if p.startswith("Rsp")]:
        spfr = f"SPFR_{rsp[3:]}"
        if spfr in masks:
            masks[rsp] = [(not b) or m
                          for b, m in zip(masks[spfr], masks[rsp])]
    for spfr in [p for p in masks if p.startswith("SPFR_")]:
        masks[spfr] = [True] * len(rows)
    return param_cols, masks


def _mask_out_of_range(v):
    """Tmax/Tmin/extr вне [-60, +150] -> '' (как в build_archive_print_data)."""
    if v in (None, ""):
        return ""
    f = _to_float_or_none(v)
    if f is None or f < -60.0 or f > 150.0:
        return ""
    return v


def _round_value(v, rnd: Optional[int]):
    f = _to_float_or_none(v)
    if f is None:
        return "" if v is None else v
    if rnd is None:
        return f
    return round(f, int(rnd))


def build_protocol_table(rows: list[dict], spc_map: list[dict],
                         field_map: dict) -> dict:
    """
    data_df + status_df + stats_df для create_protocol — аналог
    build_archive_print_data + build_archive_status_df + get_archive_statistics.
    """
    if rows:
        columns = list(rows[0].keys())
    else:
        columns = []
    param_cols, masks = _compute_param_data(rows, columns, spc_map, field_map)

    overall = [all(m[i] for m in masks.values()) if masks else True
               for i in range(len(rows))]

    table_cols = ["Positions", "Numbers"] \
        + [p for p, _ in param_cols] + ["Status"]
    header_map = {item["Parameter"]: item
                  for item in spc_map}
    round_map = {item["Parameter"]: item["Round"] for item in spc_map
                 if item["Round"] is not None}

    data_rows: list[list] = []
    bad_params_per_row: list[set] = []
    for i, row in enumerate(rows):
        cells: list = []
        cells.append(row.get("Positions", row.get("Position", "")) or "")
        cells.append(row.get("Numbers", row.get("N", "")) or "")
        bad: set[str] = set()
        for param, col in param_cols:
            v = _cell_value(row, param, col)
            v = _round_value(v, round_map.get(param))
            if param in ("Tmax", "Tmin", "extr_1", "extr_2"):
                v = _mask_out_of_range(v)
            cells.append(v)
            if not masks.get(param, [True] * len(rows))[i]:
                bad.add(param)
        cells.append("Годен" if overall[i] else "Брак")
        data_rows.append(cells)
        bad_params_per_row.append(bad)

    headers: dict[str, str] = {}
    for item in spc_map:
        note = item.get("Note_mini") or item.get("Note") or item["Parameter"]
        headers[item["Parameter"]] = note

    # статистика по параметрам (аналог get_archive_statistics)
    by_param: dict[str, dict] = {}
    for param, col in param_cols:
        valid: list[float] = []
        n_defect = 0
        for i, row in enumerate(rows):
            f = _to_float_or_none(_cell_value(row, param, col))
            if masks[param][i] and f is not None:
                valid.append(f)
            if not masks[param][i]:
                n_defect += 1
        if param.startswith("SPFR_"):
            n_defect = 0
        n_good = len(rows) if param.startswith("SPFR_") else len(rows) - n_defect
        by_param[param] = {
            "Брак": n_defect, "Годные": n_good,
            "Макс": max(valid) if valid else None,
            "Мин": min(valid) if valid else None,
            "Среднее": statistics.fmean(valid) if valid else None,
            "СтОткл": statistics.stdev(valid) if len(valid) > 1 else None,
        }
    total_good = sum(1 for ok in overall if ok)
    stats = {
        "by_param": by_param,
        "total": {"Брак": len(rows) - total_good, "Годные": total_good},
        "order": [p for p, _ in param_cols],
    }
    return {
        "columns": table_cols,
        "rows": data_rows,
        "headers": headers,
        "round_map": round_map,
        "bad_params": bad_params_per_row,
        "stats": stats,
    }


def build_view_data(rows: list[dict], spec_row: Optional[dict],
                    psi_type: str = "ОТК") -> dict:
    """view_data для шапки протокола (аналог build_view_data_from_archive)."""
    if psi_type not in ("ПСИ", "ОТК"):
        psi_type = "ПСИ"
    first = rows[0] if rows else {}
    positions = [r.get("Positions", r.get("Position")) for r in rows
                 if r.get("Positions", r.get("Position")) not in (None, "")]
    if positions:
        position_str = (str(positions[0]) if len(positions) == 1
                        else f"{positions[0]}...{positions[-1]}")
    else:
        position_str = ""
    spec = spec_row or {}
    return {
        "MSK": first.get("MSK", ""),
        "Spc_Text": spec.get("Text") or spec.get("Name") or "",
        "Protokol_Type": psi_type,
        "Position_str": position_str,
        "Temp": "",
        "Profile": spec.get("Profile", ""),
        "Nominal": spec.get("Nominal", ""),
        "LoadType": spec.get("LoadType", "SERIES") or "SERIES",
        "LoadValue": spec.get("Loadvalue", 0),
        "Virtual": spec.get("FL_Num", 0),
        "FileName": first.get("File", ""),
        "File_ID": "",
        "Machine_Type": first.get("MachineType", ""),
        "Machine_Serial": first.get("Machine_Serial", ""),
        "Poverka": first.get("PoverKa", 0),
        "Poverka_Date": first.get("Machine_Call_Date", ""),
        "Operator": first.get("Operator", ""),
        "Full_Msk": first.get("MSK", ""),
        "PMI": first.get("PMI", 0),
        "TCH_Type": spec.get("TCH_Approx_Type", "Измерения"),
        "TCH_correction": first.get("KO", 0),
        "F_correction": first.get("KO_F", 0),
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
            # точный МСК не нашёлся — подстрочный и «нечувствительный к
            # разделителям» поиск, как в Archive_View (26–6538, 26 - 6538 и т.п.)
            fuzzy = search_msk_fuzzy(msk)
            variants = fuzzy["variants"]
            log.info("psidata: МСК %r точным совпадением не найден; "
                     "LIKE-шаблоны %s -> варианты: %s", msk,
                     fuzzy["patterns"], variants[:10] or "нет")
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

    spec_row = load_spec_row(spc_raw)
    spc_name = str((spec_row or {}).get("Name") or spc_raw)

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

    spc_map = build_archive_spc_map(spec_row)
    table = build_protocol_table(rows, spc_map, field_map)

    # Тип протокола из сохранённого заголовка (best effort)
    header = None
    try:
        prot = search_protocols(msk=msk_val or None, spc=spc_raw or None,
                                numbers=numbers, limit=5)
        if prot.get("protocols"):
            header = prot["protocols"][0]
    except Exception as e:
        log.warning("protocol header: %s", e)
    psi_type = (header or {}).get("type") or "ОТК"

    return {
        "msk": msk_val,
        "spc": spc_name,
        "spec_text": str((spec_row or {}).get("Text") or ""),
        "type": psi_type,
        "protokol_n": (header or {}).get("protokol_n") or "",
        "protokol_id": (header or {}).get("id"),
        "measure_id": (first.get("Measure_ID") or None),
        "date": str(first.get("Date") or ""),
        "view": build_view_data(rows, spec_row, psi_type),
        "table": table,
        "spc_map": {item["Parameter"]: {"Max": item.get("Max"),
                                        "Min": item.get("Min")}
                    for item in spc_map},
        "numbers": [r[1] for r in table["rows"]],
    }


# ---------------------------------------------------------------------------
# Форматирование для чата
# ---------------------------------------------------------------------------
def format_protocol_info(info: dict) -> str:
    if info.get("error"):
        return f"[ERR] {info['error']}"
    lines = [
        f"📄 *Протокол ID {info['id']}* ({info.get('psi_type') or 'ОТК'})",
        f"  • №: `{info.get('protokol_n') or '—'}` · МСК: *{info.get('msk') or '—'}*",
        f"  • Спец: `{info.get('spc') or '—'}`",
        f"  • Дата: `{info.get('date') or '—'}` · Замер: `{info.get('measure_id') or '—'}` · Записей: *{info.get('rows', 0)}*",
    ]
    if info.get("numbers"):
        nums = ", ".join(info["numbers"][:15]) + ("…" if len(info["numbers"]) > 15 else "")
        lines.append(f"  • Номера: `{nums}`")
    return "\n".join(lines)


def format_measure_summary(s: dict) -> str:
    if s.get("error"):
        return f"[ERR] {s['error']}"
    head = (f"📏 *Замер МСК {s['msk']}*"
            + (f" · ID `{s['measure_id']}`" if s.get("measure_id") else ""))
    lines = [
        head,
        f"  • Спец: `{s.get('spc') or '—'}` · Дата: `{s.get('date') or '—'}`",
        f"  • Записей: *{s.get('count', 0)}* (✅ годных *{s.get('good', 0)}* · ❌ брак *{s.get('bad', 0)}*)",
    ]
    if s.get("protocol_n"):
        lines.append(f"  • Протокол: №`{s['protocol_n']}`")
    nums = s.get("numbers") or []
    if nums:
        lines.append("  • Номера: `" + ", ".join(nums[:20])
                     + ("…" if len(nums) > 20 else "") + "`")
    lines.append(f"PDF: `протокол pdf мск {s['msk']}`")
    return "\n".join(lines)


def format_search_result(res: dict) -> str:
    if res.get("error"):
        return f"[ERR] {res['error']}"
    protocols = res.get("protocols") or []
    head = f"📄 *Найдено протоколов: {res.get('count', 0)}*"
    if not protocols:
        return head + "\nПопробуйте другие МСК/дату/тип."
    lines = [head, ""]
    for p in protocols[:50]:
        lines.append(
            f"  • *ID {p['id']}* ({p['type'] or 'ОТК'}) · `{p['date'] or '—'}` · `{p['count_items']} шт`"
            f" · МСК *{p['msk'] or '—'}* · `{p['spc'] or '—'}`")
    if len(protocols) > 50:
        lines.append(f"  … показаны первые 50 из {len(protocols)}")
    lines.append("\nPDF: `протокол pdf ID <id>`")
    return "\n".join(lines)
