"""Сервис спецификаций: таблица норм по имени (аналог get_spec_params).

Источник данных:
  * `specification` — строка спецификации (колонки норм);
  * `spc_map_table` — справочник параметров (Use/Max/Min/Note/Round/Order).

Логика построения норм повторяет SpecEditor.logic.get_spc_map_for_row:
параметр включён, если в строке спецификации колонка Use = 1;
минимум/максимум берутся из колонок Min/Max справочника.
"""
from __future__ import annotations

import logging
from typing import Optional

import db
from config import SETTINGS
from spec_resolver import resolve_spec_name

log = logging.getLogger(__name__)

_EXCLUDED_PARAMS = ("Rsp0", "Rsp1", "Rsp2")   # как в SpecEditor


# ---------------------------------------------------------------------------
# Справочники
# ---------------------------------------------------------------------------
def load_spec_names() -> list[str]:
    """Все известные имена спецификаций: `specification` + DISTINCT Spc psidata."""
    names: list[str] = []
    seen: set[str] = set()
    try:
        for row in db.fetchall(
                f"SELECT `Name` FROM `{SETTINGS.spec_table}` WHERE `Name` IS NOT NULL"):
            n = str(row.get("Name") or "").strip()
            if n and n not in seen:
                seen.add(n)
                names.append(n)
    except Exception as e:
        log.warning("specification: %s", e)
    try:
        for row in db.fetchall(
                f"SELECT DISTINCT `Spc` FROM `{SETTINGS.psidata_table}` "
                "WHERE `Spc` IS NOT NULL AND TRIM(`Spc`) <> ''"):
            n = str(row.get("Spc") or "").strip()
            if n and n not in seen:
                seen.add(n)
                names.append(n)
    except Exception as e:
        log.warning("psidata.Spc: %s", e)
    return names


def load_spc_map() -> list[dict]:
    return db.fetchall(f"SELECT * FROM `{SETTINGS.spc_map_table}` ORDER BY `ID`")


# ---------------------------------------------------------------------------
# Нормы спецификации
# ---------------------------------------------------------------------------
def _to_int(value) -> Optional[int]:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _to_num(value) -> Optional[float]:
    return db.to_num(value)


def build_norms(row: dict, spc_map: list[dict]) -> list[dict]:
    """Нормы строки спецификации по справочнику spc_map_table."""
    result: list[dict] = []
    for spc_row in spc_map:
        use_col = (spc_row.get("Use") or "").strip()
        if not use_col:
            continue
        used = row.get(use_col)
        try:
            used_n = int(float(used)) if used is not None else 0
        except (TypeError, ValueError):
            used_n = 0
        if used_n != 1:
            continue
        param = (spc_row.get("Parameter_Name") or "").strip()
        if not param:
            continue
        max_col = (spc_row.get("Max") or "").strip()
        min_col = (spc_row.get("Min") or "").strip()
        code = spc_row.get("Code")
        try:
            code_str = str(int(code)) if code is not None else ""
        except (TypeError, ValueError):
            code_str = ""
        result.append({
            "parameter": param,
            "min": _to_num(row.get(min_col)) if min_col else None,
            "max": _to_num(row.get(max_col)) if max_col else None,
            "code": code_str,
            "note": (spc_row.get("Note") or "").strip(),
            "note_mini": (spc_row.get("Note_mini") or "").strip(),
            "round": _to_int(spc_row.get("Round")),
            "order": _to_int(spc_row.get("Order")) or 0,
        })
    result = [r for r in result if r["parameter"] not in _EXCLUDED_PARAMS]
    result.sort(key=lambda r: r["order"])
    return result


# ---------------------------------------------------------------------------
# Публичный API
# ---------------------------------------------------------------------------
def list_specs(search: str = "", limit: int = 100) -> dict:
    try:
        names = load_spec_names()
    except Exception as e:
        return db.db_error(e)
    s = (search or "").strip().lower()
    if s:
        from spec_resolver import _keys
        keys = _keys(s)
        names = [n for n in names if _keys(n) & keys or s in n.lower()]
    return {"count": len(names), "specs": names[:limit]}


def get_spec(name: str) -> dict:
    """Спецификация + нормы по имени/коду. {'error': ...} при неудаче."""
    try:
        names = load_spec_names()
    except Exception as e:
        return db.db_error(e)

    resolved = resolve_spec_name(name, names)
    spc = resolved.get("spc")
    if not spc:
        return {
            "error": resolved.get("error") or f"Спецификация {name!r} не найдена",
            "candidates": resolved.get("candidates") or [],
            "hint": resolved.get("hint"),
        }
    try:
        # Spc в psidata/протоколах может храниться и как Name, и как Text
        rows = db.fetchall(
            f"SELECT * FROM `{SETTINGS.spec_table}` "
            "WHERE `Name` = :name OR `Text` = :name LIMIT 1",
            {"name": spc})
    except Exception as e:
        return db.db_error(e)
    if not rows:
        return {"error": f"Строка спецификации {spc!r} не найдена в {SETTINGS.spec_table}"}
    row = rows[0]
    try:
        spc_map = load_spc_map()
    except Exception as e:
        return db.db_error(e)
    norms = build_norms(row, spc_map)
    return {
        "spc": spc,
        "matched": resolved.get("matched"),
        "text": row.get("Text") or "",
        "type": row.get("NameR") or "",
        "nominal": row.get("Nominal") or "",
        "profile": row.get("Profile") or "",
        "interval_name": row.get("IntervalName") or "",
        "count": len(norms),
        "norms": norms,
    }


# ---------------------------------------------------------------------------
# Форматирование для чата
# ---------------------------------------------------------------------------
def _fmt_value(v, rnd: Optional[int]) -> str:
    if v is None:
        return "—"
    if rnd is not None:
        try:
            return f"{float(v):.{rnd}f}"
        except (TypeError, ValueError):
            pass
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _aligned_table(headers: list[str], rows: list[list[str]]) -> str:
    """Моноширинная таблица: одинаково читается в любом клиенте Rocket.Chat."""
    widths = [len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], len(cell))
    def line(cells: list[str]) -> str:
        return "  ".join(c.ljust(widths[i]) for i, c in enumerate(cells)).rstrip()
    sep = "  ".join("-" * w for w in widths)
    out = [line(headers), sep]
    out += [line(r) for r in rows]
    return "\n".join(out)


def format_norms_table(spec: dict, max_rows: Optional[int] = None) -> str:
    rows = []
    for n in spec["norms"][: (max_rows or len(spec["norms"]))]:
        label = n["note_mini"] or n["note"] or n["parameter"]
        rows.append([
            n["parameter"],
            (label[:38] + "…") if len(label) > 39 else label,
            _fmt_value(n["min"], n["round"]),
            _fmt_value(n["max"], n["round"]),
        ])
    return _aligned_table(["Параметр", "Описание", "Min", "Max"], rows)


def format_spec_message(spec: dict) -> str:
    head = (
        f"*Спецификация {spec['spc']}*"
        + (f" ({spec['text']})" if spec.get("text") else "")
        + f"\nТип: {spec.get('type') or '—'}"
        f" | Номинал: {spec.get('nominal') or '—'}"
        f" | Профиль: {spec.get('profile') or '—'}"
        f" | Параметров: {spec['count']}"
    )
    table = format_norms_table(spec, SETTINGS.max_rows_in_chat)
    tail = ""
    if spec["count"] > SETTINGS.max_rows_in_chat:
        tail = f"\n… показано {SETTINGS.max_rows_in_chat} из {spec['count']}"
    return head + "\n```\n" + table + "\n```" + tail


def format_specs_list(res: dict) -> str:
    names = res["specs"]
    if not names:
        return "Спецификаций не найдено."
    lines = [f"*Спецификации ({res['count']})*:"]
    lines += [f"  • {n}" for n in names[:SETTINGS.max_rows_in_chat]]
    if res["count"] > len(names[:SETTINGS.max_rows_in_chat]):
        lines.append(f"  … всего {res['count']}, уточните поиск")
    return "\n".join(lines)
