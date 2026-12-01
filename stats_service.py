"""
Расчёт статистики измерений — аналог get_stat / get_archive_statistics
из Assistant + Statistik (DashBoard_New).

Источник данных — psidata (ПСИ-замеры; те же таблицы, что у протоколов).
По каждому параметру спецификации считается: N, вне норм (Min/Max),
Min/Max, среднее, медиана, СтОткл, выбросы по IQR (1.5x) + сами значения
(для графика плотности распределения).

Поддерживается фильтр по типу резонаторов (NameR из specification) и по
периоду (колонка Date). Без явного параметра считаются F/R (Fr и R).
Если тип объединяет несколько спецификаций — секция на каждую спецификацию.

Бот только читает БД — данные не изменяются (в отличие от модуля
Статистика DashBoard_New, правки и drop_anomalies остаются в десктопе).
"""
from __future__ import annotations

import datetime
import logging
import statistics
import unicodedata
from typing import Optional

import db
from config import SETTINGS
from protocol_service import (build_archive_spc_map, load_spec_row,
                              resolve_param_column, search_msk_variants)
from spec_resolver import _keys

log = logging.getLogger(__name__)

STAT_FIELDS = ("Fr", "Fs", "FL", "R", "C0", "C1", "L1", "Q")
# параметры по умолчанию, если пользователь не задал параметр: F/R
DEFAULT_FIELDS = ("Fr", "R")
_MAX_ROWS = 2000
_MAX_OUTLIERS_SHOWN = 10
_MAX_SECTIONS = 10
_MIN_VALUES_FOR_DENSITY = 5


def _norm_name(s) -> str:
    s = unicodedata.normalize("NFKC", str(s or "")).casefold()
    return s.strip()


def _to_float(v) -> Optional[float]:
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- тип (NameR)
def resolve_type_specs(rtype: str) -> dict:
    """Спецификации типа резонатора (NameR): {'names': [...], 'type': ...}."""
    q = (rtype or "").strip()
    if not q:
        return {"error": "Тип резонаторов не указан"}
    try:
        rows = db.fetchall(
            f"SELECT `Name`, `Text`, `NameR` FROM `{SETTINGS.spec_table}` "
            "WHERE `Name` IS NOT NULL")
    except Exception as e:                              # noqa: BLE001
        return db.db_error(e)
    q_keys = _keys(q)
    names: list[str] = []
    matched: set[str] = set()
    for r in rows or []:
        name = str(r.get("Name") or "").strip()
        nr = str(r.get("NameR") or "").strip()
        if not name or not nr:
            continue
        nr_keys = _keys(nr)
        hit = bool(nr_keys & q_keys) or any(
            k.startswith(qk) or qk.startswith(k)
            for k in nr_keys for qk in q_keys if k and qk)
        if not hit:
            continue
        matched.add(nr)
        names.append(name)
        text = str(r.get("Text") or "").strip()
        if text:
            names.append(text)
    if not names:
        return {"error": f"Спецификаций типа {q!r} не найдено",
                "hint": "Проверьте тип: «статистика тип РК450 за 2024». "
                        "Список типов: «список спецификаций <тип>»"}
    return {"names": names, "type": " / ".join(sorted(matched))}


# ------------------------------------------------------------------- выборка
def _fetch_rows(msk: Optional[str], numbers: Optional[list[str]],
                measure_id: Optional[int], spc: Optional[str] = None,
                spc_names: Optional[list[str]] = None,
                date_from: Optional[str] = None,
                date_to: Optional[str] = None) -> dict:
    """Строки psidata (ПСИ-замеры) с фолбэком по МСК и фильтрами периода."""
    cond, params = [], {}
    if msk:
        cond.append("`MSK` = :msk")
        params["msk"] = msk
    if spc:
        cond.append("(`Spc` = :spc OR `Spc` = :spc_text)")
        params["spc"] = spc
        spec_row = load_spec_row(spc)
        params["spc_text"] = str((spec_row or {}).get("Text") or spc)
    if spc_names:
        uniq = sorted({n for n in spc_names if n})
        ph = ", ".join(f":sp{i}" for i in range(len(uniq)))
        cond.append(f"`Spc` IN ({ph})")
        for i, n in enumerate(uniq):
            params[f"sp{i}"] = n
    if measure_id:
        cond.append("COALESCE(`Measure_ID`, 0) = :mid")
        params["mid"] = int(measure_id)
    if numbers:
        ph = ", ".join(f":n{i}" for i in range(len(numbers)))
        cond.append(f"UPPER(TRIM(`N`)) IN ({ph})")
        for i, n in enumerate(numbers):
            params[f"n{i}"] = str(n).strip().upper()
    if date_from:
        cond.append("`Date` >= :date_from")
        params["date_from"] = date_from
    if date_to:
        cond.append("`Date` < :date_to")
        params["date_to"] = date_to
    where = " WHERE " + " AND ".join(cond) if cond else ""
    sql = (f"SELECT * FROM `{SETTINGS.psidata_table}`{where} "
           f"ORDER BY `N` LIMIT :limit")
    params["limit"] = _MAX_ROWS
    try:
        rows = db.fetchall(sql, params)
    except Exception as e:                              # noqa: BLE001
        return db.db_error(e)
    if not rows and msk and not numbers and not measure_id and not spc \
            and not spc_names and not date_from and not date_to:
        variants = search_msk_variants(msk)
        if len(variants) > 1:
            return {"error": f"Подстрока «{msk}» соответствует нескольким МСК",
                    "msk_variants": variants,
                    "hint": "Укажите МСК точнее, например: "
                            f"«статистика мск {variants[0]}»"}
        if variants:
            params["msk"] = variants[0]
            rows = db.fetchall(sql, params)
    if not rows:
        return {"error": "В psidata нет записей для заданных условий",
                "hint": "Пример: статистика мск 456, статистика тип РК450 "
                        "за 2024, статистика JN4450-JN4455"}
    return {"rows": rows}


def _choose_measures(rows: list[dict]) -> Optional[list[dict]]:
    """Несколько замеров у МСК без указания конкретного -> предложить выбор."""
    measures: dict[int, dict] = {}
    for r in rows:
        mid = r.get("Measure_ID") or 0
        item = measures.setdefault(int(mid), {"measure_id": int(mid) or None,
                                              "date": "", "count": 0,
                                              "numbers": []})
        item["count"] += 1
        item["date"] = item["date"] or str(r.get("Date") or "")[:16]
        n = str(r.get("N") or "").strip()
        if n:
            item["numbers"].append(n)
    if len(measures) <= 1 or any(m["measure_id"] is None for m in measures.values()):
        # один замер или замеры без Measure_ID — считаем агрегат без выбора
        return None
    return sorted(measures.values(), key=lambda m: m["measure_id"])


def _param_stats(values: list[float], vmin, vmax, rnd: Optional[int]) -> dict:
    """Статистика по одному параметру (аналог get_archive_statistics + IQR)."""
    n = len(values)
    res = {
        "n": n,
        "min": min(values) if values else None,
        "max": max(values) if values else None,
        "mean": statistics.fmean(values) if values else None,
        "median": statistics.median(values) if values else None,
        "stdev": statistics.stdev(values) if n > 1 else None,
        "q1": None, "q3": None,
        "outliers": [],
        "out_norm": 0,
        "values": list(values),
    }
    if vmin is not None:
        res["out_norm"] += sum(1 for v in values if v < float(vmin))
    if vmax is not None:
        res["out_norm"] += sum(1 for v in values if v > float(vmax))
    if n >= 4:
        try:
            q1, q2, q3 = statistics.quantiles(values, n=4)
        except statistics.StatisticsError:
            q1 = q3 = None
        res["q1"], res["q3"] = q1, q3
        if q1 is not None and q3 is not None and q3 > q1:
            iqr = q3 - q1
            lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
            res["outliers"] = [v for v in values if v < lo or v > hi]
    if rnd is not None:
        for key in ("min", "max", "mean", "median", "stdev", "q1", "q3"):
            v = res[key]
            if v is not None:
                res[key] = round(v, int(rnd))
        res["outliers"] = [round(v, int(rnd)) for v in res["outliers"]]
    return res


def _load_field_map() -> dict[str, str]:
    """Parameter -> Field из psidata_map_table."""
    try:
        return {
            str(r["Parameter"]): str(r["Field"])
            for r in db.fetchall(
                f"SELECT `Parameter`, `Field` FROM `{SETTINGS.psidata_map_table}`")
            if r.get("Parameter") and r.get("Field")
        }
    except Exception as e:                              # noqa: BLE001
        log.warning("psidata_map_table: %s", e)
        return {}


# Поле psidata -> возможные имена параметра в спецификации (как
# spc_parameters_list в Statistik/Data.py DashBoard_New: Fr/Fs/FL -> F,
# C1 -> Cq, L -> L).
_FIELD_PARAM_ALIASES = {
    "fr": {"f"}, "fs": {"f"}, "fl": {"f"},
    "f": {"fr"},
    "c1": {"cq"}, "cq": {"c1"},
    "l1": {"l"}, "l": {"l1"},
}


def _field_variants(field: str) -> set[str]:
    """Имя поля + алиасы имени параметра спецификации."""
    n = _norm_name(field)
    return {n} | _FIELD_PARAM_ALIASES.get(n, set())


def _section_stats(rows: list[dict], fields: Optional[list[str]],
                   field_map: dict[str, str]) -> dict:
    """Статистика одной группы строк (одна спецификация)."""
    first = rows[0]
    spc_raw = str(first.get("Spc") or "")
    spec_row = load_spec_row(spc_raw)
    spc_name = str((spec_row or {}).get("Name") or spc_raw)
    spc_map = build_archive_spc_map(spec_row)
    if not spc_map:
        return {"error": f"Не удалось получить нормы спецификации {spc_name or '—'}",
                "hint": "Проверьте название: спецификация <код>"}

    want: Optional[set[str]] = None
    if fields:
        want = set().union(*(_field_variants(f) for f in fields))
    else:
        # по умолчанию F/R; если в спецификации таких нет — все параметры
        avail = {_norm_name(i["Parameter"]) for i in spc_map}
        want = set().union(*(_field_variants(f) for f in DEFAULT_FIELDS))
        if not (avail & want):
            want = None

    columns = list(first.keys())
    stats: dict[str, dict] = {}
    order: list[str] = []
    for item in spc_map:
        param = item["Parameter"]
        if want is not None and _norm_name(param) not in want:
            continue
        col = resolve_param_column(columns, field_map, param, item)
        if col is None:
            continue
        values = []
        for r in rows:
            f = _to_float(r.get(col))
            if f is not None:
                values.append(f)
        if not values:
            continue
        order.append(param)
        stats[param] = _param_stats(values, item.get("Min"), item.get("Max"),
                                    item.get("Round"))
        stats[param]["norm_min"] = item.get("Min")
        stats[param]["norm_max"] = item.get("Max")

    if want and not stats:
        known = ", ".join(sorted({i["Parameter"] for i in spc_map}))
        return {"error": f"Параметры {', '.join(fields or [])} не найдены "
                         f"в спецификации {spc_name or '—'}",
                "hint": f"Доступные параметры: {known}" if known else None}
    if not stats:
        return {"error": "Нет числовых значений ни по одному параметру"}

    good = sum(1 for r in rows
               if str(r.get("Status2") or "").strip().lower() == "good")
    msk_count = len({str(r.get("MSK") or "").strip() for r in rows} - {""})
    return {
        "spc": spc_name,
        "measure_id": first.get("Measure_ID") or None,
        "date": str(first.get("Date") or "")[:16],
        "msk_count": msk_count,
        "records": len(rows),
        "good": good,
        "bad": len(rows) - good,
        "numbers": [n for n in (str(r.get("N") or "").strip() for r in rows) if n],
        "order": order,
        "stats": stats,
    }


def compute_stats(msk: Optional[str] = None,
                  numbers: Optional[list[str]] = None,
                  measure_id: Optional[int] = None,
                  field: Optional[str] = None,
                  fields: Optional[list[str]] = None,
                  spc: Optional[str] = None,
                  rtype: Optional[str] = None,
                  date_from: Optional[str] = None,
                  date_to: Optional[str] = None) -> dict:
    """
    Статистика ПСИ-измерений по параметрам спецификации.

    Выборка: МСК / номера резонаторов / ID замера / спецификация /
    тип резонаторов (NameR), опционально за период (date_from..date_to,
    date_to не включается). Без указания параметров считаются F/R.
    Тип из нескольких спецификаций -> секция на каждую спецификацию.
    """
    want_fields = [f for f in (fields or ([field] if field else [])) if f]
    if not msk and not numbers and not measure_id and not spc and not rtype:
        return {"error": "Нужны МСК, номера резонаторов, ID замера, "
                         "спецификация или тип резонаторов",
                "hint": "Пример: статистика мск 456, статистика тип РК450 "
                        "за 2024, статистика JN4450-JN4460, "
                        "статистика по спецификации РК507-98,415М-220"}
    spc_names: Optional[list[str]] = None
    type_name: Optional[str] = None
    if rtype:
        t = resolve_type_specs(rtype)
        if t.get("error"):
            return t
        spc_names = t["names"]
        type_name = t["type"]
    res = _fetch_rows(msk, numbers, measure_id, spc=spc, spc_names=spc_names,
                      date_from=date_from, date_to=date_to)
    if res.get("error"):
        return res
    rows: list[dict] = res["rows"]
    period = bool(date_from or date_to)
    if measure_id is None and not spc and not rtype and not period:
        measures = _choose_measures(rows)
        if measures:
            return {"choose_measures": measures, "msk": msk,
                    "hint": "Укажите номер замера — статистика считается по "
                            "одному замеру, чтобы не смешивать разные даты"}

    field_map = _load_field_map()
    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(str(r.get("Spc") or "").strip(), []).append(r)
    sections: list[dict] = []
    errors: list[str] = []
    hints: list[str] = []
    for spc_raw in list(grouped)[:_MAX_SECTIONS]:
        sec = _section_stats(grouped[spc_raw], want_fields, field_map)
        if sec.get("error"):
            errors.append(sec["error"])
            if sec.get("hint"):
                hints.append(sec["hint"])
            continue
        sections.append(sec)
    if len(grouped) > _MAX_SECTIONS:
        errors.append(f"Показаны первые {_MAX_SECTIONS} спецификаций из "
                      f"{len(grouped)}")
    if not sections:
        if len(errors) == 1:
            out = {"error": errors[0]}
            if hints:
                out["hint"] = hints[0]
            return out
        return {"error": "Не удалось рассчитать статистику",
                "hint": " | ".join(errors[:3])}

    records = sum(s["records"] for s in sections)
    return {
        # МСК показываем, только если пользователь его задал
        "msk": msk or "",
        "rtype": type_name or rtype,
        "period_from": date_from,
        "period_to": _shift_day(date_to),
        "sections": sections,
        "records": records,
        "truncated": len(rows) >= _MAX_ROWS,
        "notes": errors or None,
    }


def _shift_day(date_to: Optional[str]) -> Optional[str]:
    """date_to (исключающая граница) -> включающая дата для вывода."""
    if not date_to:
        return None
    try:
        d = datetime.date.fromisoformat(date_to)
    except ValueError:
        return date_to
    return (d - datetime.timedelta(days=1)).isoformat()


def format_period(period_from: Optional[str], period_to: Optional[str]) -> str:
    if not period_from and not period_to:
        return ""
    fr = period_from or "…"
    to = period_to or "наст."
    return f"{fr} — {to}"


def format_stats_message(res: dict) -> str:
    """Таблица статистики для чата (моноширинная, в code fence)."""
    if res.get("error"):
        return f"[ERR] {res['error']}"
    title = "*Статистика измерений (ПСИ)*"
    head_parts = []
    if res.get("rtype"):
        head_parts.append(f"Тип: {res['rtype']}")
    if res.get("msk"):
        head_parts.append(f"МСК: {res['msk']}")
    period = format_period(res.get("period_from"), res.get("period_to"))
    if period:
        head_parts.append(f"Период: {period}")
    lines = [title]
    if head_parts:
        lines.append(" | ".join(head_parts))
    lines.append(f"Записей всего: {res.get('records')}"
                 + (" (выборка ограничена)" if res.get("truncated") else ""))
    for sec in res.get("sections") or []:
        lines.append("")
        lines.extend(_format_section(sec))
    notes = res.get("notes")
    if notes:
        lines.append("")
        for n in notes:
            lines.append(f"· {n}")
    lines.append("")
    lines.append("Замер: ПСИ (psidata). Выбросы — по IQR (1.5x), "
                 "вне норм — относительно Min/Max спецификации. "
                 "Без параметра считаются F/R.")
    return "\n".join(lines)


def _fmt(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        if abs(v) >= 10000:
            return f"{v:,.0f}".replace(",", " ")
        return f"{v:g}"
    return str(v)


def _format_section(sec: dict) -> list[str]:
    lines = []
    sub = [f"Спецификация: {sec.get('spc') or '—'}"]
    if sec.get("measure_id"):
        sub.append(f"Замер: {sec['measure_id']}")
    if sec.get("date"):
        sub.append(f"Дата: {sec['date']}")
    if sec.get("msk_count", 0) > 1:
        sub.append(f"МСК в выборке: {sec['msk_count']}")
    lines.append(" | ".join(sub))
    lines.append(f"Записей: {sec.get('records')} "
                 f"(годных {sec.get('good')}, брак {sec.get('bad')})")
    lines.append("```")
    headers = ["Параметр", "N", "Мин", "Макс", "Среднее", "Медиана",
               "СтОткл", "Вне норм", "Выбросы IQR"]
    rows = []
    for param in sec.get("order") or []:
        s = sec["stats"][param]
        norms = ""
        if s.get("norm_min") is not None or s.get("norm_max") is not None:
            norms = f" [{_fmt(s.get('norm_min'))}…{_fmt(s.get('norm_max'))}]"
        outliers = ", ".join(_fmt(v) for v in s["outliers"][:_MAX_OUTLIERS_SHOWN])
        if len(s["outliers"]) > _MAX_OUTLIERS_SHOWN:
            outliers += f" (+{len(s['outliers']) - _MAX_OUTLIERS_SHOWN})"
        rows.append([
            f"{param}{norms}", str(s["n"]), _fmt(s["min"]), _fmt(s["max"]),
            _fmt(s["mean"]), _fmt(s["median"]), _fmt(s["stdev"]),
            str(s["out_norm"]), outliers or "—",
        ])
    lines.extend(_aligned_table(headers, rows))
    lines.append("```")
    return lines


def _aligned_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    """Моноширинная таблица с │-разделителями (для code fence)."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))

    def line(cells: list[str]) -> str:
        return " │ ".join(str(c).ljust(widths[i]) if i < len(cells) else ""
                          for i, c in enumerate(cells)).rstrip()

    out = [line(headers), "─┼─".join("─" * w for w in widths)]
    out.extend(line(r) for r in rows)
    return out
