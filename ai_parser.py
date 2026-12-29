"""
AI-разбор свободных запросов через LLM — аналог nl_query() из модуля
Assistant (DashBoard_New), адаптированный под интенты RocketBot.

Логика как в ассистенте: детерминированные парсеры первыми
(chat_parser.parse), LLM подключается как фолбэк для «нестандартных»
формулировок («мне нужны нормы на рк507-98,415м-220», «покажи, что мерили
на мск 456 в past пятницу» и т.п.).

Возвращает {'intent': str, 'params': dict} или None — тот же контракт,
что chat_parser.parse, поэтому handlers.py не различает источник разбора.
"""
from __future__ import annotations

import datetime
import json
import logging
import re
from typing import Optional

import llm_client
from chat_parser import parse_numbers_input

log = logging.getLogger(__name__)

# Интенты и схемы параметров — зеркало обработчиков handlers._do_*
INTENTS: dict[str, dict] = {
    "help": {
        "desc": "справка по командам бота",
        "params": {},
    },
    "spec_show": {
        "desc": "таблица норм спецификации по коду (например «нормы на РК507-98.415М-220»)",
        "params": {"spc": "str (код спецификации, обязателен)",
                   "pdf": "bool (прислать PDF, по умолчанию false)"},
        "required": ["spc"],
    },
    "spec_list": {
        "desc": "поиск/список спецификаций по подстроке",
        "params": {"search": "str (подстрока имени, может быть пустой)"},
    },
    "intervals": {
        "desc": "температурные интервалы спецификации или профиль по имени",
        "params": {"spc": "str (код спецификации)", "profile": "str (имя профиля)"},
    },
    "interval_list": {
        "desc": "список температурных профилей/интервалов",
        "params": {"search": "str (подстрока, может быть пустой)"},
    },
    "protocol_search": {
        "desc": "найти сохранённые протоколы по МСК и/или номерам резонаторов",
        "params": {"msk": "str (номер МСК)",
                   "protokol_id": "int",
                   "numbers": "list[str] (номера резонаторов, диапазоны развернуть)",
                   "psi_type": "str («ПСИ» или «ОТК»)"},
    },
    "protocol_info": {
        "desc": "реквизиты протокола по ID",
        "params": {"protokol_id": "int (обязателен)"},
        "required": ["protokol_id"],
    },
    "protocol_pdf": {
        "desc": "PDF протокола измерений в чат (по МСК/номерам или ID)",
        "params": {"msk": "str", "protokol_id": "int",
                   "numbers": "list[str]",
                   "psi_type": "str («ПСИ» или «ОТК»)"},
    },
    "tchx": {
        "desc": "замеры резонатора: спецификация + графики ТЧХ и R",
        "params": {"numbers": "list[str] (номера резонаторов)",
                   "measure_id": "int"},
    },
    "stat": {
        "desc": ("расчёт статистики измерений ПСИ (N, мин/макс, среднее, "
                 "медиана, СтОткл, выбросы IQR, брак по нормам) по МСК "
                 "(можно нескольким через запятую), номерам, спецификации "
                 "или типу резонаторов, за период"),
        "params": {"msk": "str", "msks": "list[str] (несколько МСК, если в "
                             "запросе перечислено больше одного)",
                   "mode": "str (для нескольких МСК: \"combined\" — одна общая "
                          "сводка по всем МСК вместе (слова «общая», "
                          "«сводная», «вместе»), \"split\" — своя секция по "
                          "каждому МСК (слова «раздельно», «отдельно», "
                          "«по каждому»); если не указано — не задавать, "
                          "бот спросит)",
                   "numbers": "list[str]",
                   "measure_id": "int",
                   "spc": "str (спецификация — агрегат по всем её МСК)",
                   "rtype": "str (тип резонаторов, например РК450)",
                   "fields": "list[str] (параметры: Fr, Fs, FL, R, C0, C1, "
                             "L1, Q, Tmax, Tmin, Fmax, Fmin, Rmax, Rmin, Rmax-Rmin "
                             "или имена параметров спецификации, либо [\"*\"] для всех; "
                             "если не задано, считаются Fr и R)",
                   "field": "str (одиночный параметр, как fields из 1 шт.)",
                   "date_from": "str ISO YYYY-MM-DD (начало периода)",
                   "date_to": "str ISO YYYY-MM-DD (конец периода)",
                   "pdf": "bool (нужен PDF-отчёт)"},
    },
    "w2200": {
        "desc": ("состояние установок ПСИ W2200 из таблицы w2200_status "
                 "(камеры RUN/STOP, температуры Set/Actual, тревоги) и "
                 "скриншоты экранов установок из w2200_last_screen (PNG "
                 "читается из БД); пароль не нужен"),
        "params": {"cmd": "str (\"status\" — таблица состояния, \"screens\" — "
                          "последние скриншоты всех установок, \"screen\" — "
                          "последний скриншот ОДНОЙ установки картинкой в чат)",
                   "inst": "str (серийный номер установки, например 76648, "
                             "или её ID/IP; не указан — по всем установкам)"},
    },
}

_INTENT_KEYS = frozenset(INTENTS)
_PARAM_LIST_KEYS = frozenset({"numbers", "fields"})
_PARAM_STR_LIST_KEYS = frozenset({"msks"})

_SYSTEM_PROMPT = """Ты — парсер команд ассистента по измерениям кварцевых резонаторов.
Преобразуй запрос пользователя в одну команду строго в формате JSON:
{{"intent": "<имя>", "params": {{...}}}}
Доступные интенты:
{intents}
Правила:
  * Отвечай ТОЛЬКО JSON, без пояснений и без markdown-блока.
  * Номера резонаторов вида «JN4450-JN4455» разворачивай в список JN4450...JN4455.
  * Коды спецификаций сохраняй как есть («РК507-98,415М-220» -> spc="РК507-98,415М-220").
  * Тип измерения: «ПСИ» или «ОТК» (psi_type). Если не сказано — не указывай.
  * Параметр статистики: Fr, Fs, FL, R, C0, C1, L1, Q, Tmax, Tmin, Fmax, Fmin, Rmax, Rmin, Rmax-Rmin или имя параметра спецификации (для всех параметров — ["*"]).
  * Период («за 2024», «за январь 2025», «за 01.01.2024-30.06.2024», «за последние 30 дней») -> date_from/date_to в формате YYYY-MM-DD; date_to — включительно.
  * Тип резонаторов («тип РК450», «по РК450») -> rtype="РК450".
  * Если запрос не относится ни к одному интенту — ответь {{"intent": "unknown", "params": {{}}}}.
Примеры:
  «нормы на РК507-98,415М-220» -> {{"intent": "spec_show", "params": {{"spc": "РК507-98,415М-220"}}}}
  «протокол по мск 456 для JN4450-JN4451» -> {{"intent": "protocol_search", "params": {{"msk": "456", "numbers": ["JN4450", "JN4451"]}}}}
  «какая статистика по FL на мск 456» -> {{"intent": "stat", "params": {{"msk": "456", "fields": ["FL"]}}}}
  «статистика по мск 26-6537, 26-6597 по Tmin» -> {{"intent": "stat", "params": {{"msk": "26-6537", "msks": ["26-6537", "26-6597"], "fields": ["Tmin"]}}}}
  «общая статистика по мск 26-6537, 26-6597 по Tmin» -> {{"intent": "stat", "params": {{"msk": "26-6537", "msks": ["26-6537", "26-6597"], "mode": "combined", "fields": ["Tmin"]}}}}
  «статистика по типу РК450 за 2024 год в pdf» -> {{"intent": "stat", "params": {{"rtype": "РК450", "date_from": "2024-01-01", "date_to": "2024-12-31", "pdf": true}}}}
  «покажи состояние установок w2200» -> {{"intent": "w2200", "params": {{"cmd": "status"}}}}
  «пришли последний скриншот установки 76648» -> {{"intent": "w2200", "params": {{"cmd": "screen", "inst": "76648"}}}}
  «привет» -> {{"intent": "unknown", "params": {{}}}}"""


def _build_system_prompt() -> str:
    lines = []
    for name, spec in INTENTS.items():
        params = "; ".join(f"{k}: {v}" for k, v in spec.get("params", {}).items())
        lines.append(f"  * {name} — {spec['desc']}"
                     + (f" (параметры: {params})" if params else ""))
    return _SYSTEM_PROMPT.format(intents="\n".join(lines))


_FIELD_ALIAS = {
    "F": "Fr", "FR": "Fr", "R": "R",
    "TMAX": "Tmax", "T_MAX": "Tmax", "EXTR_1": "Tmax",
    "TMIN": "Tmin", "T_MIN": "Tmin", "EXTR_2": "Tmin",
    "FL": "FL", "FS": "Fs", "CQ": "C1", "L": "L1",
    "FMAX": "Fmax", "FMIN": "Fmin", "FMAXM": "Fmaxm",
    "RMAX": "Rmax", "RMIN": "Rmin", "R25": "R25", "F25": "F25",
    "RMAX-RMIN": "Rmax-Rmin", "RR1": "Rmax-Rmin",
    "RMAX/RMIN": "Rmax/Rmin", "RC_RB": "Rc_Rb", "RC/RB": "Rc_Rb",
    "FPTp/2": "Fptp/2", "FPTP/2": "Fptp/2", "F0-FL": "F0-FL",
    "TURNOVER": "TurnOver", "TURNOVER_1": "TurnOver",
    "ВСЕ": "*", "ALL": "*",
}
_COMPOUND_SLASH_RE = re.compile(
    r"(Rmax\s*/\s*Rmin|Rc\s*/\s*Rb|Rb\s*/\s*Rc|Fptp\s*/\s*2|\([^)]+\)/R25(?:\*100%?)?)",
    re.I,
)


def _split_fields(val) -> list[str]:
    """«F/R», «Tmax/Tmin», «Fr и R», ["Tmax", "Tmin"] -> нормализованный список."""
    raw_items = list(val) if isinstance(val, (list, tuple)) else [val]
    items: list[str] = []
    for raw in raw_items:
        s = str(raw or "").strip()
        if not s:
            continue
        preserved: list[str] = []
        def _stash(m: re.Match) -> str:
            preserved.append(re.sub(r"\s+", "", m.group(0)))
            return f"__CMP_{len(preserved) - 1}__"
        masked = _COMPOUND_SLASH_RE.sub(_stash, s)
        for part in re.split(r"[/,;]|\s+и\s+", masked):
            part = part.strip()
            for idx, val_cmp in enumerate(preserved):
                part = part.replace(f"__CMP_{idx}__", val_cmp)
            if part:
                items.append(part)
    out: list[str] = []
    for it in items:
        up = it.strip().upper()
        if not up:
            continue
        f = _FIELD_ALIAS.get(up, it.strip())
        if f not in out:
            out.append(f)
    return out


def _parse_iso_date(val) -> Optional[datetime.date]:
    s = str(val).strip().replace("/", ".")
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})", s)
    if m:
        d, mo, y = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if y < 100:
            y += 2000
        try:
            return datetime.date(y, mo, d)
        except ValueError:
            return None
    try:
        return datetime.date.fromisoformat(s)
    except ValueError:
        return None


def _extract_json(text: str) -> Optional[dict]:
    """Достать JSON-объект из ответа модели (с ограждениями от мусора)."""
    if not text:
        return None
    text = re.sub(r"```(?:json)?", "", text).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _coerce_params(intent: str, params) -> dict:
    """Оставить только разрешённые ключи интента и поправить типы."""
    allowed = INTENTS.get(intent, {}).get("params") or {}
    out: dict = {}
    if not isinstance(params, dict):
        return out
    for key, spec in allowed.items():
        if key not in params or params[key] in (None, ""):
            continue
        val = params[key]
        if key in _PARAM_LIST_KEYS:
            if isinstance(val, str):
                val = parse_numbers_input(val) or [val.strip()]
            elif isinstance(val, (list, tuple)):
                nums: list[str] = []
                for item in val:
                    nums.extend(parse_numbers_input(str(item))
                                or [str(item).strip()])
                val = [n for n in nums if n]
            else:
                continue
            if val:
                out[key] = val
        elif key in _PARAM_STR_LIST_KEYS:
            # несколько МСК: строки или список строк «как есть»
            if isinstance(val, str):
                val = [v.strip() for v in re.split(r"[,;]", val) if v.strip()]
            elif isinstance(val, (list, tuple)):
                val = [str(v).strip() for v in val if str(v).strip()]
            else:
                continue
            if len(val) == 1 and "msk" not in out:
                out["msk"] = val[0]          # один МСК — как msk
            elif val:
                out[key] = val
                out.setdefault("msk", val[0])
        elif key == "protokol_id":
            try:
                out[key] = int(float(str(val).replace(",", ".")))
            except (TypeError, ValueError):
                continue
        elif key == "measure_id":
            # замер: int (Measure_ID) или строка-дата (замеры без ID
            # различаются датой; может прийти «2024-11-14» или с временем)
            if isinstance(val, str) and re.match(
                    r"\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?$",
                    val.strip()):
                out[key] = val.strip()
            else:
                try:
                    out[key] = int(float(str(val).replace(",", ".")))
                except (TypeError, ValueError):
                    continue
        elif key == "mode":
            mv = str(val).strip().lower()
            if mv in ("combined", "split"):
                out[key] = mv
        elif key == "cmd":
            # w2200: нормализация подкоманды из фразы LLM
            mv = str(val).strip().lower()
            if mv in ("screen", "скрин", "shot", "последний", "last",
                      "картинка", "картинку"):
                out[key] = "screen"
            elif mv in ("screens", "скрины", "list", "список", "все"):
                out[key] = "screens"
            else:
                out[key] = "status"
        elif key == "fields":
            fl = _split_fields(val)
            if fl:
                out[key] = fl
        elif key in ("date_from", "date_to"):
            d = _parse_iso_date(val)
            if d is None:
                continue
            # в compute_stats дата_to — исключающая граница; LLM отдаёт включительно
            if key == "date_to":
                d += datetime.timedelta(days=1)
            out[key] = d.isoformat()
        elif key == "pdf":
            out[key] = str(val).strip().lower() in ("1", "true", "yes", "да")
        else:
            out[key] = str(val).strip()
    # протокол ID без МСК/номеров в protocol_pdf — валидный сценарий
    for req in INTENTS.get(intent, {}).get("required", []):
        if req not in out:
            return {}
    return out


def parse(text: str, context: Optional[dict] = None) -> Optional[dict]:
    """Разобрать запрос LLM. Контракт как chat_parser.parse."""
    if not text or not text.strip():
        return None
    messages = [
        {"role": "system", "content": _build_system_prompt()},
        {"role": "user", "content": text.strip()},
    ]
    if context:
        ctx = "; ".join(f"{k}={v}" for k, v in context.items())
        messages.insert(1, {"role": "user",
                            "content": f"Контекст: {ctx}"})
    try:
        answer = llm_client.chat(messages)
    except llm_client.LLMError as e:
        log.warning("AI-разбор недоступен: %s", e)
        return None
    data = _extract_json(answer)
    if not data:
        log.warning("AI-разбор: не удалось извлечь JSON из %r", answer[:200])
        return None
    intent = str(data.get("intent") or "").strip().lower()
    if intent not in _INTENT_KEYS:
        log.info("AI-разбор: неизвестный интент %r", intent)
        return None
    params = _coerce_params(intent, data.get("params"))
    required = INTENTS[intent].get("required") or []
    if required and any(req not in params for req in required):
        log.info("AI-разбор: нет обязательных параметров %s для %s",
                 required, intent)
        return None
    log.info("AI-разбор: intent=%s params=%s", intent, params)
    return {"intent": intent, "params": params}
