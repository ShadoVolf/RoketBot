"""
Расчёт статистики измерений — аналог get_stat / get_archive_statistics
из Assistant + Statistik (DashBoard_New).

Источник данных — psidata (те же таблицы, что у протоколов). По каждому
параметру спецификации считается: N, годных/брак по нормам Min/Max,
Min/Max, среднее, медиана, СтОткл, выбросы по IQR (1.5x).

Бот только читает БД — данные не изменяются (в отличие от модуля
Статистика DashBoard_New, правки и drop_anomalies остаются в десктопе).
"""
from __future__ import annotations

import logging
import statistics
import unicodedata
from typing import Optional

import db
from config import SETTINGS
from protocol_service import (build_archive_spc_map, load_spec_row,
                              resolve_param_column, search_msk_variants)

log = logging.getLogger(__name__)

STAT_FIELDS = ("Fr", "Fs", "FL", "R", "C0", "C1", "L1", "Q")
_MAX_ROWS = 2000
_MAX_OUTLIERS_SHOWN = 10


def _norm_name(s) -> str:
    s = unicodedata.normalize("NFKC", str(s or "")).casefold()
    return s.strip()


def _to_float(v) -> Optional[float]:
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _fetch_rows(msk: Optional[str], numbers: Optional[list[str]],
                measure_id: Optional[int],
                spc: Optional[str] = None) -> dict:
    """Строки psidata с подстрочным фолбэком по МСК (как collect_measurements)."""
    cond, params = [], {}
    if msk:
        cond.append("`MSK` = :msk")
        params["msk"] = msk
    if spc:
        cond.append("(`Spc` = :spc OR `Spc` = :spc_text)")
        params["spc"] = spc
        spec_row = load_spec_row(spc)
        params["spc_text"] = str((spec_row or {}).get("Text") or spc)
    if measure_id:
        cond.append("COALESCE(`Measure_ID`, 0) = :mid")
        params["mid"] = int(measure_id)
    if numbers:
        ph = ", ".join(f":n{i}" for i in range(len(numbers)))
        cond.append(f"UPPER(TRIM(`N`)) IN ({ph})")
        for i, n in enumerate(numbers):
            params[f"n{i}"] = str(n).strip().upper()
    where = " WHERE " + " AND ".join(cond) if cond else ""
    sql = (f"SELECT * FROM `{SETTINGS.psidata_table}`{where} "
           f"ORDER BY `N` LIMIT :limit")
    params["limit"] = _MAX_ROWS
    try:
        rows = db.fetchall(sql, params)
    except Exception as e:                              # noqa: BLE001
        return db.db_error(e)
    if not rows and msk and not numbers and not measure_id and not spc:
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
        return {"error": "В psidata нет записей для заданных МСК/номеров",
                "hint": "Пример: статистика мск 456, статистика JN4450-JN4455"}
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


def compute_stats(msk: Optional[str] = None,
                  numbers: Optional[list[str]] = None,
                  measure_id: Optional[int] = None,
                  field: Optional[str] = None,
                  spc: Optional[str] = None) -> dict:
    """Статистика по параметрам спецификации для МСК/номеров/замера.

    Без МСК/номеров, но со спецификацией (spc) — агрегат по всем МСК,
    где измеряли изделие этой спецификации (аналог load_spec + get_stat
    в модуле Статистика DashBoard_New).
    """
    if not msk and not numbers and not measure_id and not spc:
        return {"error": "Нужны МСК, номера резонаторов, ID замера "
                         "или спецификация",
                "hint": "Пример: статистика мск 456, статистика мск 456 FL, "
                        "статистика JN4450-JN4460, "
                        "статистика по спецификации РК507-98,415М-220"}
    res = _fetch_rows(msk, numbers, measure_id, spc=spc)
    if res.get("error"):
        return res
    rows: list[dict] = res["rows"]
    if measure_id is None and not spc:
        measures = _choose_measures(rows)
        if measures:
            return {"choose_measures": measures, "msk": msk,
                    "hint": "Укажите номер замера — статистика считается по "
                            "одному замеру, чтобы не смешивать разные даты"}

    first = rows[0]
    spc_raw = str(first.get("Spc") or "")
    spec_row = load_spec_row(spc_raw)
    spc_name = str((spec_row or {}).get("Name") or spc_raw)
    try:
        field_map = {
            str(r["Parameter"]): str(r["Field"])
            for r in db.fetchall(
                f"SELECT `Parameter`, `Field` FROM `{SETTINGS.psidata_map_table}`")
            if r.get("Parameter") and r.get("Field")
        }
    except Exception as e:                              # noqa: BLE001
        log.warning("psidata_map_table: %s", e)
        field_map = {}
    spc_map = build_archive_spc_map(spec_row)
    if not spc_map:
        return {"error": f"Не удалось получить нормы спецификации {spc_name or '—'}",
                "hint": "Проверьте название: спецификация <код>"}

    columns = list(first.keys())
    want = _norm_name(field) if field else None
    stats: dict[str, dict] = {}
    order: list[str] = []
    for item in spc_map:
        param = item["Parameter"]
        if want and _norm_name(param) != want:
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
        return {"error": f"Параметр {field!r} не найден в спецификации {spc_name or '—'}",
                "hint": f"Доступные параметры: {known}" if known else None}
    if not stats:
        return {"error": "Нет числовых значений ни по одному параметру"}

    good = sum(1 for r in rows
               if str(r.get("Status2") or "").strip().lower() == "good")
    msk_count = len({str(r.get("MSK") or "").strip() for r in rows} - {""})
    return {
        "msk": msk or str(first.get("MSK") or ""),
        "spc": spc_name,
        "measure_id": measure_id or (first.get("Measure_ID") or None),
        "date": str(first.get("Date") or "")[:16],
        "msk_count": msk_count,
        "records": len(rows),
        "good": good,
        "bad": len(rows) - good,
        "numbers": [n for n in (str(r.get("N") or "").strip() for r in rows) if n],
        "order": order,
        "stats": stats,
    }


def format_stats_message(res: dict) -> str:
    """Таблица статистики для чата."""
    if res.get("error"):
        return f"[ERR] {res['error']}"
    lines = [
        f"*Статистика измерений*",
        f"МСК: {res.get('msk') or '—'} | Спецификация: {res.get('spc') or '—'}"
        + (f" | Замер: {res['measure_id']}" if res.get("measure_id") else ""),
    ]
    if res.get("msk_count", 0) > 1:
        lines[1] += f" | МСК в выборке: {res['msk_count']}"
    lines.append(
        f"Дата: {res.get('date') or '—'} | Записей: {res.get('records')} "
        f"(годных {res.get('good')}, брак {res.get('bad')})")
    lines.append("")
    headers = ["Параметр", "N", "Мин", "Макс", "Среднее", "Медиана",
               "СтОткл", "Вне норм", "Выбросы IQR"]
    rows = []
    for param in res.get("order") or []:
        s = res["stats"][param]

        def fmt(v):
            if v is None:
                return "—"
            if isinstance(v, float):
                if abs(v) >= 10000:
                    return f"{v:,.0f}".replace(",", " ")
                return f"{v:g}"
            return str(v)

        norms = ""
        if s.get("norm_min") is not None or s.get("norm_max") is not None:
            norms = f" [{fmt(s.get('norm_min'))}…{fmt(s.get('norm_max'))}]"
        outliers = ", ".join(fmt(v) for v in s["outliers"][:_MAX_OUTLIERS_SHOWN])
        if len(s["outliers"]) > _MAX_OUTLIERS_SHOWN:
            outliers += f" (+{len(s['outliers']) - _MAX_OUTLIERS_SHOWN})"
        rows.append([
            f"{param}{norms}", str(s["n"]), fmt(s["min"]), fmt(s["max"]),
            fmt(s["mean"]), fmt(s["median"]), fmt(s["stdev"]),
            str(s["out_norm"]), outliers or "—",
        ])
    lines.extend(_aligned_table(headers, rows))
    lines.append("")
    lines.append("Выбросы — по IQR (1.5x), вне норм — относительно Min/Max "
                 "спецификации.")
    return "\n".join(lines)


def _aligned_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    """Простая monospace-таблица (как _aligned_table в spec_service)."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))

    def line(cells: list[str]) -> str:
        return "  ".join(str(c).ljust(widths[i]) for i, c in enumerate(cells)).rstrip()

    out = [line(headers), "  ".join("-" * w for w in widths)]
    out.extend(line(r) for r in rows)
    return out
