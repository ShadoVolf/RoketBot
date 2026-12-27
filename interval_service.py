"""Температурные интервалы спецификаций (только чтение).

Модель данных DashBoard_New (PSI_Specification/Temperature_profile):
  * `temperatureprofile` — профиль интервала:
      Name, Temperatures (точки через пробел: "-30 -25 ... 60"),
      IntervalName, code;
  * `profiledata` — точки профиля: N, Temperature, Time (выдержка);
  * спецификация (`specification`): колонки `Profile` (имя профиля)
    и `IntervalName`.

Бот отвечает таблицей со всеми температурными точками интервала.
"""
from __future__ import annotations

import logging
import re
from typing import Optional

import db
from config import SETTINGS
from spec_resolver import _keys

log = logging.getLogger(__name__)


def _parse_points(temperatures_str) -> list[float]:
    """Строка '-30 -25 ... 60' / '-30, -25, 60' -> [float]."""
    if temperatures_str is None:
        return []
    pts: list[float] = []
    for tok in str(temperatures_str).replace(",", " ").split():
        try:
            pts.append(round(float(tok), 3))
        except ValueError:
            continue
    return pts


def _norm_name(s: str) -> str:
    """Нормализация имени профиля: регистр/пробелы/запятые/'+'."""
    t = (s or "").strip().lower().replace("ё", "е").replace(",", ".")
    t = t.replace("–", "-").replace("—", "-").replace("+", "")
    return re.sub(r"\s+", "", t)


def get_profile(name: str) -> dict:
    """Профиль по имени: заголовок + все температурные точки."""
    if not (name or "").strip():
        return {"error": "Не указано имя профиля/интервала"}
    try:
        rows = db.fetchall(
            "SELECT `ID`, `Name`, `Temperatures`, `code`, `IntervalName` "
            "FROM `temperatureprofile` WHERE `Name` = :n LIMIT 1",
            {"n": name.strip()})
    except Exception as e:
        return db.db_error(e)

    if not rows:
        # поиск по похожим именам: ключи и подстрока («-30...60» ⊂ «-30...+60 step 5»)
        try:
            all_rows = db.fetchall(
                "SELECT `Name` FROM `temperatureprofile` ORDER BY `Name`")
            keys = _keys(name)
            qn = _norm_name(name)
            hits = []
            for r in all_rows:
                nk = _norm_name(r.get("Name") or "")
                if (_keys(r.get("Name") or "") & keys) or (
                        qn and nk and (qn in nk or nk in qn)):
                    hits.append(r["Name"])
            if len(hits) == 1:
                rows = db.fetchall(
                    "SELECT `ID`, `Name`, `Temperatures`, `code`, `IntervalName` "
                    "FROM `temperatureprofile` WHERE `Name` = :n LIMIT 1",
                    {"n": hits[0]})
            elif hits:
                return {"error": f"Несколько профилей похожи на {name!r}",
                        "candidates": hits[:15],
                        "hint": "Уточните имя профиля"}
        except Exception as e:
            return db.db_error(e)
    if not rows:
        return {"error": f"Профиль {name!r} не найден"}

    header = rows[0]
    points = _parse_points(header.get("Temperatures"))
    times = _load_point_times(header["Name"])
    result = {
        "name": header.get("Name"),
        "code": header.get("code") or "",
        "interval_name": header.get("IntervalName") or "",
        "count": len(points),
        "points": [
            {"n": i + 1, "temperature": t,
             "time": times.get(i + 1) if times else None}
            for i, t in enumerate(points)
        ],
    }
    return result


def _load_point_times(profile_name: str) -> Optional[dict[int, Optional[float]]]:
    """Выдержки точек из `profiledata` (N -> Time); None, если таблицы нет."""
    try:
        rows = db.fetchall(
            "SELECT `N`, `Time` FROM `profiledata` "
            "WHERE `Name` = :n ORDER BY `N`",
            {"n": profile_name})
    except Exception as e:
        log.debug("profiledata: %s", e)
        return None
    if not rows:
        return None
    out: dict[int, Optional[float]] = {}
    for r in rows:
        try:
            n = int(r.get("N"))
        except (TypeError, ValueError):
            continue
        t = db.to_num(r.get("Time"))
        out[n] = int(t) if t is not None and t.is_integer() else t
    return out


def get_intervals_for_spec(spc_query: str, auto_pick: bool = True) -> dict:
    """Интервалы, привязанные к спецификации (Profile + IntervalName).

    auto_pick=False: при неоднозначном поиске спецификации (часть имени
    вроде «РК411») ошибка возвращается со списком кандидатов и флагом
    'choose' — бот предложит оператору нумерованный выбор спецификации.
    """
    import spec_service
    spec = spec_service.get_spec(spc_query, auto_pick=auto_pick)
    if spec.get("error"):
        return spec

    profiles: list[dict] = []
    seen: set[str] = set()
    errors: list[str] = []
    for cand in (spec.get("profile"), spec.get("interval_name")):
        cand = (cand or "").strip()
        if not cand or cand in seen:
            continue
        seen.add(cand)
        prof = get_profile(cand)
        if prof.get("error"):
            errors.append(f"{cand}: {prof['error']}")
        else:
            profiles.append(prof)
    return {
        "spec": spec["spc"],
        "profile_field": spec.get("profile") or "",
        "interval_name": spec.get("interval_name") or "",
        "count": len(profiles),
        "intervals": profiles,
        "errors": errors,
    }


def list_profiles(search: str = "", limit: int = 100) -> dict:
    try:
        rows = db.fetchall(
            "SELECT `ID`, `Name`, `code`, `IntervalName`, `Temperatures` "
            "FROM `temperatureprofile` ORDER BY `Name`")
    except Exception as e:
        return db.db_error(e)
    s = (search or "").strip().lower()
    profiles = []
    for r in rows:
        pts = _parse_points(r.get("Temperatures"))
        if s and s not in str(r.get("Name") or "").lower() \
                and s not in str(r.get("IntervalName") or "").lower():
            continue
        profiles.append({
            "name": r.get("Name"),
            "code": r.get("code") or "",
            "interval_name": r.get("IntervalName") or "",
            "count": len(pts),
            "preview": _fmt_pts_short(pts),
        })
    return {"count": len(profiles), "profiles": profiles[:limit]}


def _fmt_pts_short(points: list[float], max_pts: int = 8) -> str:
    def f(x: float) -> str:
        return f"+{int(x)}" if x > 0 else str(int(x)) if x.is_integer() else str(x)
    head = [f(p) for p in points[:max_pts]]
    tail = f"…({len(points)})" if len(points) > max_pts else ""
    return " ".join(head) + tail


# ---------------------------------------------------------------------------
# Форматирование для чата
# ---------------------------------------------------------------------------
def _fmt_t(t: float) -> str:
    if float(t).is_integer():
        return f"+{int(t)}" if t > 0 else str(int(t))
    return f"+{t}" if t > 0 else str(t)


def format_profile(prof: dict, title: str, bold: bool = True) -> str:
    name_head = f"🌡 {title}: {prof['name']}"
    if bold:
        name_head = f"🌡 *{title}: {prof['name']}*"
    head = (f"{name_head}"
            + (f" (интервал: `{prof['interval_name']}`)" if prof.get("interval_name") else "")
            + f"\nТочек: *{prof['count']}*"
            + (f" · Код: `{prof['code']}`" if prof.get("code") else ""))
    rows = []
    for p in prof["points"]:
        t = p["temperature"]
        time_cell = "—" if p.get("time") is None else str(p["time"])
        rows.append([str(p["n"]), _fmt_t(t), time_cell])
    from spec_service import _aligned_table
    table = _aligned_table(["N", "T, °C", "Выдержка"], rows)
    return head + "\n```\n" + table + "\n```"


def format_intervals_for_spec(res: dict) -> str:
    if res.get("error"):
        return f"[ERR] {res['error']}"
    lines = [f"*Температурные интервалы {res['spec']}*"]
    if res.get("profile_field"):
        lines.append(f"Поле Profile: {res['profile_field']}"
                     + (f", IntervalName: {res['interval_name']}"
                        if res.get("interval_name") else ""))
    if not res["intervals"]:
        lines.append("Привязанных профилей не найдено.")
        if res.get("errors"):
            lines.append(f"[!] {res['errors'][0]}")
        return "\n".join(lines)
    for prof in res["intervals"]:
        lines.append("")
        lines.append(format_profile(prof, "Интервал", bold=False))
    for e in res.get("errors") or []:
        lines.append(f"[!] {e}")
    return "\n".join(lines)


def format_profiles_list(res: dict) -> str:
    profiles = res.get("profiles") or []
    if not profiles:
        return "Профилей (температурных интервалов) не найдено."
    lines = [f"🌡 *Профили ({res['count']})*:"]
    for p in profiles:
        iv = f" ({p['interval_name']})" if p.get("interval_name") else ""
        pts = f"`{p['preview']}`" if p.get("preview") else "—"
        lines.append(f"  • *{p['name']}*{iv} · `{p['count']} т.` — {pts}")
    if res["count"] > len(profiles):
        lines.append(f"  … показано {len(profiles)} из {res['count']}, уточните поиск")
    return "\n".join(lines)
