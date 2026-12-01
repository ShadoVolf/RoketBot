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
        "desc": ("расчёт статистики измерений (N, мин/макс, среднее, медиана, "
                 "СтОткл, выбросы IQR, брак по нормам) по МСК или номерам"),
        "params": {"msk": "str", "numbers": "list[str]",
                   "measure_id": "int",
                   "spc": "str (спецификация — агрегат по всем её МСК)",
                   "field": "str (параметр: Fr, Fs, FL, R, C0, C1, L1, Q — "
                            "или имя параметра спецификации)"},
    },
}

_INTENT_KEYS = frozenset(INTENTS)
_PARAM_LIST_KEYS = frozenset({"numbers"})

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
  * Параметр статистики: Fr, Fs, FL, R, C0, C1, L1, Q или имя параметра спецификации.
  * Если запрос не относится ни к одному интенту — ответь {{"intent": "unknown", "params": {{}}}}.
Примеры:
  «нормы на РК507-98,415М-220» -> {{"intent": "spec_show", "params": {{"spc": "РК507-98,415М-220"}}}}
  «протокол по мск 456 для JN4450-JN4451» -> {{"intent": "protocol_search", "params": {{"msk": "456", "numbers": ["JN4450", "JN4451"]}}}}
  «какая статистика по FL на мск 456» -> {{"intent": "stat", "params": {{"msk": "456", "field": "FL"}}}}
  «привет» -> {{"intent": "unknown", "params": {{}}}}"""


def _build_system_prompt() -> str:
    lines = []
    for name, spec in INTENTS.items():
        params = "; ".join(f"{k}: {v}" for k, v in spec.get("params", {}).items())
        lines.append(f"  * {name} — {spec['desc']}"
                     + (f" (параметры: {params})" if params else ""))
    return _SYSTEM_PROMPT.format(intents="\n".join(lines))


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
        elif key in ("protokol_id", "measure_id"):
            try:
                out[key] = int(float(str(val).replace(",", ".")))
            except (TypeError, ValueError):
                continue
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
