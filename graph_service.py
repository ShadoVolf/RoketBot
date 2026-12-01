"""
Графики по замерам одного резонатора (аналог ResonatorGraph в DashBoard_New):
ТЧХ (F со сдвигом к T_ref) и R — сопротивление (без сдвига, Ом).

Данные — psidatatemp (Temp по X, параметр по Y), аппроксимация — полином
степени `polinom` из specification (poly_fit/poly_val), T_ref — Tnastr
(по умолчанию 25), границы [A, B] — фактический диапазон температур замера.
"""
from __future__ import annotations

import logging
import math
from typing import Optional

from config import SETTINGS

log = logging.getLogger(__name__)

COLOR_POINTS = (220, 30, 30)     # красный, как в ResonatorGraph.constants
COLOR_APPROX = (0, 160, 0)       # зелёный
COLORS = [
    (220, 30, 30), (30, 160, 30), (40, 40, 220), (220, 180, 30),
    (30, 180, 180), (200, 40, 180), (220, 130, 40), (140, 60, 200),
    (0, 130, 130), (140, 140, 40), (140, 30, 30), (0, 110, 0),
]

T_REF_DEFAULT = 25.0
DEGREE_DEFAULT = 3


def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _spec_params(spc: Optional[str]) -> tuple[float, int]:
    """(T_ref, degree) из specification: Tnastr и polinom."""
    t_ref, degree = T_REF_DEFAULT, DEGREE_DEFAULT
    if not spc:
        return t_ref, degree
    try:
        import db
        rows = db.fetchall(
            "SELECT `Tnastr`, `polinom` FROM `specification` "
            "WHERE `Name` = :s LIMIT 1",
            {"s": spc})
    except Exception as e:
        log.warning("specification %r: %s", spc, e)
        return t_ref, degree
    if not rows:
        return t_ref, degree
    v = _to_float(rows[0].get("Tnastr"))
    if v is not None:
        t_ref = v
    d = rows[0].get("polinom")
    try:
        d = int(d)
    except (TypeError, ValueError):
        d = 0
    if d > 0:
        degree = d
    return t_ref, degree


def _poly_fit(xs, ys, degree: int):
    """Аналог polynomial.poly_fit (numpy lstsq)."""
    import numpy as np
    coeffs = np.polyfit(np.asarray(xs, dtype=float),
                        np.asarray(ys, dtype=float), degree)
    return coeffs


def _poly_val(coeffs, xs):
    import numpy as np
    return np.polyval(coeffs, np.asarray(xs, dtype=float))


# Метаданные параметров графика — как ResonatorGraph.constants.PARAMETERS:
# F/FL отображаются со сдвигом к T_ref, остальные — в абсолютных значениях.
_PARAM_META = {
    "F": {"name": "ТЧХ", "caption": "ТЧХ",
          "ylabel": "F (без нагрузки), ppm", "shift": True},
    "R": {"name": "R (сопротивление)", "caption": "R",
          "ylabel": "R, Ом", "shift": False},
}


def build_tchx(measure_id: int, numbers: Optional[list[str]] = None) -> dict:
    """
    Серии ТЧХ (F) для всех замеров номера: точки + аппроксимация,
    как GraphController.build_points/build_approximation.
    """
    return _build_graph(measure_id, numbers, "F")


def build_r(measure_id: int, numbers: Optional[list[str]] = None) -> dict:
    """
    Серии R (сопротивление, Ом) — как ResonatorGraph для параметра R:
    без сдвига к T_ref.
    """
    return _build_graph(measure_id, numbers, "R")


def _build_graph(measure_id: int, numbers: Optional[list[str]],
                 param: str = "F") -> dict:
    meta = _PARAM_META.get(param) or _PARAM_META["F"]
    import protocol_service

    temps = protocol_service.load_temperatures(measure_id, numbers)
    if not temps:
        return {
            "error": f"В psidatatemp нет точек для замера {measure_id}"
                     + (f" (номера: {', '.join(numbers)})" if numbers else ""),
            "hint": "Проверьте номер резонатора и ID замера",
        }

    spc = ""
    try:
        import db
        row = db.fetchall(
            f"SELECT `Spc`, `MSK` FROM `{SETTINGS.psidata_table}` "
            "WHERE `Measure_ID` = :m LIMIT 1",
            {"m": int(measure_id)})
        if row:
            spc = str(row[0].get("Spc") or "")
            msk = str(row[0].get("MSK") or "")
        else:
            msk = ""
    except Exception as e:
        log.warning("psidata (замер %s): %s", measure_id, e)
        msk = ""
    t_ref, degree = _spec_params(spc)

    by_number: dict[str, list[dict]] = {}
    for r in temps:
        n = str(r.get("N") or "").strip()
        if n:
            by_number.setdefault(n, []).append(r)

    series: list[dict] = []
    used = 0
    all_bad = 0
    for n, points in sorted(by_number.items()):
        pairs = []
        for p in points:
            t = _to_float(p.get("Temp"))
            v = _to_float(p.get(param))
            if t is None or v is None:
                continue
            pairs.append((t, v))
        if not pairs:
            continue
        xs = [p[0] for p in pairs]
        if meta["shift"]:
            ref_val = min(pairs, key=lambda pf: abs(pf[0] - t_ref))[1]
            ys = [v - ref_val for _, v in pairs]
        else:
            ys = [v for _, v in pairs]
        if len(xs) < 2:
            all_bad += 1
            continue

        color = COLORS[used % len(COLORS)]
        series.append({"label": f"N{n}", "xs": xs, "ys": ys,
                       "color": color, "kind": "scatter"})
        try:
            deg = min(degree, len(xs) - 1)
            coeffs = _poly_fit(xs, ys, deg)
            a, b = min(xs), max(xs)
            n_pts = 200
            step = (b - a) / (n_pts - 1) if b > a else 1.0
            gx = [a + step * i for i in range(n_pts)]
            gy = _poly_val(coeffs, gx).tolist()
            series.append({"label": f"N{n} аппрокс.", "xs": gx, "ys": gy,
                           "color": COLOR_APPROX, "kind": "line"})
        except Exception as e:
            log.warning("аппроксимация N%s (замер %s): %s", n, measure_id, e)
        used += 1

    if not series:
        return {"error": f"Нет корректных точек (Temp/{param}) для замера "
                         f"{measure_id}"}
    if all_bad:
        log.info("%s замер %s: пропущено номеров без точек: %d",
                 meta["caption"], measure_id, all_bad)

    nums = sorted(by_number)
    title = (f"{meta['name']} {' | '.join('N' + n for n in nums[:5])}"
             + ("…" if len(nums) > 5 else "")
             + f"   ID замера {measure_id}")
    if msk:
        title += f"   МСК {msk}"

    measured: dict = {}
    try:
        measured = protocol_service.measured_values(measure_id, numbers)
    except Exception as e:
        log.warning("measured_values (замер %s): %s", measure_id, e)

    return {
        "title": title,
        "xlabel": "T, °C",
        "ylabel": meta["ylabel"],
        "series": series,
        "spc": spc,
        "msk": msk,
        "measure_id": int(measure_id),
        "numbers": nums,
        "t_ref": t_ref,
        "degree": degree,
        "measured": measured,
        "caption": (f"{meta['caption']}: замер {measure_id}"
                    + (f", МСК {msk}" if msk else "")
                    + f", номер(а): {', '.join(nums[:8])}"
                    + ("…" if len(nums) > 8 else "")),
    }
