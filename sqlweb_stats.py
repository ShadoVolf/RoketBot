"""Статистика по данным SQL-запроса (SQL-режим).

Считает описательную статистику по числовым колонкам результата SELECT
(или по заданной колонке): N, сумма, мин/макс, среднее, медиана, квартили,
СКО, дисперсия, CV, выбросы IQR — как stats_service по замерам, но по
любым данным, полученным с Sql-web-client.

Формат ответа — моноширинная таблица для чата (как format_query_result);
колонок с мусором (не-числовыми значениями) в расчёт не берём.
"""
from __future__ import annotations

import logging
import math
from typing import Optional

log = logging.getLogger(__name__)

MAX_COLUMNS = 12          # колонок в одной сводке
MAX_VALUES = 100000       # значений на колонку (защита от огромных выборок)
MIN_VALUES = 2            # меньше — статистика по колонке не считается


def _to_float(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return float(v)
        s = str(v).strip().replace(",", ".")
        return float(s) if s else None
    except (TypeError, ValueError):
        return None


def _column_values(res: dict, col: str) -> list[float]:
    cols = [str(c) for c in (res.get("columns") or [])]
    if col not in cols:
        return []
    idx = cols.index(col)
    out = []
    for r in (res.get("rows") or [])[:MAX_VALUES]:
        v = _to_float(r[idx]) if idx < len(r) else None
        if v is not None:
            out.append(v)
    return out


def _percentile(sorted_vals: list[float], q: float) -> float:
    """Перцентиль методом линейной интерполяции (как numpy default)."""
    if not sorted_vals:
        return float("nan")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_vals[int(pos)]
    return sorted_vals[lo] + (pos - lo) * (sorted_vals[hi] - sorted_vals[lo])


def column_stats(values: list[float]) -> dict:
    """Статистика одной колонки. Значения должны быть числами."""
    n = len(values)
    if n < MIN_VALUES:
        return {"n": n}
    vs = sorted(values)
    total = sum(vs)
    mean = total / n
    if n > 1:
        var = sum((v - mean) ** 2 for v in vs) / (n - 1)
    else:
        var = 0.0
    sd = math.sqrt(var)
    q1 = _percentile(vs, 0.25)
    q2 = _percentile(vs, 0.5)
    q3 = _percentile(vs, 0.75)
    iqr = q3 - q1
    # выбросы по Тьюки: за 1.5 IQR от квартилей
    lo_fence = q1 - 1.5 * iqr
    hi_fence = q3 + 1.5 * iqr
    outliers = [v for v in vs if v < lo_fence or v > hi_fence]
    return {
        "n": n, "sum": total, "min": vs[0], "max": vs[-1],
        "mean": mean, "median": q2, "q1": q1, "q3": q3, "iqr": iqr,
        "sd": sd, "var": var,
        "cv": (sd / mean * 100.0) if mean else None,
        "outliers": len(outliers),
        "outlier_min": outliers[0] if outliers else None,
        "outlier_max": outliers[-1] if outliers else None,
    }


def _fmt(v, digits: int = 6) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        if v == int(v) and abs(v) < 1e15:
            return f"{int(v)}"
        return f"{v:.{digits}g}"
    return str(v)


def _numeric_columns(res: dict) -> list[str]:
    """Колонки, где достаточно числовых значений (>= 80% непустых)."""
    cols = [str(c) for c in (res.get("columns") or [])]
    rows = res.get("rows") or []
    if not cols or not rows:
        return []
    out = []
    for idx, col in enumerate(cols):
        good = 0
        for r in rows:
            v = _to_float(r[idx]) if idx < len(r) else None
            if v is not None:
                good += 1
        if good >= max(3, int(len(rows) * 0.8)):
            out.append(col)
    return out


def compute(res: dict, column: str = "", max_columns: int = MAX_COLUMNS
            ) -> dict:
    """Статистика по результату SELECT.

    column задана и числовая — только она; иначе — все числовые колонки
    (до max_columns). Возвращает {'columns': {имя: stats}, 'skipped': …}
    или {'error'}.
    """
    cols = [str(c) for c in (res.get("columns") or [])]
    rows = res.get("rows") or []
    if not rows:
        return {"error": "Запрос не вернул строк — статистика не считается."}
    low = {c.lower(): c for c in cols}
    target = low.get((column or "").strip().lower())
    if column and not target:
        return {"error": f"Колонки «{column}» нет в результате "
                f"({', '.join(cols)})."}
    numeric = _numeric_columns(res)
    if column:
        if target not in numeric:
            vals = _column_values(res, target)
            return {"error": f"Колонка «{target}» не числовая "
                    f"(числовых значений: {len(vals)} из {len(rows)})."}
        names = [target]
    else:
        if not numeric:
            return {"error": "В результате нет числовых колонок "
                    f"({', '.join(cols)})."}
        names = numeric[:max_columns]
    out: dict[str, dict] = {}
    for name in names:
        vals = _column_values(res, name)
        st = column_stats(vals)
        if st.get("n", 0) >= MIN_VALUES:
            out[name] = st
    if not out:
        return {"error": f"Ни в одной колонке нет {MIN_VALUES}+ числовых "
                "значений — статистика не считается."}
    skipped = [c for c in cols if c not in out
               and c in (numeric if not column else [])]
    return {"columns": out, "all_columns": cols, "skipped": skipped,
            "row_count": len(rows)}


def format_stats(calc: dict, title: str, sql: str = "") -> str:
    """Таблица статистики для чата (моноширинная, как у `sql запрос`)."""
    lines = [title]
    if sql:
        lines.append("SQL: " + " ".join(sql.split())[:120])
    lines.append("")
    header = ["колонка", "N", "мин", "макс", "среднее", "медиана", "СКО",
              "CV%", "Q1", "Q3", "выбр."]
    rows = []
    for name, st in (calc.get("columns") or {}).items():
        rows.append([name[:24], str(st["n"]),
                     _fmt(st["min"]), _fmt(st["max"]), _fmt(st["mean"]),
                     _fmt(st["median"]), _fmt(st["sd"]),
                     _fmt(st["cv"]), _fmt(st["q1"]), _fmt(st["q3"]),
                     str(st["outliers"])])
    widths = [max(len(header[i]), *(len(r[i]) for r in rows))
              for i in range(len(header))]
    lines.append("  ".join(h.ljust(w) for h, w in zip(header, widths)))
    lines.append("  ".join("-" * w for w in widths))
    for r in rows:
        lines.append("  ".join(v.ljust(w) for v, w in zip(r, widths)))
    extra = []
    if calc.get("skipped"):
        extra.append("без статистики: " + ", ".join(calc["skipped"][:8]))
    if extra:
        lines.append("")
        lines.extend(extra)
    lines.append("")
    lines.append(f"Строк в выборке: {calc.get('row_count')}. "
                 "Выбросы — за 1.5×IQR от квартилей (Тьюки).")
    return "\n".join(lines)


def format_column_detail(st: dict, name: str, title: str) -> str:
    """Подробная статистика одной колонки (для `sql статистика ... по col`)."""
    lines = [title, "", f"Колонка: {name}"]
    pairs = [
        ("N", st["n"]), ("Сумма", _fmt(st.get("sum"))),
        ("Мин", _fmt(st.get("min"))), ("Макс", _fmt(st.get("max"))),
        ("Среднее", _fmt(st.get("mean"))),
        ("Медиана", _fmt(st.get("median"))),
        ("Q1 (25%)", _fmt(st.get("q1"))), ("Q3 (75%)", _fmt(st.get("q3"))),
        ("IQR", _fmt(st.get("iqr"))),
        ("СтОткл (СКО)", _fmt(st.get("sd"))),
        ("Дисперсия", _fmt(st.get("var"))),
        ("CV, %", _fmt(st.get("cv"))),
        ("Выбросы (1.5×IQR)", st.get("outliers")),
    ]
    if st.get("outliers"):
        pairs.append(("Диапазон выбросов",
                      f"{_fmt(st.get('outlier_min'))}.."
                      f"{_fmt(st.get('outlier_max'))}"))
    for k, v in pairs:
        lines.append(f"  {k}: {v}")
    return "\n".join(lines)
