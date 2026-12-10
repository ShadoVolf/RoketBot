"""Статистика измерений ПСИ из таблицы psidata (для бота Rocket.Chat).

Аналог get_stat / get_archive_statistics в DashBoard_New:
  * выборка по МСК, набору номеров (диапазоны JN4450-JN4460), ID замера,
    спецификации или типу резонаторов (NameR в `specification`), опционально
    за период (`Date` в psidata);
  * если не указан конкретный параметр — считаются F и R (а если их нет в
    спецификации — все параметры спецификации); поддерживаются также
    Tmax/Tmin (extr_1/extr_2), Fs, FL, C0, C1/Cq, L1/L, Q, Fmax/Fmin,
    Rmax/Rmin, Rmax-Rmin, DLD, Fptp, TurnOver и любые параметры psidata/спец.;
  * для Tmax/Tmin/extr_1/extr_2 значения вне [-60, +150] °C отфильтровываются
    как служебные/некорректные (как в DashBoard_New build_archive_print_data);
  * по каждому параметру: N, мин, макс, среднее, медиана, СтОткл (stdev),
    количество вне норм Min/Max спецификации и выбросы по правилу IQR (1.5x);
  * если тип объединяет несколько спецификаций — секция на каждую спецификацию.

Бот только читает БД — данные не изменяются (в отличие от модуля
Статистика DashBoard_New, правки и drop_anomalies остаются в десктопе).
"""
from __future__ import annotations

import datetime
import logging
import math
import statistics
import unicodedata
from typing import Optional

import db
import spec_service
from config import SETTINGS
from protocol_service import (_PARAM_FALLBACKS, _cell_value, _norm_param_name,
                              build_archive_spc_map, load_spec_row,
                              resolve_param_column, search_msk_fuzzy,
                              search_msk_variants)
from spec_resolver import _keys, resolve_spec_name

log = logging.getLogger(__name__)

STAT_FIELDS = ("Fr", "Fs", "FL", "R", "C0", "C1", "L1", "Q", "Tmax", "Tmin")
# параметры по умолчанию, если пользователь не задал параметр: F/R
DEFAULT_FIELDS = ("Fr", "R")
_MAX_ROWS = 2000
_MAX_OUTLIERS_SHOWN = 10
_MAX_SECTIONS = 10
_MIN_VALUES_FOR_DENSITY = 5
# сколько кандидатов МСК проверяем построчно при неоднозначном совпадении
_MAX_MSK_CANDIDATES = 10
# максимум МСК в одном запросе статистики («статистика мск A, B, C …»)
_MAX_MSKS_IN_REQUEST = 10

# Температурные экстремумы в psidata (extr_1/extr_2) имеют валидный диапазон
# [-60, +150] °C — значения вне него считаются отсутствующими/мусорными.
_TEMP_EXTREMUM_KEYS = frozenset(("tmax", "tmin", "extr1", "extr2"))
_TEMP_EXTREMUM_MIN = -60.0
_TEMP_EXTREMUM_MAX = 150.0


def _norm_name(s) -> str:
    s = unicodedata.normalize("NFKC", str(s or "")).casefold()
    return s.strip()


def _to_float(v) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    s = str(v).strip().replace(",", ".")
    if not s or s.lower() == "no":
        return None
    try:
        f = float(s)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _is_temp_extremum(name: Optional[str]) -> bool:
    return _norm_param_name(name) in _TEMP_EXTREMUM_KEYS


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
def _resolve_spc_for_query(spc: str) -> tuple[str, str]:
    """Разрешить имя спецификации и её Text (с фолбэком по resolve_spec_name)."""
    spec_row = load_spec_row(spc)
    if not spec_row:
        try:
            resolved = resolve_spec_name(spc, spec_service.load_spec_names())
            canon = resolved.get("spc")
            if canon:
                spc = canon
                spec_row = load_spec_row(canon)
        except Exception as e:                          # noqa: BLE001
            log.warning("resolve_spec_name %r: %s", spc, e)
    spc_name = str((spec_row or {}).get("Name") or spc)
    spc_text = str((spec_row or {}).get("Text") or spc_name)
    return spc_name, spc_text


def _measure_ref_sql(param_name: str, value) -> tuple[str, dict]:
    """Условие выбора замера: int -> Measure_ID, строка -> дата замера.

    Замеры без/с совпадающим Measure_ID различаются датой — выбранный
    пользователем замер задаётся либо ID, либо датой.
    """
    if isinstance(value, int):
        return (f"(COALESCE(`Measure_ID`, 0) = :{param_name})",
                {param_name: value})
    date = str(value).strip()
    return (f"(LEFT(`Date`, {len(date)}) = :{param_name})",
            {param_name: date})


def _build_msk_condition(msks: list[str],
                         measure_ids: Optional[dict]) -> tuple[str, dict]:
    """Условие WHERE для набора МСК (с индивидуальными замерами).

    Для каждого МСК — либо его выбранный замер (measure_ids: int-ID или
    дата), либо все его строки. Возвращает (sql-фрагмент, параметры).
    """
    or_parts, params = [], {}
    for i, m in enumerate(msks):
        mid = (measure_ids or {}).get(m)
        if mid is not None and mid != "":
            ref_sql, ref_params = _measure_ref_sql(f"mid{i}", mid)
            or_parts.append(f"(`MSK` = :m{i} AND {ref_sql})")
            params[f"m{i}"] = m
            params.update(ref_params)
        else:
            or_parts.append(f"`MSK` = :m{i}")
            params[f"m{i}"] = m
    return "(" + " OR ".join(or_parts) + ")", params


def _fetch_rows(msk: Optional[str], numbers: Optional[list[str]],
                measure_id: Optional[int], spc: Optional[str] = None,
                spc_names: Optional[list[str]] = None,
                date_from: Optional[str] = None,
                date_to: Optional[str] = None,
                msks: Optional[list[str]] = None,
                measure_ids: Optional[dict] = None) -> dict:
    """Строки psidata (ПСИ-замеры) с фолбэком по МСК и фильтрами периода.

    Несколько МСК (msks): каждый МСК разрешается по-отдельности (точное
    совпадение, затем фолбэк по разделителям/подстроке), после чего делается
    общая выборка; measure_ids — словарь «МСК -> выбранный замер» (после
    выбора пользователем), тогда каждый МСК фильтруется по своему замеру.
    """
    msks = [m for m in (msks or []) if m][:_MAX_MSKS_IN_REQUEST] or None
    single_msk = None if msks else msk
    cond, params = [], {}
    if spc:
        spc_name, spc_text = _resolve_spc_for_query(spc)
        cond.append("(`Spc` = :spc OR `Spc` = :spc_text OR `Spc` = :spc_raw)")
        params["spc"] = spc_name
        params["spc_text"] = spc_text
        params["spc_raw"] = spc
    if spc_names:
        uniq = sorted({n for n in spc_names if n})
        ph = ", ".join(f":sp{i}" for i in range(len(uniq)))
        cond.append(f"`Spc` IN ({ph})")
        for i, n in enumerate(uniq):
            params[f"sp{i}"] = n
    if measure_id is not None and measure_id != "":
        # замер: int -> Measure_ID, строка (дата) -> выбор по дате замера
        ref_sql, ref_params = _measure_ref_sql("mid", measure_id)
        cond.append(ref_sql)
        params.update(ref_params)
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

    fuzzy_resolved: dict[str, str] = {}
    if msks:
        # --- несколько МСК: резолвим каждый по-отдельности до выборки ------
        resolved_list: list[str] = []
        missing: list[str] = []
        ambiguous: list[str] = []
        for m in msks:
            resolved, err, is_ambiguous = _resolve_one_msk(
                m, cond, params, measure_ids)
            if err is not None:
                return err
            if is_ambiguous:
                ambiguous.append(m)
                continue
            if resolved is None:
                missing.append(m)
                continue
            if resolved not in resolved_list:
                resolved_list.append(resolved)
            if resolved != m:
                fuzzy_resolved[m] = resolved
        if ambiguous:
            log.warning("psidata: подстроки соответствуют нескольким МСК: %s",
                        ", ".join(ambiguous))
            return {"error": "Подстрока соответствует нескольким МСК: "
                             + ", ".join(ambiguous[:10]),
                    "msk_variants": ambiguous,
                    "hint": "Укажите МСК точнее, например: "
                            f"«статистика мск {ambiguous[0]}»"}
        if missing:
            close_all: list[str] = []
            for m in missing[:3]:
                close = search_msk_variants(m) or []
                close_all.extend(c for c in close if c not in close_all)
            err = {"error": "В psidata нет записей для МСК: "
                             + ", ".join(missing[:10]),
                   "hint": "Пример: статистика мск 456, "
                           "статистика тип РК450 за 2024"}
            if close_all:
                err["msk_variants"] = close_all
            log.warning("psidata: МСК не найдены: %s; похожие: %s",
                        ", ".join(missing), ", ".join(close_all[:10]))
            return err
        msk_cond, msk_params = _build_msk_condition(
            resolved_list,
            {fuzzy_resolved.get(q, q): (measure_ids or {}).get(q)
             for q in list(fuzzy_resolved) + resolved_list})
        cond.insert(0, msk_cond)
        params = {**msk_params, **params}
        where = " WHERE " + " AND ".join(cond) if cond else ""
        sql = (f"SELECT * FROM `{SETTINGS.psidata_table}`{where} "
               f"ORDER BY `N` LIMIT :limit")
        params["limit"] = _MAX_ROWS
        log.info("psidata: выборка для статистики — условия: %s | параметры: %s",
                 " AND ".join(cond) if cond else "(все строки)",
                 {k: v for k, v in params.items() if k != "limit"})
        try:
            rows = db.fetchall(sql, params)
        except Exception as e:                          # noqa: BLE001
            log.warning("psidata: ошибка выборки статистики: %s", e)
            return db.db_error(e)
        log.info("psidata: найдено строк: %d (МСК: %s)", len(rows),
                 ", ".join(resolved_list))
        if not rows:
            return {"error": "В psidata нет записей для заданных условий "
                             f"(МСК «{', '.join(msks)}»)",
                    "hint": "Пример: статистика мск 456, статистика тип "
                            "РК450 за 2024, статистика JN4450-JN4455"}
        out = {"rows": rows, "msk_resolved": None}
        if fuzzy_resolved:
            out["msks_resolved"] = fuzzy_resolved
        return out

    # --- одиночный МСК / без МСК ------------------------------------------
    if single_msk:
        cond.insert(0, "`MSK` = :msk")
        params["msk"] = single_msk
    where = " WHERE " + " AND ".join(cond) if cond else ""
    sql = (f"SELECT * FROM `{SETTINGS.psidata_table}`{where} "
           f"ORDER BY `N` LIMIT :limit")
    params["limit"] = _MAX_ROWS
    log.info("psidata: выборка для статистики — условия: %s | параметры: %s",
             " AND ".join(cond) if cond else "(все строки)",
             {k: v for k, v in params.items() if k != "limit"})
    try:
        rows = db.fetchall(sql, params)
    except Exception as e:                              # noqa: BLE001
        log.warning("psidata: ошибка выборки статистики: %s", e)
        return db.db_error(e)
    log.info("psidata: найдено строк: %d", len(rows))
    fuzzy: Optional[dict] = None
    msk_resolved: Optional[str] = None
    if not rows and single_msk:
        # точное равенство МСК не нашло — подстрочный и «нечувствительный к
        # разделителям» поиск («26-6538» должен ловить «26–6538», «26 - 6538»,
        # «26.6538», «26-6538****» и т.п.). Фолбэк применяется и при заданном
        # замере/номерах/спец/периоде: иначе повторная выборка после выбора
        # замера промахивалась бы мимо точного совпадения.
        fuzzy = search_msk_fuzzy(single_msk)
        variants = fuzzy["variants"]
        log.info("psidata: МСК %r точным совпадением не найден; "
                 "LIKE-шаблоны %s -> варианты: %s", single_msk,
                 fuzzy["patterns"], variants[:10] or "нет")
        picked: Optional[str] = None
        if len(variants) == 1:
            picked = variants[0]
        elif len(variants) > 1:
            # несколько кандидатов: оставляем те, по которым есть строки
            # с остальными условиями (замер/номера/спец/период)
            matched: list[str] = []
            for cand in variants[:_MAX_MSK_CANDIDATES]:
                params["msk"] = cand
                try:
                    cand_rows = db.fetchall(sql, params)
                except Exception as e:                  # noqa: BLE001
                    log.warning("psidata: проверка варианта «%s»: %s", cand, e)
                    return db.db_error(e)
                if cand_rows:
                    matched.append(cand)
                if len(matched) > 1:
                    break
            if len(matched) > 1:
                log.warning("psidata: подстрока «%s» соответствует нескольким "
                            "МСК: %s", single_msk, ", ".join(matched[:10]))
                return {"error": f"Подстрока «{single_msk}» соответствует "
                                 "нескольким МСК",
                        "msk_variants": matched,
                        "hint": "Укажите МСК точнее, например: "
                                f"«статистика мск {matched[0]}»"}
            picked = matched[0] if matched else None
        if picked:
            msk_resolved = picked
            log.info("psidata: для МСК %r выбран вариант «%s», повторная выборка",
                     single_msk, picked)
            params["msk"] = picked
            try:
                rows = db.fetchall(sql, params)
            except Exception as e:                      # noqa: BLE001
                log.warning("psidata: ошибка повторной выборки: %s", e)
                return db.db_error(e)
            log.info("psidata: повторная выборка по «%s» — строк: %d",
                     picked, len(rows))
    if not rows:
        searched = (f" (МСК «{single_msk}»)" if single_msk else "")
        log.warning("psidata: статистика — нет записей для заданных условий%s; "
                    "проверенные LIKE-шаблоны: %s",
                    searched, (fuzzy or {}).get("patterns") or "—")
        err = {"error": f"В psidata нет записей для заданных условий{searched}",
               "hint": "Пример: статистика мск 456, статистика тип РК450 "
                       "за 2024, статистика JN4450-JN4455"}
        if single_msk:
            # если фаззи-поиск уже выполнялся, его варианты — и есть «похожие»;
            # иначе (фолбэк не запускался: МСК не задан в запросе) ищем отдельно
            close = fuzzy["variants"] if fuzzy is not None \
                else (search_msk_variants(single_msk) or [])
            if close:
                err["msk_variants"] = close
                err["hint"] = ("Похожие МСК в psidata: "
                               + ", ".join(close[:10])
                               + ". Пример: статистика мск "
                               + close[0])
        return err
    return {"rows": rows, "msk_resolved": msk_resolved}


def _resolve_one_msk(msk: str, cond: list[str], base_params: dict,
                     measure_ids: Optional[dict]
                     ) -> tuple[Optional[str], Optional[dict], bool]:
    """Разрешить один МСК из перечня с остальными условиями выборки.

    Возвращает (resolved, error_dict, ambiguous). Проверяет: точное
    совпадение -> фолбэк search_msk_fuzzy с проверкой строк по остальным
    условиям (замер/номера/спец/период).
    """
    def _probe(value: str) -> bool:
        probe_params = dict(base_params)
        probe_params["msk"] = value
        mid = (measure_ids or {}).get(msk) \
            or (measure_ids or {}).get(value)
        ref_sql, ref_params = "", {}
        if mid is not None and mid != "":
            ref_sql, ref_params = _measure_ref_sql("mid", mid)
            probe_params.update(ref_params)
        probe_sql_m = (f"SELECT * FROM `{SETTINGS.psidata_table}` WHERE "
                       f"`MSK` = :msk AND {ref_sql or '1'}"
                       + (" AND " + " AND ".join(cond) if cond else "")
                       + " LIMIT 1")
        try:
            return bool(db.fetchall(probe_sql_m, probe_params))
        except Exception as e:                      # noqa: BLE001
            log.warning("psidata: проба МСК «%s»: %s", value, e)
            return False

    if _probe(msk):
        return msk, None, False
    fuzzy = search_msk_fuzzy(msk)
    variants = fuzzy["variants"]
    log.info("psidata: МСК %r точным совпадением не найден; LIKE-шаблоны %s "
             "-> варианты: %s", msk, fuzzy["patterns"], variants[:10] or "нет")
    if not variants:
        return None, None, False
    if len(variants) == 1 and _probe(variants[0]):
        return variants[0], None, False
    matched: list[str] = []
    for cand in variants[:_MAX_MSK_CANDIDATES]:
        if _probe(cand):
            matched.append(cand)
        if len(matched) > 1:
            break
    if len(matched) > 1:
        return None, None, True
    if len(matched) == 1:
        return matched[0], None, False
    return None, None, False


def _measure_key(r: dict) -> tuple[int, str]:
    """Ключ замера: (Measure_ID, дата). Замеры без ID различаются датой.

    Реальные данные: у части замеров Measure_ID пуст или одинаков, а разные
    замеры отличает только Date (например, 26-6497: 2024-11-14 и 2024-11-15).
    """
    mid = r.get("Measure_ID")
    try:
        mid_i = int(mid) if mid is not None and str(mid).strip() != "" else 0
    except (TypeError, ValueError):
        mid_i = 0
    date = str(r.get("Date") or "")[:16].strip()
    return (mid_i, date)


def _choose_measures(rows: list[dict],
                     msks: Optional[list[str]] = None) -> Optional[dict]:
    """Несколько замеров у МСК без указания конкретного -> предложить выбор.

    Замер = (Measure_ID, дата): без ID или при одинаковых ID замеры
    различаются датой. Для одного МСК — список замеров. Для нескольких
    МСК — словарь «МСК -> [замеры]», только МСК с 2+ замерами; если ни
    у одного нет неоднозначности, считаем агрегат без выбора.
    """
    by_msk: dict[str, dict[tuple[int, str], dict]] = {}
    for r in rows:
        msk_key = str(r.get("MSK") or "").strip() or "—"
        mid_i, date = _measure_key(r)
        grp = by_msk.setdefault(msk_key, {})
        item = grp.setdefault((mid_i, date), {
            "measure_id": mid_i or None, "date": date,
            "count": 0, "numbers": []})
        item["count"] += 1
        n = str(r.get("N") or "").strip()
        if n:
            item["numbers"].append(n)
    ambiguous = {m: sorted(g.values(), key=lambda x: (x["measure_id"] or 0,
                                                      x["date"]))
                 for m, g in by_msk.items() if len(g) > 1}
    if not ambiguous:
        return None
    if len(ambiguous) == 1 and not (msks and len(msks) > 1):
        msk_key, measures = next(iter(ambiguous.items()))
        return {"measures": measures, "msk": msk_key}
    # в перечне МСК (или несколько неоднозначных) — выбор по каждому МСК
    return {"by_msk": {m: g for m, g in ambiguous.items()}}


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
            q1, _q2, q3 = statistics.quantiles(values, n=4)
        except statistics.StatisticsError:
            q1 = q3 = None
        res["q1"], res["q3"] = q1, q3
        if q1 is not None and q3 is not None and q3 > q1:
            iqr = q3 - q1
            lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
            res["outliers"] = [v for v in values if v < lo or v > hi]
    if rnd is not None:
        r_ext = int(rnd)
        # Для mean/median/stdev сохраняем минимум 2 знака, чтобы Round=0 не обнулял СтОткл
        r_stat = max(r_ext, 2)
        for key in ("min", "max"):
            v = res[key]
            if v is not None:
                res[key] = round(v, r_ext)
        for key in ("mean", "median", "stdev", "q1", "q3"):
            v = res[key]
            if v is not None:
                res[key] = round(v, r_stat)
        res["outliers"] = [round(v, r_ext) for v in res["outliers"]]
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


def _load_spc_meta() -> dict[str, dict]:
    """Справочник параметров spc_map_table (для Round/Note параметров с Use=0)."""
    meta: dict[str, dict] = {}
    try:
        for r in spec_service.load_spc_map():
            param = str(r.get("Parameter_Name") or "").strip()
            if not param:
                continue
            key = _norm_param_name(param)
            if not key or key in meta:
                continue
            try:
                rnd = int(float(r["Round"])) if r.get("Round") is not None else None
            except (TypeError, ValueError):
                rnd = None
            note = str(r.get("Note_mini") or r.get("Note") or "").strip()
            meta[key] = {"Parameter": param, "Round": rnd, "Note": note}
    except Exception as e:                              # noqa: BLE001
        log.warning("spc_map_table meta: %s", e)
    return meta


# Прямые алиасы имён параметров (нормализованные ключи через _norm_param_name):
# используются для сопоставления запроса пользователя с spc_map и psidata.
_DIRECT_ALIASES: dict[str, set[str]] = {
    "fr": {"f", "fr"},
    "f": {"fr", "f"},
    "c1": {"cq", "c1"},
    "cq": {"c1", "cq"},
    "l1": {"l", "l1"},
    "l": {"l1", "l"},
    "tmax": {"tmax", "extr1"},
    "extr1": {"tmax", "extr1"},
    "tmin": {"tmin", "extr2"},
    "extr2": {"tmin", "extr2"},
    "turnover": {"turnover", "turnover1"},
    "turnover1": {"turnover", "turnover1"},
    "absfmaxfmin": {"absfmaxfmin", "fmaxm"},
    "fmaxm": {"absfmaxfmin", "fmaxm"},
    "rmaxrmin": {"rmaxrmin", "rr1"},
    "rr1": {"rmaxrmin", "rr1"},
    "rcrb": {"rcrb", "rbrc", "rcrbmax", "rbrbmax"},
}

# Для FL/Fs: проверяем сначала одноимённые колонки psidata, и только затем F спецификации
_FREQ_LOAD_ALIASES = {"fl", "fs"}


def _field_variants(field: str) -> set[str]:
    """Нормализованные варианты имени параметра для поиска в spc_map."""
    nk = _norm_param_name(field)
    nf = _norm_name(field)
    out = {nk, nf}
    out |= _DIRECT_ALIASES.get(nk, set())
    return {x for x in out if x}


def _match_spc_item(field: str, spc_map: list[dict]) -> Optional[dict]:
    """Найти параметр в spc_map (сначала точное совпадение, затем прямой алиас)."""
    if not spc_map:
        return None
    f_cf = str(field or "").strip().casefold()
    f_nk = _norm_param_name(field)
    for item in spc_map:
        p = str(item.get("Parameter") or "").strip()
        if p.casefold() == f_cf:
            return item
    # Защита от путаницы Rmax-Rmin vs Rmax/Rmin (у обоих _norm_param_name == 'rmaxrmin')
    for item in spc_map:
        p = str(item.get("Parameter") or "").strip()
        p_cf = p.casefold()
        if ("-" in f_cf or "/" in f_cf) and ("-" in p_cf or "/" in p_cf):
            if ("-" in f_cf) != ("-" in p_cf):
                continue
        if _norm_param_name(p) == f_nk and f_nk:
            return item
    variants = _DIRECT_ALIASES.get(f_nk, set())
    if variants:
        for item in spc_map:
            if _norm_param_name(item.get("Parameter")) in variants:
                return item
    return None


def _extract_values(rows: list[dict], param: str, col: Optional[str],
                    field_map: dict[str, str]) -> tuple[list[float], int]:
    """Извлечь числовые значения параметра (с учётом Fmaxm и диапазона Tmax/Tmin).

    Возвращает (values, filtered_out_of_range_count).
    """
    is_temp = _is_temp_extremum(param) or (col is not None and _is_temp_extremum(col))
    is_fmaxm = _norm_param_name(param) in ("absfmaxfmin", "fmaxm")
    fmax_col = fmin_col = None
    if is_fmaxm and rows:
        cols = list(rows[0].keys())
        fmax_col = resolve_param_column(cols, field_map, "Fmax")
        fmin_col = resolve_param_column(cols, field_map, "Fmin")

    values: list[float] = []
    out_of_range = 0
    for r in rows:
        raw = _cell_value(r, param, col) if col is not None else None
        if raw is None and is_fmaxm and (fmax_col or fmin_col):
            a = abs(_to_float(r.get(fmax_col)) or 0.0) if fmax_col else 0.0
            b = abs(_to_float(r.get(fmin_col)) or 0.0) if fmin_col else 0.0
            if (fmax_col and _to_float(r.get(fmax_col)) is not None) or (
                fmin_col and _to_float(r.get(fmin_col)) is not None
            ):
                raw = max(a, b)
        f = _to_float(raw)
        if f is None:
            continue
        if is_temp and (f < _TEMP_EXTREMUM_MIN or f > _TEMP_EXTREMUM_MAX):
            out_of_range += 1
            continue
        values.append(f)
    return values, out_of_range


def _available_psidata_params(columns: list[str], field_map: dict[str, str]) -> list[str]:
    """Подсказка по доступным измерительным параметрам psidata."""
    reverse = {str(f).casefold(): p for p, f in field_map.items() if p and f}
    skip = {"id", "measure_id", "msk", "spc", "n", "position", "date", "time",
            "status", "status2", "operator", "file", "machinetype",
            "machine_serial", "machine_call_date", "poverka", "pmi", "ko", "ko_f"}
    out: list[str] = []
    for c in columns:
        cl = str(c).strip().casefold()
        if cl in skip:
            continue
        if cl == "extr_1":
            label = "Tmax"
        elif cl == "extr_2":
            label = "Tmin"
        elif cl == "turnover_1":
            label = "TurnOver"
        else:
            label = reverse.get(cl, str(c))
        if label not in out:
            out.append(label)
    return out


def _section_stats(rows: list[dict], fields: Optional[list[str]],
                   field_map: dict[str, str],
                   spc_meta: Optional[dict[str, dict]] = None) -> dict:
    """Статистика одной группы строк (одна спецификация)."""
    first = rows[0]
    spc_raw = str(first.get("Spc") or "")
    spec_row = load_spec_row(spc_raw)
    spc_name = str((spec_row or {}).get("Name") or spc_raw)
    spc_map = build_archive_spc_map(spec_row)
    spc_meta = spc_meta or {}
    columns = list(first.keys())
    log.info("Статистика: секция %r (спец. %r) — строк %d, колонок %d, "
             "параметров спецификации %d, запрошены: %s",
             spc_raw, spc_name, len(rows), len(columns), len(spc_map),
             fields or "(по умолчанию Fr/R)")

    all_mode = bool(fields and "*" in fields)
    explicit_fields = [f for f in (fields or []) if f and f != "*"]

    if not spc_map and not explicit_fields:
        # Спецификация не найдена в `specification` — считаем базовые F/R из psidata
        explicit_fields = list(DEFAULT_FIELDS)

    stats: dict[str, dict] = {}
    order: list[str] = []
    no_data: list[str] = []
    not_found: list[str] = []

    def _add_stat(param_name: str, values: list[float], vmin, vmax, rnd, note: str = ""):
        if param_name in stats:
            return
        order.append(param_name)
        st = _param_stats(values, vmin, vmax, rnd)
        st["norm_min"] = vmin
        st["norm_max"] = vmax
        st["has_norm"] = (vmin is not None or vmax is not None)
        if note and note != param_name:
            st["note"] = note
        stats[param_name] = st

    if explicit_fields:
        for req in explicit_fields:
            req_nk = _norm_param_name(req)
            item = _match_spc_item(req, spc_map)
            col: Optional[str] = None
            param_label = req
            vmin = vmax = rnd = None
            note = ""

            # Для FL/Fs проверяем, есть ли в psidata отдельная колонка FL/Fs с данными,
            # чтобы запрос по FL не подменялся колонкой Fr от параметра F.
            if item is None and req_nk in _FREQ_LOAD_ALIASES:
                direct_col = resolve_param_column(columns, field_map, req, None)
                if direct_col is not None:
                    vals_direct, oor = _extract_values(rows, req, direct_col, field_map)
                    if vals_direct:
                        meta = spc_meta.get(req_nk) or {}
                        _add_stat(meta.get("Parameter") or req, vals_direct,
                                  None, None, meta.get("Round"), meta.get("Note", ""))
                        continue
                # Фолбэк на параметр F спецификации (когда LoadType != SERIES хранит FL в F)
                item = _match_spc_item("F", spc_map)

            if item is not None:
                param_label = item["Parameter"]
                col = resolve_param_column(columns, field_map, param_label, item)
                vmin, vmax, rnd = item.get("Min"), item.get("Max"), item.get("Round")
                note = str(item.get("Note_mini") or item.get("Note") or "")
            else:
                col = resolve_param_column(columns, field_map, req, None)
                meta = spc_meta.get(req_nk) or {}
                if meta:
                    param_label = meta.get("Parameter") or req
                    rnd = meta.get("Round")
                    note = meta.get("Note", "")

            is_fmaxm = req_nk in ("absfmaxfmin", "fmaxm") or _norm_param_name(param_label) in ("absfmaxfmin", "fmaxm")
            if col is None and not is_fmaxm:
                log.info("Статистика «%s»: параметр %r не найден ни в спецификации, "
                         "ни в колонках psidata (%s)", spc_name, req,
                         ", ".join(sorted(columns)[:20]))
                not_found.append(req)
                continue

            values, oor = _extract_values(rows, param_label, col, field_map)
            log.info("Статистика «%s»: параметр %r (колонка %s) — значений %d "
                     "из %d строк%s", spc_name, param_label, col, len(values),
                     len(rows),
                     f", отфильтровано {oor} вне [{_TEMP_EXTREMUM_MIN:g}; "
                     f"+{_TEMP_EXTREMUM_MAX:g}] °C" if oor else "")
            if not values:
                msg = f"{param_label}: нет корректных значений"
                if oor:
                    msg += f" (отфильтровано {oor} вне [{_TEMP_EXTREMUM_MIN:g}; +{_TEMP_EXTREMUM_MAX:g}] °C)"
                no_data.append(msg)
                continue
            _add_stat(param_label, values, vmin, vmax, rnd, note)
    else:
        # Без явных параметров -> F и R (или все параметры спецификации, если F/R отсутствуют)
        if all_mode:
            target_items = list(spc_map)
        else:
            default_variants = set().union(*(_field_variants(f) for f in DEFAULT_FIELDS))
            target_items = [
                it for it in spc_map
                if _norm_param_name(it["Parameter"]) in default_variants
                or _norm_name(it["Parameter"]) in default_variants
            ]
            if not target_items:
                target_items = list(spc_map)
        for item in target_items:
            param = item["Parameter"]
            col = resolve_param_column(columns, field_map, param, item)
            is_fmaxm = _norm_param_name(param) in ("absfmaxfmin", "fmaxm")
            if col is None and not is_fmaxm:
                continue
            values, _ = _extract_values(rows, param, col, field_map)
            if not values:
                continue
            note = str(item.get("Note_mini") or item.get("Note") or "")
            _add_stat(param, values, item.get("Min"), item.get("Max"),
                      item.get("Round"), note)
        if all_mode:
            for extra in ("Tmax", "Tmin"):
                if any(_norm_param_name(p) in _DIRECT_ALIASES.get(extra.lower(), {extra.lower()}) for p in stats):
                    continue
                col = resolve_param_column(columns, field_map, extra, None)
                if col is None:
                    continue
                values, _ = _extract_values(rows, extra, col, field_map)
                if not values:
                    continue
                meta = spc_meta.get(_norm_param_name(extra)) or {}
                _add_stat(meta.get("Parameter") or extra, values, None, None,
                          meta.get("Round"), meta.get("Note", ""))

    if explicit_fields and not stats:
        if no_data and not not_found:
            return {"error": f"Нет данных для расчёта ({spc_name or '—'}): " + "; ".join(no_data)}
        known_spc = sorted({i["Parameter"] for i in spc_map})
        known_psi = _available_psidata_params(columns, field_map)[:18]
        parts = []
        if not_found:
            parts.append(f"Параметры {', '.join(not_found)} не найдены "
                         f"в спецификации {spc_name or '—'} и в psidata")
        if no_data:
            parts.append("; ".join(no_data))
        hints = []
        if known_spc:
            hints.append(f"В спецификации: {', '.join(known_spc)}")
        if known_psi:
            hints.append(f"В psidata: {', '.join(known_psi)}")
        return {"error": "; ".join(parts) or "Не удалось найти запрошенные параметры",
                "hint": " | ".join(hints) if hints else None}
    if not stats:
        return {"error": "Нет числовых значений ни по одному параметру"}

    section_notes: list[str] = []
    if not_found:
        section_notes.append(f"Не найдены в выборке ({spc_name or '—'}): {', '.join(not_found)}")
    if no_data:
        section_notes.extend(f"{spc_name or '—'}: {m}" for m in no_data)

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
        "notes": section_notes,
    }


def compute_stats(msk: Optional[str] = None,
                  numbers: Optional[list[str]] = None,
                  measure_id: Optional[int] = None,
                  field: Optional[str] = None,
                  fields: Optional[list[str]] = None,
                  spc: Optional[str] = None,
                  rtype: Optional[str] = None,
                  date_from: Optional[str] = None,
                  date_to: Optional[str] = None,
                  msks: Optional[list[str]] = None,
                  measure_ids: Optional[dict] = None,
                  mode: Optional[str] = None) -> dict:
    """
    Статистика ПСИ-измерений по параметрам спецификации и таблицы psidata.

    Выборка: МСК / несколько МСК (msks) / номера резонаторов / ID замера /
    спецификация / тип резонаторов (NameR), опционально за период
    (date_from..date_to, date_to не включается). Без указания параметров
    считаются F/R. Тип из нескольких спецификаций -> секция на каждую
    спецификацию. Несколько МСК: mode='combined' — одна объединённая
    секция на спецификацию по всем МСК (по умолчанию), mode='split' —
    секция на каждый МСК; без явного mode возвращается ask_mode.
    measure_ids — «МСК -> выбранный замер (int-ID или дата)» после
    выбора пользователем.
    """
    want_fields = [f for f in (fields or ([field] if field else [])) if f]
    if not msks and msk:
        msks = [msk]
    log.info("Статистика: запрос — МСК=%r, МСК-список=%r, номеров=%d, "
             "замер=%r, замеры=%r, спец=%r, тип=%r, параметры=%s, период=%s..%s, "
             "режим=%r",
             msk, msks, len(numbers or []), measure_id,
             measure_ids or {}, spc, rtype,
             want_fields or "(по умолчанию Fr/R)", date_from, date_to, mode)
    if not msks and not numbers and not measure_id and not spc and not rtype:
        log.warning("Статистика: пустой запрос — не заданы МСК/номера/замер/"
                    "спецификация/тип")
        return {"error": "Нужны МСК, номера резонаторов, ID замера, "
                         "спецификация или тип резонаторов",
                "hint": "Пример: статистика мск 456, статистика мск 456 "
                        "Tmax/Tmin, статистика мск 26-6537, 26-6597 по Tmin, "
                        "статистика тип РК450 за 2024, статистика JN4450-JN4455"}
    spc_names: Optional[list[str]] = None
    type_name: Optional[str] = None
    if rtype:
        t = resolve_type_specs(rtype)
        if t.get("error"):
            log.warning("Статистика: тип %r не разрешён: %s", rtype, t["error"])
            return t
        spc_names = t["names"]
        type_name = t["type"]
        log.info("Статистика: тип %r -> спецификации: %s", rtype, spc_names)
    multi_msk = bool(msks and len(msks) > 1)
    if multi_msk and mode not in ("combined", "split"):
        # не задан режим объединения — спросить (одна общая или по каждому)
        log.info("Статистика: %d МСК без указания режима — запрошен выбор "
                 "(общая/раздельно)", len(msks))
        return {"ask_mode": True, "msks": msks,
                "fields": want_fields or None,
                "hint": "Укажите режим: 1 — общая по всем МСК, 2 — раздельно"}
    res = _fetch_rows(None if multi_msk else msk, numbers, measure_id,
                      spc=spc, spc_names=spc_names,
                      date_from=date_from, date_to=date_to,
                      msks=msks if multi_msk else None,
                      measure_ids=measure_ids)
    if res.get("error"):
        log.warning("Статистика: выборка не удалась — %s (hint: %s)",
                    res["error"], res.get("hint"))
        return res
    rows: list[dict] = res["rows"]
    msk_resolved: Optional[str] = res.get("msk_resolved")
    msks_resolved: dict[str, str] = res.get("msks_resolved") or {}
    if msks:
        # подставляем разрешённые варианты МСК (как записано в psidata)
        msks = [msks_resolved.get(m, m) for m in msks]
        if multi_msk:
            msk = None
        elif msks:
            msk = msks[0]
    elif msk_resolved and msk_resolved != msk:
        # вариант, реально записанный в psidata («26-6538****» и т.п.), —
        # используем его дальше и показываем пользователю
        log.info("Статистика: МСК %r разрешён как «%s» (значение в psidata)",
                 msk, msk_resolved)
        msk = msk_resolved
    period = bool(date_from or date_to)
    if measure_id is None and not spc and not rtype and not period \
            and not measure_ids:
        choice = _choose_measures(rows, msks=msks)
        if choice:
            if "by_msk" in choice:
                log.info("Статистика: несколько замеров у нескольких МСК — "
                         "запрошен выбор по каждому МСК")
                return {"choose_measures_msk": choice["by_msk"],
                        "msks": msks,
                        "msks_resolved": msks_resolved or None,
                        "hint": "У одного или нескольких МСК несколько "
                                "замеров — укажите замер для каждого"}
            measures = choice["measures"]
            log.info("Статистика: МСК %r имеет %d замеров — запрошен выбор",
                     choice["msk"], len(measures))
            return {"choose_measures": measures, "msk": choice["msk"],
                    "msk_resolved": msk_resolved,
                    "msks_resolved": msks_resolved or None,
                    "hint": "Укажите номер замера — статистика считается по "
                            "одному замеру, чтобы не смешивать разные даты"}

    field_map = _load_field_map()
    log.info("Статистика: карта колонок psidata — %d параметров", len(field_map))
    spc_meta = _load_spc_meta()
    # grouped: combined — одна секция на спецификацию (все МСК вместе);
    # split — по (МСК, спецификация)
    grouped: dict[tuple, list[dict]] = {}
    for r in rows:
        spc_raw = str(r.get("Spc") or "").strip()
        msk_key = str(r.get("MSK") or "").strip()
        if multi_msk and mode == "split":
            grouped.setdefault((msk_key, spc_raw), []).append(r)
        else:
            grouped.setdefault(("", spc_raw), []).append(r)
    sections: list[dict] = []
    errors: list[str] = []
    hints: list[str] = []
    keys = list(grouped)
    if multi_msk and mode == "split":
        msk_order = {m: i for i, m in enumerate(msks or [])}
        keys.sort(key=lambda k: (msk_order.get(k[0], 999), k[0], k[1]))
    for key in keys[:_MAX_SECTIONS]:
        sec_rows = grouped[key]
        if multi_msk and mode == "split":
            for r in sec_rows:
                # секция помнит свой МСК для шапки
                r.setdefault("_msk", key[0])
        sec = _section_stats(sec_rows, want_fields, field_map, spc_meta)
        if sec.get("error"):
            log.warning("Статистика: секция %r — %s", key, sec["error"])
            errors.append(sec["error"])
            if sec.get("hint"):
                hints.append(sec["hint"])
            continue
        if sec.get("notes"):
            errors.extend(sec["notes"])
        if multi_msk and mode == "split":
            sec["msk"] = key[0]
        sections.append(sec)
        log.info("Статистика: секция %r — записей %d, параметры: %s",
                 key, sec.get("records", 0),
                 ", ".join(f"{p}(N={sec['stats'][p]['n']})"
                           for p in sec.get("order") or []))
    if len(grouped) > _MAX_SECTIONS:
        errors.append(f"Показаны первые {_MAX_SECTIONS} групп из "
                      f"{len(grouped)}")
    if not sections:
        log.warning("Статистика: ни одной секции не рассчитано — %s",
                    errors[:3])
        if len(errors) == 1:
            out = {"error": errors[0]}
            if hints:
                out["hint"] = hints[0]
            return out
        return {"error": "Не удалось рассчитать статистику",
                "hint": " | ".join(errors[:3])}

    records = sum(s["records"] for s in sections)
    log.info("Статистика: расчёт завершён — секций %d, записей %d "
             "(МСК=%r, тип=%r, режим=%s, период=%s..%s)",
             len(sections), records, msks or msk, type_name or rtype,
             mode or ("split" if multi_msk else "—"), date_from, date_to)
    combined = bool(multi_msk and mode == "combined")
    all_dates = {str(r.get("Date") or "")[:16] for r in rows} - {""}
    for sec in sections:
        if combined:
            sec["msks_combined"] = sorted(
                {str(r.get("MSK") or "").strip() for r in rows
                 if str(r.get("MSK") or "").strip()})
            # одна секция по всем МСК может объединять разные даты замеров —
            # дату и ID замера из шапки убираем, чтобы не показывать
            # одну из многих
            if len(all_dates) > 1:
                sec["date"] = ""
            sec["measure_id"] = None
    out = {
        # МСК показываем, только если пользователь его задал
        "msk": msk or "",
        "msks": msks if multi_msk else None,
        "mode": mode if multi_msk else None,
        "rtype": type_name or rtype,
        "period_from": date_from,
        "period_to": _shift_day(date_to),
        "sections": sections,
        "records": records,
        "truncated": len(rows) >= _MAX_ROWS,
        "notes": errors or None,
    }
    return out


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


def _fmt(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        if abs(v) >= 10000:
            return f"{v:,.0f}".replace(",", " ")
        return f"{v:g}"
    return str(v)


def _fmt_norm_badge(s: dict) -> str:
    mn = s.get("norm_min")
    mx = s.get("norm_max")
    if mn is not None and mx is not None:
        return f"`норма: {_fmt(mn)} … {_fmt(mx)}`"
    if mn is not None:
        return f"`норма: ≥ {_fmt(mn)}`"
    if mx is not None:
        return f"`норма: ≤ {_fmt(mx)}`"
    return "_норма не задана_"


def format_stats_message(res: dict) -> str:
    """Компактный карточный вывод статистики (читается на телефоне и ПК)."""
    if res.get("error"):
        return f"[ERR] {res['error']}"
    title = "📊 *Статистика измерений (ПСИ)*"
    head_parts = []
    if res.get("rtype"):
        head_parts.append(f"Тип: *{res['rtype']}*")
    if res.get("msks"):
        head_parts.append("МСК: *" + ", ".join(res["msks"]) + "*")
    elif res.get("msk"):
        head_parts.append(f"МСК: *{res['msk']}*")
    period = format_period(res.get("period_from"), res.get("period_to"))
    if period:
        head_parts.append(f"Период: `{period}`")
    lines = [title]
    if head_parts:
        lines.append(" · ".join(head_parts))
    lines.append(
        f"Записей всего: *{res.get('records')}*"
        + (" _(выборка ограничена)_" if res.get("truncated") else "")
    )
    sections = res.get("sections") or []
    for idx, sec in enumerate(sections):
        lines.append("")
        if idx > 0:
            lines.append("────────────────────")
        lines.extend(_format_section(sec))
    notes = res.get("notes")
    if notes:
        lines.append("")
        for n in notes:
            lines.append(f"⚠️ {n}")
    lines.append("")
    lines.append(
        "ℹ️ _ПСИ (psidata). Выбросы — по IQR (1.5×), "
        "вне норм — по Min/Max спецификации. Без параметра считаются F/R._"
    )
    return "\n".join(lines)


def _format_section(sec: dict) -> list[str]:
    lines: list[str] = []
    sub = [f"📋 *{sec.get('spc') or '—'}*"]
    if sec.get("msk"):
        sub.append(f"МСК: *{sec['msk']}*")
    if sec.get("msks_combined"):
        sub.append("МСК: *" + ", ".join(sec["msks_combined"]) + "*")
    if sec.get("measure_id"):
        sub.append(f"замер `{sec['measure_id']}`")
    if sec.get("date"):
        sub.append(f"`{sec['date']}`")
    if sec.get("msk_count", 0) > 1 and not sec.get("msks_combined"):
        sub.append(f"МСК: *{sec['msk_count']}*")
    lines.append(" · ".join(sub))
    lines.append(
        f"Записей: *{sec.get('records')}* "
        f"(✅ годных *{sec.get('good')}* · ❌ брак *{sec.get('bad')}*)"
    )

    for param in sec.get("order") or []:
        s = sec["stats"][param]
        norm_badge = _fmt_norm_badge(s)
        note = s.get("note")
        label = f"🔹 *{param}*" + (f" _{note}_" if note else "")
        lines.append("")
        lines.append(f"{label}  {norm_badge}")

        n_val = s.get("n") or 0
        if s.get("has_norm"):
            out_n = s.get("out_norm") or 0
            if out_n == 0:
                norm_status = "✅ *0*"
            else:
                pct = (out_n / n_val * 100.0) if n_val else 0.0
                norm_status = f"⚠️ *{out_n}* ({pct:.1f}%)"
            lines.append(f"  • N: *{n_val}* · Вне норм: {norm_status}")
        else:
            lines.append(f"  • N: *{n_val}*")

        lines.append(f"  • Мин / Макс: `{_fmt(s.get('min'))}` … `{_fmt(s.get('max'))}`")
        lines.append(
            f"  • Среднее: `{_fmt(s.get('mean'))}` · "
            f"Медиана: `{_fmt(s.get('median'))}` · "
            f"СтОткл: `{_fmt(s.get('stdev'))}`"
        )
        outliers = s.get("outliers") or []
        if outliers:
            out_str = ", ".join(_fmt(v) for v in outliers[:_MAX_OUTLIERS_SHOWN])
            if len(outliers) > _MAX_OUTLIERS_SHOWN:
                out_str += f" (+{len(outliers) - _MAX_OUTLIERS_SHOWN})"
            lines.append(f"  • Выбросы IQR: `{out_str}`")
        else:
            lines.append("  • Выбросы IQR: нет")
    return lines


def _aligned_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    """Моноширинная таблица с │-разделителями (сохранена для совместимости)."""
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
