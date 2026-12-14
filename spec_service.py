"""Сервис спецификаций: таблица норм по имени (аналог get_spec_params).

Источник данных:
  * `specification` — строка спецификации (колонки норм);
  * `spc_map_table` — справочник параметров (Use/Max/Min/Note/Round/Order).

Логика построения норм повторяет SpecEditor.logic.get_spc_map_for_row:
параметр включён, если в строке спецификации колонка Use = 1;
минимум/максимум берутся из колонок Min/Max справочника.

Кроме норм из справочника выводятся:
  * тип измерения (LoadType -> SERIES/EQREACT/PHYSICAL, канонизация как в
    Temperature_Measure.Load_Data) и нагрузочная ёмкость (Loadvalue, пФ);
  * нормы нежелательных резонансов — группы колонок секции 'spur'
    (Spur_F_i_Min/Max, кГц + Rsp_i min/max, дБ), которых нет в общей
    таблице (параметры Rsp0..Rsp2 исключены, как в SpecEditor);
  * нормы фазовых шумов — группы колонок секции 'phase'
    (Shum/ShMin/ShMax/ShOT ... Shum4), их в spc_map_table нет вовсе.

Нормы резонансов и фазовых шумов включаются в вывод, только если в строке
спецификации заданы их значения («если они есть»).
"""
from __future__ import annotations

import logging
from typing import Optional

import db
from config import SETTINGS
from spec_resolver import _MAX_CANDIDATES_CHOICE, _keys, resolve_spec_name

log = logging.getLogger(__name__)

_EXCLUDED_PARAMS = ("Rsp0", "Rsp1", "Rsp2")   # как в SpecEditor
_MAX_MEASURED_NUMS = 6   # столбцов измерений в таблице спецификации

# Тип измерения — колонка LoadType строки спецификации. Канонизация значений
# повторяет replace-карту Temperature_Measure.Load_Data.py / Make_Measure.py
# (Series->SERIES, EqReact->EQREACT, Phisical/Physical->PHYSICAL,
# Saunders(FR)->SERIES, Saunders (FR+FL)->EQREACT, Saunders(FL)->PHYSICAL,
# '0'->SERIES); список вариантов — SpecEditor.constants.LOADTYPE_OPTIONS.
_LOADTYPE_CANON = {
    "series": "SERIES",
    "eqreact": "EQREACT",
    "physical": "PHYSICAL",
    "phisical": "PHYSICAL",
    "numerical": "NUMERICAL",
    "saunders(fr)": "SERIES",
    "saunders (fr)": "SERIES",
    "saunders (fr+fl)": "EQREACT",
    "saunders(fl)": "PHYSICAL",
    "0": "SERIES",
}

# Нежелательные резонансы — группы колонок строки спецификации
# (SpecEditor.constants.COLUMN_SECTION, секция 'spur'; семантика норм —
# Assistant/spc_map_fallback.py: SPFR_0..2 «Частота нежелательного
# резонанса, кГц», Rsp0..2 «Ослабление нежелательных резонансов на
# температуре, дБ»). Полоса включается в вывод, если в строке спецификации
# задана хотя бы одна её норма.
_SPUR_BANDS = (
    {"band": 1, "freq_min": "Spur_F_1_Min", "freq_max": "Spur_F_1_Max",
     "amp_unit": "Spur_F_1_AMP_Unit",
     "sup_min": "Rsp1min", "sup_max": "Rsp1max",
     "t_begin": "Rsp1tBegin", "t_end": "Rsp1tEnd"},
    {"band": 2, "freq_min": "Spur_F_2_Min", "freq_max": "Spur_F_2_Max",
     "amp_unit": "Spur_F_2_AMP_Unit",
     "sup_min": "Rsp2min", "sup_max": "Rsp2max",
     "t_begin": "Rsp2tBegin", "t_end": "Rsp2tEnd"},
    {"band": 3, "freq_min": "Spur_F_3_Min", "freq_max": "Spur_F_3_Max",
     "amp_unit": "Spur_F_3_AMP_Unit",
     "sup_min": "Rsp3min", "sup_max": "Rsp3max",
     "t_begin": "Rsp3tBegin", "t_end": "Rsp3tEnd"},
)

# Фазовые шумы — SpecEditor секция 'phase', группы как в
# PhaseNoise_View.PhaseNoise_Constants.NORM_DEFS:
#   Shum -> ShMin/ShMax на отстройке ShOT (Гц) ... Shum4 -> Sh4*.
# Строк для фазовых шумов в spc_map_table нет, поэтому нормы читаются
# напрямую из колонок спецификации.
_PHASE_NOISE_GROUPS = (
    {"n": 1, "min": "ShMin", "max": "ShMax", "offset": "ShOT"},
    {"n": 2, "min": "Sh1Min", "max": "Sh1Max", "offset": "Sh1OT"},
    {"n": 3, "min": "Sh2Min", "max": "Sh2Max", "offset": "Sh2OT"},
    {"n": 4, "min": "Sh3Min", "max": "Sh3Max", "offset": "Sh3OT"},
    {"n": 5, "min": "Sh4Min", "max": "Sh4Max", "offset": "Sh4OT"},
)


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
# Тип измерения, нагрузочная ёмкость, резонансы, фазовые шумы
# ---------------------------------------------------------------------------
def build_load_info(row: dict) -> dict:
    """Тип измерения и нагрузочная ёмкость из строки спецификации.

    * load_type       — канонический тип (SERIES/EQREACT/PHYSICAL/...),
                        пустая строка, если LoadType не задан;
    * load_type_label — строка для вывода: «EQREACT(по формуле)», когда
                        FL_Num = 1 (аналог get_load_type_string в
                        Temperature_Measure.Report.py);
    * cl_value        — нагрузочная ёмкость Cl (колонка Loadvalue), пФ;
    * virtual         — 1, если FL_Num = 1 (расчётное FL).
    """
    raw = str(row.get("LoadType") or "").strip()
    canon = _LOADTYPE_CANON.get(raw.casefold(), raw.upper())
    fl_num = _to_num(row.get("FL_Num"))
    virtual = 1 if fl_num == 1 else 0
    label = canon
    if canon == "EQREACT" and virtual == 1:
        label += "(по формуле)"
    return {
        "load_type": canon,
        "load_type_label": label,
        "cl_value": _to_num(row.get("Loadvalue")),
        "virtual": virtual,
    }


def build_spur_norms(row: dict) -> list[dict]:
    """Нормы нежелательных резонансов из строки спецификации.

    Полоса включается в вывод, если в строке задана хотя бы одна её норма:
    частотная (Spur_F_i_Min/Max, кГц) или ослабление (Rsp_i min/max, дБ).
    Дополнительно выводятся единица уровня (Spur_F_i_AMP_Unit) и
    температурный интервал контроля (Rsp_i tBegin/tEnd).
    """
    out: list[dict] = []
    for b in _SPUR_BANDS:
        freq_min = _to_num(row.get(b["freq_min"]))
        freq_max = _to_num(row.get(b["freq_max"]))
        sup_min = _to_num(row.get(b["sup_min"]))
        sup_max = _to_num(row.get(b["sup_max"]))
        if freq_min is None and freq_max is None \
                and sup_min is None and sup_max is None:
            continue
        out.append({
            "band": b["band"],
            "freq_min": freq_min,
            "freq_max": freq_max,
            "freq_unit": "кГц",
            "amp_unit": str(row.get(b["amp_unit"]) or "").strip(),
            "sup_min": sup_min,
            "sup_max": sup_max,
            "t_begin": _to_num(row.get(b["t_begin"])),
            "t_end": _to_num(row.get(b["t_end"])),
        })
    return out


def build_phase_noise(row: dict) -> list[dict]:
    """Нормы фазовых шумов из строки спецификации (Shum..Shum4).

    Норма включается, если задан хотя бы один её предел (Min/Max);
    offset — отстройка (ShOT и аналоги), Гц.
    """
    out: list[dict] = []
    for g in _PHASE_NOISE_GROUPS:
        mn = _to_num(row.get(g["min"]))
        mx = _to_num(row.get(g["max"]))
        if mn is None and mx is None:
            continue
        out.append({
            "n": g["n"],
            "min": mn,
            "max": mx,
            "offset": _to_num(row.get(g["offset"])),
        })
    return out


# ---------------------------------------------------------------------------
# Публичный API
# ---------------------------------------------------------------------------
def load_spec_types() -> list[dict]:
    """Имя + тип (NameR) из `specification` (для фильтра списка по типу)."""
    try:
        rows = db.fetchall(
            f"SELECT `Name`, `NameR` FROM `{SETTINGS.spec_table}` "
            "WHERE `Name` IS NOT NULL")
    except Exception as e:
        log.warning("specification (NameR): %s", e)
        return []
    return [{"name": str(r.get("Name") or "").strip(),
             "type": str(r.get("NameR") or "").strip()}
            for r in rows if str(r.get("Name") or "").strip()]


def list_specs(search: str = "", limit: int = 100) -> dict:
    """Список спецификаций; поиск по имени ИЛИ по типу (NameR).

    «список спецификаций РК507» -> все спецификации с NameR = РК507
    плюс имена, содержащие РК507.
    """
    try:
        names = load_spec_names()
    except Exception as e:
        return db.db_error(e)

    types: dict[str, str] = {}
    for e in load_spec_types():
        types.setdefault(e["name"], e["type"])

    if (search or "").strip():
        from spec_resolver import _keys
        keys = _keys(search)
        def _match(name: str) -> bool:
            nk = _keys(name)
            t = types.get(name, "")
            return bool(
                (nk & keys)
                or any(k and (k in item or item in k)
                       for k in keys for item in nk)
                or (t and (_keys(t) & keys))
            )
        names = [n for n in names if _match(n)]

    return {
        "count": len(names),
        "specs": [{"name": n, "type": types.get(n, "")} for n in names[:limit]],
    }


def _candidates_by_type(query: str) -> list[str]:
    """Имена спецификаций, у которых тип (NameR) похож на запрос.

    Дополняет список выбора: имя спецификации может не содержать
    запрошенную модель, но быть спецификацией именно этого типа.
    """
    try:
        entries = load_spec_types()
    except Exception:                              # noqa: BLE001
        return []
    keys = _keys(query)
    if not keys:
        return []
    out: list[str] = []
    for e in entries:
        tk = _keys(e.get("type") or "")
        if not tk:
            continue
        if (tk & keys) or any(k and (k in item or item in k)
                              for k in keys for item in tk):
            if e["name"] not in out:
                out.append(e["name"])
    return out


def get_spec(name: str, auto_pick: bool = True) -> dict:
    """Спецификация + нормы по имени/коду. {'error': ...} при неудаче.

    auto_pick=True (по умолчанию) — прежнее поведение: единственный
    «ближайший» вариант при частичном совпадении выбирается автоматически
    (неинтерактивные вызовы: ТЧХ и т.п.).
    auto_pick=False — интерактивный режим чата: при неоднозначном поиске
    (часть имени вроде «РК411», несколько похожих спецификаций) возвращается
    список кандидатов с флагом 'choose': бот показывает оператору
    нумерованный выбор «1. | 2. | 3. …» и принимает ответ номером.
    """
    try:
        names = load_spec_names()
    except Exception as e:
        return db.db_error(e)

    resolved = resolve_spec_name(name, names, auto_pick=auto_pick)
    spc = resolved.get("spc")
    if not spc:
        candidates = list(resolved.get("candidates") or [])
        truncated = bool(resolved.get("truncated"))
        if not auto_pick:
            # дополняем кандидатами по типу (NameR)
            for extra in _candidates_by_type(name):
                if extra not in candidates:
                    candidates.append(extra)
                    if len(candidates) > _MAX_CANDIDATES_CHOICE:
                        candidates = candidates[:_MAX_CANDIDATES_CHOICE]
                        truncated = True
                        break
        res = {
            "error": resolved.get("error") or f"Спецификация {name!r} не найдена",
            "candidates": candidates,
            "hint": resolved.get("hint"),
        }
        if candidates and not auto_pick:
            res["choose"] = True
            res["total"] = resolved.get("total") or len(candidates)
            res["truncated"] = truncated
        return res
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
    load_info = build_load_info(row)
    return {
        "spc": spc,
        "matched": resolved.get("matched"),
        "text": row.get("Text") or "",
        "type": row.get("NameR") or "",
        "nominal": row.get("Nominal") or "",
        "profile": row.get("Profile") or "",
        "interval_name": row.get("IntervalName") or "",
        # тип измерения и нагрузочная ёмкость
        "load_type": load_info["load_type"],
        "load_type_label": load_info["load_type_label"],
        "cl_value": load_info["cl_value"],
        "virtual": load_info["virtual"],
        "count": len(norms),
        "norms": norms,
        # нежелательные резонансы и фазовые шумы (если заданы)
        "spur_norms": build_spur_norms(row),
        "phase_noise": build_phase_noise(row),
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


def _measured_numbers(measured: Optional[dict]) -> list[str]:
    """Номера резонаторов из словаря измерений {param: {номер: значение}}."""
    if not measured:
        return []
    seen: set[str] = set()
    for vals in measured.values():
        for n in vals:
            seen.add(str(n))
    return sorted(seen)


def format_norms_table(spec: dict, max_rows: Optional[int] = None,
                       measured: Optional[dict] = None) -> str:
    numbers = _measured_numbers(measured)[:_MAX_MEASURED_NUMS]
    headers = ["Параметр", "Описание", "Min", "Max"] \
        + [f"N{n}" for n in numbers]
    rows = []
    for n in spec["norms"][: (max_rows or len(spec["norms"]))]:
        label = n["note_mini"] or n["note"] or n["parameter"]
        row = [
            n["parameter"],
            (label[:38] + "…") if len(label) > 39 else label,
            _fmt_value(n["min"], n["round"]),
            _fmt_value(n["max"], n["round"]),
        ]
        for num in numbers:
            v = (measured.get(n["parameter"]) or {}).get(num)
            row.append(_fmt_value(v, n["round"]))
        rows.append(row)
    return _aligned_table(headers, rows)


def _fmt_norm_range(n: dict) -> str:
    mn = _fmt_value(n.get("min"), n.get("round"))
    mx = _fmt_value(n.get("max"), n.get("round"))
    if n.get("min") is not None and n.get("max") is not None:
        return f"`{mn}` … `{mx}`"
    if n.get("min") is not None:
        return f"≥ `{mn}`"
    if n.get("max") is not None:
        return f"≤ `{mx}`"
    return "—"


def _format_spur_lines(spur_norms: Optional[list[dict]]) -> list[str]:
    """Строки чата для блока «Нежелательные резонансы» (если нормы заданы)."""
    if not spur_norms:
        return []
    lines = ["*Нежелательные резонансы*:"]
    for b in spur_norms:
        parts: list[str] = []
        if b.get("freq_min") is not None or b.get("freq_max") is not None:
            parts.append("F " + _fmt_norm_range(
                {"min": b.get("freq_min"), "max": b.get("freq_max"), "round": 2})
                + f" {b.get('freq_unit') or 'кГц'}")
        if b.get("sup_min") is not None or b.get("sup_max") is not None:
            parts.append("ослабление " + _fmt_norm_range(
                {"min": b.get("sup_min"), "max": b.get("sup_max"), "round": 1})
                + " дБ")
        tb, te = b.get("t_begin"), b.get("t_end")
        if tb is not None or te is not None:
            parts.append("T " + _fmt_norm_range({"min": tb, "max": te}) + " °C")
        if b.get("amp_unit"):
            parts.append(f"ед. амп. `{b['amp_unit']}`")
        lines.append(f"  • Полоса {b.get('band')}: " + " · ".join(parts))
    return lines


def _format_phase_noise_lines(phase_noise: Optional[list[dict]]) -> list[str]:
    """Строки чата для блока «Фазовые шумы» (если нормы заданы)."""
    if not phase_noise:
        return []
    lines = ["*Фазовые шумы*:"]
    for g in phase_noise:
        rng = _fmt_norm_range({"min": g.get("min"), "max": g.get("max")})
        off = g.get("offset")
        tail = f" @ отстройка `{_fmt_value(off, None)}` Гц" if off is not None else ""
        lines.append(f"  • Норма {g.get('n')}: {rng}{tail}")
    return lines


def format_spec_message(spec: dict, measured: Optional[dict] = None) -> str:
    lines = [
        f"📐 *Спецификация {spec['spc']}*"
        + (f" ({spec['text']})" if spec.get("text") and spec["text"] != spec["spc"] else ""),
        f"Тип: *{spec.get('type') or '—'}* · Номинал: `{spec.get('nominal') or '—'}`"
        f" · Профиль: `{spec.get('profile') or '—'}` · Параметров: *{spec['count']}*",
    ]
    # тип измерения (LoadType) и нагрузочная ёмкость Cl (Loadvalue), пФ
    extra: list[str] = []
    if spec.get("load_type_label"):
        extra.append(f"Тип измерения: *{spec['load_type_label']}*")
    cl = spec.get("cl_value")
    if cl is not None and cl > 0:
        extra.append(f"Нагрузочная ёмкость: `{_fmt_value(cl, None)}` пФ")
    if extra:
        lines.append(" · ".join(extra))
    numbers = _measured_numbers(measured)[:_MAX_MEASURED_NUMS]
    shown = spec["norms"][: SETTINGS.max_rows_in_chat]
    for n in shown:
        param = n["parameter"]
        label = n.get("note_mini") or n.get("note") or ""
        desc = f" — _{label}_" if label and label != param else ""
        lines.append("")
        lines.append(f"🔹 *{param}*{desc}")
        lines.append(f"  • Норма: {_fmt_norm_range(n)}")
        if numbers and measured:
            vals = []
            for num in numbers:
                v = (measured.get(param) or {}).get(num)
                if v is not None:
                    lbl_num = f"N{num}" if str(num).isdigit() else str(num)
                    vals.append(f"{lbl_num}: `{_fmt_value(v, n.get('round'))}`")
            if vals:
                lines.append("  • Замеры: " + " · ".join(vals))

    if spec["count"] > SETTINGS.max_rows_in_chat:
        lines.append(f"\n… показано {SETTINGS.max_rows_in_chat} из {spec['count']}")
    nums = _measured_numbers(measured)
    if len(nums) > _MAX_MEASURED_NUMS:
        lines.append(
            f"… измерения показаны для первых {_MAX_MEASURED_NUMS} "
            f"из {len(nums)} номеров"
        )
    # нормы нежелательных резонансов и фазовых шумов — если они есть
    lines += _format_spur_lines(spec.get("spur_norms"))
    lines += _format_phase_noise_lines(spec.get("phase_noise"))
    return "\n".join(lines)


def format_specs_list(res: dict) -> str:
    specs = res.get("specs") or []
    if not specs:
        return "Спецификаций не найдено."

    max_rows = SETTINGS.max_rows_in_chat
    # если отфильтровано по одному типу — вывести заголовок типа
    types = {s.get("type", "") for s in specs}
    if len(types) == 1 and next(iter(types)):
        lines = [f"*Спецификации типа {next(iter(types))} ({res['count']})*:"]
    else:
        lines = [f"*Спецификации ({res['count']})*:"]

    shown = specs[:max_rows]
    # тип указываем, только если в выборке несколько разных
    multi = len({s.get("type", "") for s in shown}) > 1
    for s in shown:
        line = f"  • {s['name']}"
        if multi and s.get("type"):
            line += f" — {s['type']}"
        lines.append(line)
    if res["count"] > len(shown):
        lines.append(f"  … всего {res['count']}, уточните поиск")
    return "\n".join(lines)
