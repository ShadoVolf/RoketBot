"""Детерминированный разбор запросов чата (без LLM).

Поддерживаемые формулировки:
  * «спецификация РК507-98.415М-220» / просто код спецификации сообщением
  * «спецификация РК411» / «РК411» — имя или часть имени без частоты:
    одна подходящая — сразу таблица, несколько — нумерованный выбор
    спецификации (ответьте номером, «отмена» — сброс)
  * «спецификация pdf РК507-98.415М-220»      — то же + PDF в чат
  * «список спецификаций [текст]»
  * «температурные интервалы РК507-98.415М-220» — интервалы спецификации
  * «интервал -30...60 step 5» / «профиль -30...60 step 5» — профиль по имени
  * «список интервалов [текст]» / «список профилей»
  * «протоколы мск 456» / «найди протоколы на МСК 456»
  * «протокол ID 42» / «42»                    — реквизиты протокола
  * «протокол pdf мск 456 номера JN4450-JN4455» — PDF в чат (МСК + номера)
  * «протокол pdf ID 42»                        — PDF сохранённого протокола
  * «тчх <номер>» / «график JN4450» / «замеры JN4450» — замеры резонатора + график ТЧХ
  * «статистика мск 456 [FL]» / «статистика JN4450-JN4460» — статистика измерений
  * «статистика тип РК450 за 2024 [F/R]» — статистика по типу резонаторов за период
  * «статистика pdf мск 456» — статистика + PDF-отчёт в чат
  * «help» / «помощь»

Возвращает {'intent': str, 'params': dict} или None.
"""
from __future__ import annotations

import datetime
import re
from typing import Optional

from spec_resolver import SPEC_CODE_RE, SPEC_MODEL_RE

_SPEC_WORD = r"(?:спецификац\w*|спек\w*|spc|spec)"
_PDF_KW_RE = re.compile(r"\b(?:pdf|пдф)\b|напечат\w*|распечат\w*|печать", re.I)

_HELP_RE = re.compile(r"^\s*(?:/start|help|помощь|команды|\?)\s*$", re.I)
# «чистый» код спецификации без граничных условий (для fullmatch-проверок)
_BARE_CODE_PAT = SPEC_CODE_RE.pattern.replace(
    r"(?<![A-Za-zА-Яа-я0-9])", "").replace(
    r"(?![A-Za-zА-Яа-я0-9])", "")
_SPEC_LIST_RE = re.compile(
    rf"(?:список|покажи|показать|какие)\s+{_SPEC_WORD}"
    rf"|{_SPEC_WORD}\w*\s+список", re.I)
_SEARCH_SPEC_RE = re.compile(
    rf"(?:список|покажи|показать|найди|поищи)\s+{_SPEC_WORD}", re.I)

_PROTOCOL_KW_RE = re.compile(r"протокол", re.I)
_TCHX_KW_RE = re.compile(r"\b(?:тчх|tchx|график\w*|замер\w*)\b", re.I)
_STAT_KW_RE = re.compile(
    r"\b(?:статистик\w*|стат|stats?|statistics)\b", re.I)
_STAT_ALL_RE = re.compile(
    r"(?<![A-Za-zА-Яа-я0-9_])(?:все(?:х|м)?(?:\s+параметр\w*)?|всё|all)(?![A-Za-zА-Яа-я0-9_])",
    re.I,
)
_STAT_COMPOUND_SPECS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"ABS\s*\(\s*Fmax\s*,\s*Fmin\s*\)|ABS_Fmax_Fmin", re.I), "ABS(Fmax, Fmin)"),
    (re.compile(r"\(\s*Rmax\s*-\s*R25\s*\)\s*/\s*R25(?:\s*\*\s*100%?)?", re.I), "(Rmax-R25)/R25*100"),
    (re.compile(r"\(\s*Rmin\s*-\s*R25\s*\)\s*/\s*R25(?:\s*\*\s*100%?)?", re.I), "(Rmin-R25)/R25*100"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:Rmax\s*[-_]\s*Rmin|RmaxRmin|RR1)(?![A-Za-z0-9_])", re.I), "Rmax-Rmin"),
    (re.compile(r"(?<![A-Za-z0-9_])Rmax\s*/\s*Rmin(?![A-Za-z0-9_])", re.I), "Rmax/Rmin"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:(?:Rc|Rb)\s*[/ _\-]?\s*Rbmax|Rc\s*[/ _\-]\s*Rb|Rb\s*[/ _\-]\s*Rc|RcRb|RbRc)(?![A-Za-z0-9_])", re.I), "Rc_Rb"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:F0\s*[-_]?\s*F[L1l])(?![A-Za-z0-9_])", re.I), "F0-FL"),
    (re.compile(r"(?<![A-Za-z0-9_])Fptp\s*[/ _]\s*2(?![A-Za-z0-9_])", re.I), "Fptp/2"),
    (re.compile(r"(?<![A-Za-z0-9_])C1\s*[-_]?\s*2C0(?![A-Za-z0-9_])", re.I), "C1-2C0"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:C0\s*[-_]\s*C1|C0C1)(?![A-Za-z0-9_])", re.I), "C0-C1"),
]
_STAT_TOKEN_MAP: list[tuple[str, str]] = [
    (r"(?:[TТ]_?max|Т_?макс|extr_?1)", "Tmax"),
    (r"(?:[TТ]_?min|Т_?мин|extr_?2)", "Tmin"),
    (r"TurnOver(?:_1)?", "TurnOver"),
    (r"Fmaxm", "Fmaxm"),
    (r"Fmax", "Fmax"),
    (r"Fmin", "Fmin"),
    (r"Rmax", "Rmax"),
    (r"Rmin", "Rmin"),
    (r"Fptp", "Fptp"),
    (r"R25", "R25"),
    (r"F25", "F25"),
    (r"DLD", "DLD"),
    (r"Fr", "Fr"),
    (r"Fs", "Fs"),
    (r"FL", "FL"),
    (r"[CС]0", "C0"),
    (r"[CС]1", "C1"),
    (r"Cq", "Cq"),
    (r"L1", "L1"),
    (r"L", "L"),
    (r"Q", "Q"),
    (r"F", "Fr"),
    (r"R", "R"),
]
_STAT_KNOWN_RE = re.compile(
    r"(?<![A-Za-zА-Яа-я0-9_])("
    + "|".join(f"(?P<p{i}>{pat})" for i, (pat, _) in enumerate(_STAT_TOKEN_MAP))
    + r"|(?P<rsp>(?:Rsp|SPFR)(?:_[A-Za-z0-9]+)?)"
    + r")(?![A-Za-zА-Яа-я0-9_])",
    re.I,
)
_STAT_FIELD_STOP = frozenset((
    "pdf", "stat", "stats", "statistics", "msk", "type", "psi", "otk",
    "psidata", "id", "no", "step", "all", "help", "list", "info",
))
_PARAM_TYPE_SKIP = frozenset((
    "r25", "f25", "c0", "c1", "l1", "f0", "rr1", "extr1", "extr2",
    "extr_1", "extr_2", "turnover1", "turnover_1", "c0c1", "c12c0",
))
_STAT_TYPE_RE = re.compile(
    r"\b(?:тип\w*|type)\s*[:№]?\s*([A-Za-zА-Яа-я][\w\-.]{1,20})", re.I)
_STAT_PERIOD_RE = re.compile(r"\bза\s+(.+)$", re.I)
_MONTH_NUM = {
    "янв": 1, "январ": 1, "фев": 2, "феврал": 2, "мар": 3, "март": 3,
    "апр": 4, "апрел": 4, "ма\u0439": 5, "мая": 5, "мае": 5, "июн": 6,
    "июл": 7, "авг": 8, "август": 8, "сен": 9, "сент": 9,
    "окт": 10, "октяб": 10, "ноя": 11, "нояб": 11, "дек": 12, "дека": 12,
}
_STAT_REL_RE = re.compile(
    r"(?:последн\w*\s*)?(\d{1,4})?\s*"
    r"(дн\w*|недел\w*|месяц\w*|год\w*|лет|квартал\w*)", re.I)
_STAT_DATE_TOK = (
    r"\d{1,2}[.\-/]\d{1,2}[.\-/]\d{2,4}"
    r"|\d{1,2}[.\-/]\d{4}"
    r"|\d{4}[.\-/]\d{1,2}(?:[.\-/]\d{1,2})?"
    r"|\d{4}\b")
_STAT_RANGE_RE = re.compile(
    rf"({_STAT_DATE_TOK})\s*(?:[-\u2013\u2014]|\.\.+|по)\s*({_STAT_DATE_TOK})", re.I)
_STAT_DATE_RE = re.compile(_STAT_DATE_TOK, re.I)
_INTERVAL_KW_RE = re.compile(r"интервал", re.I)
_PROFILE_KW_RE = re.compile(r"профил", re.I)
_MSK_RE = re.compile(r"\b(?:мск|msk)\s*[:№]?\s*([A-Za-zА-Яа-я0-9][\w\-.]*)", re.I)
_PROTOCOL_ID_RE = re.compile(
    r"(?:протокол\w*[\s№#:]*(?:id\s*)?|id\s*протокол\w*[\s№#:]*)\s*(\d{2,})", re.I)
_ANY_ID_RE = re.compile(r"\b(?:id|№|no\.?)\s*[:=#]?\s*(\d{2,})", re.I)
_BARE_DIGITS_RE = re.compile(r"^\s*(\d{2,})\s*$")
_PSI_RE = re.compile(r"\bпси\b", re.I)
_OTK_RE = re.compile(r"\bотк\b|предъяв", re.I)
_NUMBERS_KW_RE = re.compile(
    r"номер\w*\s*[:\-]?\s*([^\n.;]+)", re.I)
_NUM_TOKEN_RE = re.compile(
    r"\b([A-Za-z]{0,4}\d{3,8}(?:\s*[-–—]\s*[A-Za-z]{0,4}\d{3,8})?)\b")



def _extract_stat_fields(text: str) -> list[str]:
    """Извлечь параметры статистики из остатка строки (включая Tmax/Tmin, составные и «все»)."""
    s = SPEC_CODE_RE.sub(" ", text or "")
    s = _MSK_RE.sub(" ", s)
    s = _PROTOCOL_ID_RE.sub(" ", s)
    s = _ANY_ID_RE.sub(" ", s)
    s = _NUM_TOKEN_RE.sub(" ", s)
    s = _STAT_KW_RE.sub(" ", s)
    s = _PDF_KW_RE.sub(" ", s)
    s = re.sub(
        r"\b(?:пси|psi|отк|otk|psidata|замер\w*|таблиц\w*|по|параметр\w*|для|из|от|в|на|и|или)\b",
        " ", s, flags=re.I,
    )
    if _STAT_ALL_RE.search(s):
        return ["*"]

    found: list[tuple[int, str]] = []
    # Сначала составные выражения со знаками (-, /, скобки)
    for pat, canonical in _STAT_COMPOUND_SPECS:
        for m in pat.finditer(s):
            found.append((m.start(), canonical))
        s = pat.sub(lambda m: " " * (m.end() - m.start()), s)

    # Известные параметры (Tmax, Tmin, Fr, Fs, FL, R, C0, C1, Cq, L1, L, Q, Fmax...)
    for m in _STAT_KNOWN_RE.finditer(s):
        if m.group("rsp"):
            found.append((m.start(), m.group("rsp")))
            continue
        for i, (_, canonical) in enumerate(_STAT_TOKEN_MAP):
            if m.group(f"p{i}") is not None:
                found.append((m.start(), canonical))
                break
    s = _STAT_KNOWN_RE.sub(lambda m: " " * (m.end() - m.start()), s)

    # Прочие ASCII-идентификаторы параметров (>= 2 символов), если остались
    for m in re.finditer(r"(?<![A-Za-zА-Яа-я0-9_])([A-Za-z][A-Za-z0-9_]{1,15})(?![A-Za-zА-Яа-я0-9_])", s):
        tok = m.group(1)
        if tok.lower() in _STAT_FIELD_STOP:
            continue
        found.append((m.start(), tok))

    found.sort(key=lambda x: x[0])
    out: list[str] = []
    for _, name in found:
        if name not in out:
            out.append(name)
    return out


def parse_numbers_input(body: str) -> list[str]:
    """«JN4450-JN4455», «JN4450-455», «JN4450, JN4451» -> список номеров."""
    out: list[str] = []
    for chunk in re.split(r"[,\s;]+", (body or "").strip()):
        if not chunk:
            continue
        m = re.fullmatch(
            r"([A-Za-z]*)(\d{2,})\s*[-–—]\s*(?:\1)?(\d{2,})", chunk)
        if m:
            prefix = m.group(1).upper()
            width = len(m.group(3))
            a, b = int(m.group(2)), int(m.group(3))
            if 0 < b - a <= 20000:
                out.extend(f"{prefix}{str(i).zfill(width)}" for i in range(a, b + 1))
                continue
        if any(c.isdigit() for c in chunk) and len(chunk) >= 3:
            out.append(chunk.upper())
    return out


# МСК: «мск 26-6537» / «по мск 26-6537, 26-6597 и 26-6601» (одно или
# несколько через запятую/точку с запятой/«и»; разделители в каждом МСК свои:
# тире, точки, пробелы — вплоть до хвостовых «*» в psidata)
_MSK_LIST_SPLIT_RE = re.compile(r"\b(?:мск|msk)\b", re.I)
_MSK_TOKEN_RE = re.compile(
    r"[A-Za-zА-Яа-яЁё0-9][\w\-.]*[A-Za-zА-Яа-яЁё0-9*]|"
    r"[A-Za-zА-Яа-яЁё0-9]\*{0,4}",
    re.I,
)
_MSK_STOPWORDS = frozenset((
    "и", "по", "в", "на", "все", "всё", "с", "со", "для", "msk", "мск",
))
_MSK_KW_STOP = re.compile(r"\b(?:статистик\w*|протокол\w*|pdf|пдф|номер\w*|"
                           r"замер\w*|за|тип\w*|id)\b", re.I)


def _clean_msk_token(tok: str) -> str:
    return tok.strip(" \t.,;:()[]{}'\"№#")


def extract_msk_list(text: str) -> list[str]:
    """Список МСК из запроса: «мск 26-6537, 26-6597» -> ['26-6537', '26-6597'].

    Понимает перечисления через запятую, точку с запятой, «и», пробел.
    Перечень обрывается на служебном слове (статистика/номера/за/...) или
    известном параметре (Tmin, FL, Fr, ...); в самих МСК должна быть цифра.
    Порядок сохраняется, дубликаты убираются.
    """
    out: list[str] = []
    for m in _MSK_LIST_SPLIT_RE.finditer(text or ""):
        rest = text[m.end():]
        for chunk in re.split(r"[,;]|,?\s+и\s+|[ \t]+", rest):
            chunk = _clean_msk_token(chunk)
            if not chunk:
                continue
            if chunk.lower() in _MSK_STOPWORDS:
                continue
            if _MSK_KW_STOP.fullmatch(chunk) or _STAT_KNOWN_RE.fullmatch(chunk):
                break               # служебное слово / параметр — конец перечня
            mm = _MSK_TOKEN_RE.match(chunk)
            if not mm or not any(ch.isdigit() for ch in mm.group(0)):
                break               # не похож на МСК — конец перечня
            tok = _clean_msk_token(mm.group(0))
            if tok and tok not in out:
                out.append(tok)
    return out


def _extract_msk(text: str) -> Optional[str]:
    msks = extract_msk_list(text)
    return msks[0] if msks else None


def _extract_protocol_id(text: str) -> Optional[int]:
    m = _PROTOCOL_ID_RE.search(text) or _ANY_ID_RE.search(text)
    return int(m.group(1)) if m else None


def _extract_psi_type(low: str) -> Optional[str]:
    if _PSI_RE.search(low):
        return "ПСИ"
    if _OTK_RE.search(low):
        return "ОТК"
    return None


def _extract_numbers(text: str, protokol_id: Optional[int]) -> list[str]:
    """Номера резонаторов: после «номера …», иначе по всему тексту."""
    seg = _NUMBERS_KW_RE.search(text)
    body = seg.group(1) if seg else text
    out: list[str] = []
    for m in _NUM_TOKEN_RE.finditer(body):
        chunk = m.group(1)
        expanded = parse_numbers_input(chunk)
        out.extend(expanded or [chunk])
    # убрать совпавший с ID протокола голый номер (без буквенного префикса)
    if protokol_id is not None:
        out = [n for n in out if not (
            n.isdigit() and int(n) == protokol_id)]
    # удалить дубликаты, сохранив порядок
    seen: set[str] = set()
    uniq = []
    for n in out:
        if n not in seen:
            seen.add(n)
            uniq.append(n)
    return uniq


def _strip_msk_and_protocol(text: str) -> str:
    t = _MSK_RE.sub(" ", text)
    t = re.sub(r"протокол\w*", " ", t, flags=re.I)
    return t


def _parse_date_token(tok: str):
    """Токен даты -> (начало, конец_исключ). Грануляция: год/месяц/день."""
    tok = tok.strip().replace("-", ".").replace("/", ".")
    parts = [p for p in tok.split(".") if p]
    try:
        if len(parts) == 3:
            d = int(parts[0]); mo = int(parts[1]); y = int(parts[2])
            if y < 100:
                y += 2000
            start = datetime.date(y, mo, d)
            return start, start + datetime.timedelta(days=1)
        if len(parts) == 2:
            if len(parts[0]) == 4:                      # 2024-06
                y, mo = int(parts[0]), int(parts[1])
            else:                                       # 06.2024
                mo, y = int(parts[0]), int(parts[1])
            start = datetime.date(y, mo, 1)
            return start, _month_end(y, mo)
        if len(parts) == 1 and len(parts[0]) == 4:      # 2024
            y = int(parts[0])
            return datetime.date(y, 1, 1), datetime.date(y + 1, 1, 1)
    except ValueError:
        return None
    return None


def _month_end(y: int, mo: int):
    if mo == 12:
        return datetime.date(y + 1, 1, 1)
    return datetime.date(y, mo + 1, 1)


def _extract_period(text: str) -> tuple[Optional[dict], str]:
    """Период после «за …»: -> ({'date_from','date_to','text'}, остаток текста)."""
    m = _STAT_PERIOD_RE.search(text)
    if not m:
        return None, text
    head = text[:m.start()]
    rest = m.group(1).strip()
    low = rest.lower()

    def done(span_lo: int, span_hi: int, pdict: dict) -> tuple[dict, str]:
        return pdict, head + " " + rest[span_hi:]

    rm = _STAT_REL_RE.search(low)
    if rm and not _STAT_DATE_RE.search(low):
        n = int(rm.group(1) or 1)
        unit = rm.group(2)
        today = datetime.date.today()
        if unit.startswith("дн"):
            date_from = today - datetime.timedelta(days=n)
        elif unit.startswith("недел"):
            date_from = today - datetime.timedelta(weeks=n)
        elif unit.startswith("месяц"):
            # последние N месяцев — с 1-го числа месяца N месяцев назад
            total = today.year * 12 + (today.month - 1) - n
            y, m0 = divmod(total, 12)
            date_from = datetime.date(y, m0 + 1, 1)
        elif unit.startswith("квартал"):
            # с начала квартала, отстоящего на N-1 квартал от текущего
            q_start = (today.month - 1) // 3 * 3 + 1
            total = today.year * 12 + (q_start - 1) - 3 * (n - 1)
            y, m0 = divmod(total, 12)
            date_from = datetime.date(y, m0 + 1, 1)
        else:                                       # год / лет
            date_from = datetime.date(today.year - n, 1, 1)
        return done(rm.start(), rm.end(),
                    {"date_from": date_from.isoformat(),
                     "date_to": None, "text": rm.group(0).strip()})

    mm = re.match(r"(?:с\s+)?([а-яё]+)\s*(\d{4})?", low)
    if mm:
        for key, num in _MONTH_NUM.items():
            if mm.group(1).startswith(key):
                y = int(mm.group(2)) if mm.group(2) else datetime.date.today().year
                start = datetime.date(y, num, 1)
                return done(0, mm.end(),
                            {"date_from": start.isoformat(),
                             "date_to": _month_end(y, num).isoformat(),
                             "text": mm.group(0).strip()})

    rng = _STAT_RANGE_RE.search(rest)
    if rng:
        a = _parse_date_token(rng.group(1))
        b = _parse_date_token(rng.group(2))
        if a and b:
            return done(rng.start(), rng.end(),
                        {"date_from": a[0].isoformat(),
                         "date_to": b[1].isoformat(),
                         "text": rng.group(0).strip()})
    dm = _STAT_DATE_RE.search(rest)
    if dm:
        span = _parse_date_token(dm.group(0))
        if span:
            return done(dm.start(), dm.end(),
                        {"date_from": span[0].isoformat(),
                         "date_to": span[1].isoformat(),
                         "text": dm.group(0).strip()})
    return None, text


def _extract_stat_type(text: str) -> tuple[Optional[str], str]:
    """Тип резонаторов («тип РК450» или голый токен-модель) -> (тип, остаток)."""
    m = _STAT_TYPE_RE.search(text)
    if m:
        return m.group(1).strip(".,;:"), \
            (text[:m.start()] + " " + text[m.end():])
    t_no_msk = _MSK_RE.sub(" ", text)
    code_spans = [c.span() for c in SPEC_CODE_RE.finditer(t_no_msk)]
    for tm in re.finditer(r"[A-Za-zА-Яа-я]{1,4}\d{2,4}[A-Za-zА-Яа-я]{0,2}", t_no_msk):
        if any(a <= tm.start() and tm.end() <= b for a, b in code_spans):
            continue
        tok = tm.group(0)
        if tok.lower() in _PARAM_TYPE_SKIP:
            continue
        if sum(ch.isdigit() for ch in tok) > 3:
            continue                        # JN4450 и т.п. — номера, не тип
        return tok, (text.replace(tok, " ", 1))
    return None, text


_INTERVAL_LIST_RE = re.compile(
    r"(?:список|покажи|показать|какие)\s+.*(?:интервал|профил)"
    r"|(?:интервал|профил)\w*\s+список", re.I)
# имя профиля: слово после ключевых, без служебных («температурные», «все»)
_INTERVAL_STOPWORDS = frozenset((
    "температурный", "температурные", "температурных", "температура",
    "температуру", "интервалы", "интервал", "интервала", "интервалах",
    "профиль", "профиля", "профили", "профилей", "спецификация",
    "спецификации", "все", "всё", "list",
))


def _extract_interval_target(text: str) -> Optional[str]:
    """Имя профиля/спецификации после ключевых слов интервала/профиля."""
    cleaned = text
    for pat in (r"температурн\w*", r"(?:интервал|профил)\w*",
                r"спецификац\w*", r"покажи|показать|выведи|вывести"):
        cleaned = re.sub(pat, " ", cleaned, flags=re.I)
    for tok in re.split(r"[\s,;]+", cleaned):
        tok = tok.strip(" :№#()[]{}'\"")
        if not tok or tok.lower() in _INTERVAL_STOPWORDS:
            continue
        if tok.lower() in ("pdf", "пдф"):
            continue
        return tok
    return None


def _bare_spec_query(t: str) -> str:
    """Очистить вставленную строку списка: «• РК450-10М-145-5 — РК450» -> код."""
    s = t.strip().lstrip("•·◦-–— \t").strip()
    s = re.sub(r"\([^)]*\)\s*$", "", s).strip()
    s = re.split(r"\s+[—–]\s+", s)[0].strip()
    return s.strip(" \t:;,…")


def _strip_pdf_words(s: str) -> str:
    """Убрать ключевые слова PDF/печати из остатка запроса спецификации
    («спецификация пдф РК411» -> «РК411»); знаки в середине кода не трогаем."""
    return _PDF_KW_RE.sub(" ", s or "").strip(" \t:№#«»\"'.,;!?…")


def parse(text: str) -> Optional[dict]:
    if not text or not text.strip():
        return None
    t = text.strip()
    low = t.lower()

    # --- режим SQL-сервера (Sql-web-client): префикс «sql …» ----------------
    # Проверяется первым: команды режима имеют строгий синтаксис и не должны
    # попадать в LLM-фолбэк (безопасность: SQL не гоняем через модель).
    sqlweb = parse_sqlweb(t)
    if sqlweb is not None:
        return sqlweb

    if _HELP_RE.match(low):
        return {"intent": "help", "params": {}}

    # --- сохранённые команды пользователя (command_service) ----------------
    # «Команда <имя> [<данные>]», «Сценарий … Сохранить команду …», вход/выход,
    # «список команд [категория <кат>]» — детерминированная грамматика до
    # LLM-фолбэка (SQL-сценарии не должны попадать в модель).
    saved_cmd = parse_user_commands(t)
    if saved_cmd is not None:
        return saved_cmd

    code = SPEC_CODE_RE.search(t)
    code_val = code.group(1) if code else None

    # --- статистика измерений --------------------------------------------
    if _STAT_KW_RE.search(low):
        period, t2 = _extract_period(t)
        rtype, t2 = _extract_stat_type(t2)
        msks = extract_msk_list(t2)
        msk = msks[0] if msks else None
        pid = _extract_protocol_id(t2)
        mid = _ANY_ID_RE.search(t2)
        numbers = _extract_numbers(_strip_msk_and_protocol(t2), pid)
        if msks:
            # хвостовые МСК из перечня не должны попадать в номера резонаторов:
            # «26-6597» ловим и как «6597» (без префикса) — парсер номеров
            # откусывает цифровые группы у МСК с разделителями
            msk_cf = set()
            for m in msks:
                msk_cf.add(m.casefold())
                for part in re.split(r"[^0-9A-Za-zА-Яа-яЁё]+", m):
                    if len(part) >= 2:
                        msk_cf.add(part.casefold())
            numbers = [n for n in (numbers or []) if n.casefold() not in msk_cf]
        if not msks and rtype is None:
            # «статистика по спецификации РК507-…» — агрегат по всем МСК
            numbers = [n for n in (numbers or []) if not n.isdigit()] or None
        fields = _extract_stat_fields(t2)
        # режим объединения при нескольких МСК: «общая»/«сводная»/«одна» vs
        # «раздельно»/«отдельно»/«по каждому мск» (только для перечня МСК)
        mode = None
        if msks and len(msks) > 1:
            if re.search(r"\b(?:общая|общую|общие|сводн\w+|одна|одной|"
                         r"объедин[её]нн\w+|вместе|вс[её] вместе)\b", t2, re.I):
                mode = "combined"
            elif re.search(r"\b(?:раздельн\w+|отдельн\w+|по каждому|"
                          r"кажд\w+ мск|по очереди)\b", t2, re.I):
                mode = "split"
        return {"intent": "stat", "params": {
            "msk": msk,
            "msks": msks or None,
            "mode": mode,
            "spc": code_val if not msks and rtype is None
                   and not numbers else None,
            "numbers": numbers or None,
            "measure_id": int(mid.group(1)) if mid else None,
            "fields": fields or None,
            "field": fields[0] if len(fields) == 1 else None,
            "rtype": rtype,
            "date_from": (period or {}).get("date_from"),
            "date_to": (period or {}).get("date_to"),
            "period_text": (period or {}).get("text"),
            "pdf": bool(_PDF_KW_RE.search(low))}}

    # --- температурные интервалы / профили --------------------------------
    if _INTERVAL_KW_RE.search(low) or _PROFILE_KW_RE.search(low):
        if _INTERVAL_LIST_RE.search(t):
            m = re.search(r"(?:интервал|профил)\w*\s*[:№]?\s*(.+)", t, re.I)
            search = ""
            if m and m.group(1).strip().lower() != "список" \
                    and not SPEC_CODE_RE.search(m.group(1)):
                search = (m.group(1) or "").strip()
            return {"intent": "interval_list", "params": {"search": search}}
        if code_val:
            return {"intent": "intervals", "params": {"spc": code_val}}
        target = _extract_interval_target(t)
        if target:
            return {"intent": "intervals", "params": {"profile": target}}
        return {"intent": "interval_list", "params": {"search": ""}}

    # --- спецификации ---------------------------------------------------
    if re.search(rf"{_SPEC_WORD}", low):
        if _SEARCH_SPEC_RE.search(t) or _SPEC_LIST_RE.search(t):
            # после слова «спецификация(и)» обязателен пробел/двоеточие —
            # иначе «список спецификаций» ловил в поиск хвост слова («й»)
            m = re.search(rf"{_SPEC_WORD}\w*[\s:№]+\s*(.+)", t, re.I)
            rest = (m.group(1) or "").strip() if m else ""
            if rest and re.fullmatch(_BARE_CODE_PAT, rest, re.I):
                # «список спецификаций РК546Н-100М» — это запрос конкретной
                return {"intent": "spec_show", "params": {
                    "spc": code_val or rest, "pdf": bool(_PDF_KW_RE.search(low))}}
            search = ""
            if rest and not SPEC_CODE_RE.search(rest):
                search = rest
            if search.lower() in ("список", "pdf", "пдф"):
                search = ""
            return {"intent": "spec_list", "params": {"search": search}}
        if code_val:
            return {"intent": "spec_show", "params": {
                "spc": code_val, "pdf": bool(_PDF_KW_RE.search(low))}}
        # «спецификация РК411» / «спецификация пдф РК411» — имя или часть
        # имени без частоты (модель). После слова обязателен пробел/двоеточие,
        # чтобы «спецификация» в конце строки не давала мусорный остаток.
        # Неоднозначность разбирает сервис: при нескольких совпадениях бот
        # покажет нумерованный выбор.
        m = re.search(rf"{_SPEC_WORD}\w*[\s:№]+\s*(.+)", t, re.I)
        rest = _strip_pdf_words((m.group(1) or "") if m else "")
        if rest:
            return {"intent": "spec_show", "params": {
                "spc": rest, "pdf": bool(_PDF_KW_RE.search(low))}}
        return {"intent": "spec_list", "params": {"search": ""}}

    if code_val and re.fullmatch(_BARE_CODE_PAT, t.strip(), re.I):
        return {"intent": "spec_show", "params": {
            "spc": code_val, "pdf": bool(_PDF_KW_RE.search(low))}}
    if code_val:
        bare = _bare_spec_query(t)
        if bare != t.strip() and re.fullmatch(_BARE_CODE_PAT, bare, re.I):
            return {"intent": "spec_show", "params": {
                "spc": code_val, "pdf": bool(_PDF_KW_RE.search(low))}}

    # модель без частоты («РК450», «РК411», «РК546Н») — это часть имени
    # спецификации: одна подходящая — сразу таблица, несколько —
    # нумерованный выбор спецификации (спросит сервис спецификаций)
    if re.fullmatch(SPEC_MODEL_RE.pattern, t.strip(), re.I):
        return {"intent": "spec_show", "params": {"spc": t.strip()}}

    # --- протоколы --------------------------------------------------------
    if _PROTOCOL_KW_RE.search(low):
        pdf_want = bool(_PDF_KW_RE.search(low))
        msk = _extract_msk(t)
        pid = _extract_protocol_id(t)
        numbers = _extract_numbers(_strip_msk_and_protocol(t), pid)
        psi = _extract_psi_type(low)
        if pdf_want:
            return {"intent": "protocol_pdf", "params": {
                "msk": msk, "protokol_id": pid, "numbers": numbers or None,
                "psi_type": psi}}
        if pid and not msk and not numbers:
            return {"intent": "protocol_info", "params": {"protokol_id": pid}}
        if msk or numbers or pid:
            return {"intent": "protocol_search", "params": {
                "msk": msk, "protokol_id": pid, "numbers": numbers or None,
                "psi_type": psi}}
        return {"intent": "help", "params": {}}

    # --- ТЧХ / замеры резонатора -----------------------------------------
    if _TCHX_KW_RE.search(low):
        mid = _ANY_ID_RE.search(t)
        numbers = _extract_numbers(t, None)
        return {"intent": "tchx", "params": {
            "numbers": numbers or None,
            "measure_id": int(mid.group(1)) if mid else None}}

    # голый ID протокола («42»)
    m = _BARE_DIGITS_RE.match(t)
    if m:
        return {"intent": "protocol_info",
                "params": {"protokol_id": int(m.group(1))}}

    return None


# ==========================================================================
# Режим SQL-сервера (Sql-web-client): грамматика команд с префиксом «sql …».
# Обработчик — handlers._do_sqlweb; права — sqlweb_service (роль
# «Администратор» + пароль). Параметры интента sqlweb: {'cmd': str, ...}.
# ==========================================================================

_SQL_PREFIX_RE = re.compile(r"^(?:sql|скл)\s*$|^(?:sql|скл)\s+(.+)$", re.I | re.S)
# первый токен команды (поддержка латиницы и кириллицы)
_SQL_CMD_RE = re.compile(r"^\s*([A-Za-zА-Яа-яЁё]+)\s*(.*)$", re.S)
_SQL_NUM_RE = re.compile(r"^\s*(\d{1,3})\s+(.+)$", re.S)
# именованные сегменты в «sql строки» / «sql таблицы»
_SQL_PAGE_RE = re.compile(r"\b(?:стр|страниц\w*|page)\s+(\d{1,4})\b", re.I)
_SQL_SEARCH_RE = re.compile(r"\b(?:искать|поиск|search|содержит)\s+(.+)$",
                            re.I | re.S)
_SQL_SORT_RE = re.compile(
    r"\b(?:сорт|сортировк\w*|sort)\s+([^\s:]+)(?::\s*(asc|desc|возр\w*|убыв\w*))?",
    re.I)
_SQL_DB_RE = re.compile(r"\b(?:база|баз[аыу]|бд|database|db)\s+(\S+)", re.I)

_SQLWEB_DIRECTION = {"desc": "desc", "убыв": "desc", "asc": "asc", "возр": "asc"}

# слово команды -> каноническое имя cmd
_SQLWEB_CMDS = {
    "help": "help", "справка": "help", "?": "help",
    "команды": "cmd_list", "command": "cmd_list", "commands": "cmd_list",
    "категории": "cmd_categories", "категорий": "cmd_categories",
    "categories": "cmd_categories",
    "команда": "command",
    "вход": "login", "войти": "login", "login": "login", "log": "login",
    "выход": "logout", "выйти": "logout", "logout": "logout", "exit": "logout",
    "кто": "who", "who": "who", "whoami": "who",
    "сервер": "server", "статус": "server", "server": "server",
    "health": "server", "healthcheck": "server",
    "подключения": "connections", "подключение": "connections",
    "connections": "connections", "коннекты": "connections",
    "базы": "databases", "бд": "databases", "databases": "databases",
    "таблицы": "tables", "таблиц": "tables", "tables": "tables",
    "структура": "structure", "столбцы": "structure", "колонки": "structure",
    "structure": "structure", "ddl": "structure",
    "строки": "rows", "данные": "rows", "rows": "rows", "data": "rows",
    "далее": "next", "вперёд": "next", "вперед": "next", "next": "next",
    "назад": "prev", "back": "prev", "prev": "prev",
    "найти": "search", "find": "search", "search": "search",
    "запрос": "query", "query": "query", "select": "query",
    "скрипт": "script", "script": "script",
    "добавить": "insert", "вставить": "insert", "insert": "insert",
    "add": "insert",
    "изменить": "update", "обновить": "update", "update": "update",
    "edit": "update",
    "удалить": "delete", "delete": "delete", "del": "delete",
    "опустошить": "truncate", "очистить": "truncate", "truncate": "truncate",
    "экспорт": "export", "выгрузить": "export", "export": "export",
    "ai": "nl_sql", "ии": "nl_sql", "llm": "nl_sql", "нл": "nl_sql",
    "напиши": "nl_sql",
    "показать": "nl_sql_show", "покажи": "nl_sql_show",
    "показ": "nl_sql_show", "show": "nl_sql_show",
}


def mask_password(text: str) -> str:
    """Спрятать пароль из «sql вход …» и «вход …» (логи, телеметрия).

    Пароль — весь остаток строки (может содержать пробелы). Команды без
    пароля и любой другой текст возвращаются без изменений.
    """
    if not text:
        return text
    m = re.search(
        r"""(?i)\b(?:(?:sql|скл)\s+)?(?:вход|войти|login|log)\s+"""
        r"""("(?:[^"]*)"|'(?:[^']*)'|\S+)\s+(.+)$""",
        text)
    if not m:
        return text
    return text[:m.start(2)] + "***"


def _sqlweb_table_token(rest: str) -> tuple[str, str]:
    """Первый токен-имя таблицы: («имя», остаток) или ("", rest)."""
    m = re.match(r"^\s*([^\s;,]+)\s*(.*)$", rest, re.S)
    if not m:
        return "", rest
    return m.group(1), m.group(2)


def _sqlweb_sort(rest: str) -> tuple[Optional[list[dict]], str]:
    """`сорт колонка:desc` -> ([{'column': …, 'direction': …}], остаток)."""
    m = _SQL_SORT_RE.search(rest)
    if not m:
        return None, rest
    direction = _SQLWEB_DIRECTION.get(
        (m.group(2) or "asc").lower()[:4], "asc")
    spec = [{"column": m.group(1).strip("`\"'"),
             "direction": direction}]
    cleaned = rest[:m.start()] + " " + rest[m.end():]
    return spec, cleaned.strip()


def parse_sqlweb(text: str) -> Optional[dict]:
    """Команды режима SQL-сервера (префикс «sql …») -> intent 'sqlweb'.

    Возвращает None, если сообщение не начинается с «sql»/«скл» — тогда
    parse() разбирает его как обычную команду бота.
    """
    if not text:
        return None
    m = _SQL_PREFIX_RE.match(text.strip())
    if not m:
        return None
    rest = (m.group(1) or "").strip()
    if not rest:
        return {"intent": "sqlweb", "params": {"cmd": "help"}}

    cm = _SQL_CMD_RE.match(rest)
    if not cm:
        return {"intent": "sqlweb", "params": {"cmd": "help"}}
    word = cm.group(1).lower()
    body = (cm.group(2) or "").strip()

    # неопознанное слово — справка (LLM-фолбэк для SQL-режима не применяется)
    cmd = _SQLWEB_CMDS.get(word)
    if cmd is None:
        return {"intent": "sqlweb", "params": {"cmd": "help"}}

    p: dict = {"cmd": cmd}

    # --- сохранённые команды: списки/категории/выполнение -------------------
    # Доступны и без сессии SQL-режима (права проверяет command_service):
    # `sql команды [категория <кат>]`, `sql категории`, `sql команда <имя> …`
    if cmd == "cmd_list":
        category = ""
        cm = _CMD_CATEGORY_RE.search(body)
        if cm:
            category = cm.group(1).strip()
        elif body.strip():
            category = body.strip()
        p["category"] = category
        return {"intent": "sqlweb", "params": p}

    if cmd == "cmd_categories":
        return {"intent": "sqlweb", "params": p}

    if cmd == "command":
        sub_cmd, sub_params = _parse_command_rest(body)
        p["cmd"] = sub_cmd
        p.update(sub_params)
        return {"intent": "sqlweb", "params": p}

    if cmd in ("help", "logout", "who", "server", "connections"):
        return {"intent": "sqlweb", "params": p}

    if cmd == "nl_sql":
        # `sql ai команда <имя> [категория <кат>] [доступ <уровень>] <описание>`
        # — LLM пишет сценарий и сохраняет его как команду после
        # подтверждения (sqlweb_service.op_ai_command_create).
        cm = re.match(r"^команда\s*<([^<>]+)>\s*(.*)$", body, re.I | re.S)
        if cm:
            category, access_spec, phrase = _extract_cmd_options(cm.group(2))
            p.update({"cmd": "nl_cmd_create", "name": cm.group(1).strip(),
                      "category": category, "access_spec": access_spec,
                      "phrase": phrase})
            return {"intent": "sqlweb", "params": p}
        # обычный `sql ai <фраза>` — LLM пишет SQL и выполняет его
        p["phrase"] = body
        return {"intent": "sqlweb", "params": p}

    if cmd == "nl_sql_show":
        # `sql показать <фраза>` — LLM пишет SQL и только выводит его в чат
        # (без выполнения); разбирается до номера подключения, как nl_sql.
        p["phrase"] = body
        return {"intent": "sqlweb", "params": p}

    if cmd == "login":
        # Логин в кавычках может содержать пробелы; пароль — остаток строки
        # и тоже может содержать пробелы.
        quoted = re.match(r"""^(['"])(.+?)\1(?:\s+(.+))?$""", body, re.S)
        if quoted:
            p["login"] = quoted.group(2).strip()
            p["password"] = (quoted.group(3) or "").strip()
        else:
            mm = re.match(r"^(\S+)(?:\s+(.+))?$", body, re.S)
            p["login"] = mm.group(1) if mm else ""
            p["password"] = (mm.group(2) or "").strip() if mm else ""
        return {"intent": "sqlweb", "params": p}

    # --- команды с опциональным номером подключения ------------------------
    num: Optional[int] = None
    if cmd not in ("next", "prev"):
        nm = _SQL_NUM_RE.match(body)
        if nm:
            num = int(nm.group(1))
            body = nm.group(2)
        elif re.fullmatch(r"\d{1,3}", body.strip()):
            # номер без остального текста: «sql таблицы 1» / «sql базы 2»
            num = int(body.strip())
            body = ""
    if num is not None:
        p["num"] = num

    if cmd == "databases":
        return {"intent": "sqlweb", "params": p}

    if cmd == "tables":
        dm = _SQL_DB_RE.search(body)
        database = ""
        if dm:
            database = dm.group(1).strip("`\"'")
            body = (body[:dm.start()] + " " + body[dm.end():]).strip()
        sm = _SQL_SEARCH_RE.search(body)
        search = ""
        if sm:
            search = sm.group(1).strip()
            body = body[:sm.start()]
        p["database"] = database
        p["search"] = search
        # остаётся голый текст без ключевых слов? — это тоже поиск по имени
        if not search and body and not _SQL_DB_RE.search(body):
            p["search"] = body.strip()
        return {"intent": "sqlweb", "params": p}

    if cmd == "structure":
        # `sql структура [N] <таблица> [база <имя>]`
        dm = _SQL_DB_RE.search(body)
        database = ""
        if dm:
            database = dm.group(1).strip("`\"'")
            body = (body[:dm.start()] + " " + body[dm.end():]).strip()
        table, _ = _sqlweb_table_token(body)
        p["table"] = table
        p["database"] = database
        return {"intent": "sqlweb", "params": p}

    if cmd in ("rows",):
        sort, body = _sqlweb_sort(body)
        dm = _SQL_DB_RE.search(body)
        database = ""
        if dm:
            database = dm.group(1).strip("`\"'")
            body = (body[:dm.start()] + " " + body[dm.end():]).strip()
        sm = _SQL_SEARCH_RE.search(body)
        search = ""
        if sm:
            search = sm.group(1).strip()
            body = body[:sm.start()]
        pm = _SQL_PAGE_RE.search(body)
        page = 1
        if pm:
            page = int(pm.group(1))
            body = body[:pm.start()] + " " + body[pm.end():]
        table, rest_tok = _sqlweb_table_token(body.strip())
        p.update({"table": table, "page": page, "search": search,
                  "sort": sort, "database": database})
        if not table and rest_tok:
            p["table"] = rest_tok.strip()
        return {"intent": "sqlweb", "params": p}

    if cmd in ("next", "prev"):
        return {"intent": "sqlweb", "params": p}

    if cmd == "search":
        table, tail = _sqlweb_table_token(body)
        p.update({"table": table, "search": tail.strip()})
        return {"intent": "sqlweb", "params": p}

    if cmd in ("query", "script"):
        p["sql"] = body.strip()
        return {"intent": "sqlweb", "params": p}

    if cmd == "insert":
        table, pairs = _sqlweb_table_token(body)
        p.update({"table": table, "pairs": pairs.strip()})
        return {"intent": "sqlweb", "params": p}

    if cmd == "update":
        table, tail = _sqlweb_table_token(body)
        key, pairs = _sqlweb_table_token(tail)
        p.update({"table": table, "key": key, "pairs": pairs.strip()})
        return {"intent": "sqlweb", "params": p}

    if cmd == "delete":
        # `sql удалить таблицу <имя>` — удаление ТАБЛИЦЫ (drop), иначе строки
        first = body.split(None, 1)
        if first and first[0].lower() in ("таблицу", "таблица", "table"):
            tail = first[1] if len(first) > 1 else ""
            nm = _SQL_NUM_RE.match(tail)
            if nm:
                p["num"] = int(nm.group(1))
                tail = nm.group(2)
            table, _ = _sqlweb_table_token(tail)
            p["cmd"] = "drop"
            p["table"] = table
            return {"intent": "sqlweb", "params": p}
        table, tail = _sqlweb_table_token(body)
        key, _ = _sqlweb_table_token(tail)
        p.update({"table": table, "key": key})
        return {"intent": "sqlweb", "params": p}

    if cmd == "truncate":
        table, _ = _sqlweb_table_token(body)
        p["table"] = table
        return {"intent": "sqlweb", "params": p}

    if cmd == "export":
        # `sql экспорт xlsx|csv [N] <таблица> [искать <текст>]`
        mm = re.match(r"^(xlsx|csv|excel|xls)\s+(.*)$", body, re.I | re.S)
        fmt = "xlsx"
        if mm:
            fmt = "csv" if mm.group(1).lower() == "csv" else "xlsx"
            body = mm.group(2)
            # номер подключения может идти после формата: «sql экспорт csv 1 …»
            nm = _SQL_NUM_RE.match(body)
            if nm and "num" not in p:
                p["num"] = int(nm.group(1))
                body = nm.group(2)
            elif re.fullmatch(r"\d{1,3}", body.strip()) and "num" not in p:
                p["num"] = int(body.strip())
                body = ""
        sm = _SQL_SEARCH_RE.search(body)
        search = ""
        if sm:
            search = sm.group(1).strip()
            body = body[:sm.start()]
        table, _ = _sqlweb_table_token(body.strip())
        p.update({"fmt": fmt, "table": table, "search": search})
        return {"intent": "sqlweb", "params": p}

    return {"intent": "sqlweb", "params": {"cmd": "help"}}


# ==========================================================================
# Сохранённые команды (command_service): SQL-сценарии с короткими именами.
# Грамматика обычного режима (без префикса «sql») и общие помощники для
# SQL-режима (`sql команда …`). Обработчик — handlers._do_user_command;
# права — command_service (уровни SQL / Общая / Скрытая / Доступ).
# ==========================================================================

# «Команда <имя> [<данные> …]» — имя и данные в угловых скобках
_CMD_WORD_RE = re.compile(r"^\s*команда\b[ \t]*(.*)$", re.I | re.S)
# подкоманды: «Команда Изменить|Удалить|Показать <имя> …»
_CMD_SUB_RE = re.compile(
    r"^\s*(изменить|обновить|удалить|показать|покажи)\b[ \t]*(.*)$", re.I | re.S)
# «Сценарий <SQL> Сохранить команду <имя> …»
_SCENARIO_RE = re.compile(r"^\s*сценарий\b[ \t]*(.*)$", re.I | re.S)
_SAVE_CMD_RE = re.compile(r"\bсохранить\s+команду\s*<([^<>]+)>", re.I)
# опции: «категория <имя>» и «доступ <уровень[:роли]>»
_CMD_CATEGORY_RE = re.compile(r"\bкатегория\s*<([^<>]+)>", re.I)
_CMD_ACCESS_RE = re.compile(r"\bдоступ\s*<([^<>]*)>", re.I)
# вход/выход для команд уровня «Доступ» (логин/пароль как у sql вход)
_USER_LOGIN_RE = re.compile(r"^\s*(?:вход|войти)\s+(.+)$", re.I | re.S)
_USER_LOGOUT_RE = re.compile(r"^\s*(?:выход|выйти|logout|exit)\s*$", re.I)
# списки
_CMD_LIST_RE = re.compile(r"^\s*список\s+команд\b[ \t]*(.*)$", re.I | re.S)
_CATEGORIES_LIST_RE = re.compile(
    r"^\s*(?:список\s+)?категор(?:ии|ий)\b[ \t]*$", re.I)
# первый токен в угловых скобках: «<имя>» -> (имя, остаток)
_ANGLE_TOKEN_RE = re.compile(r"^\s*<([^<>]+)>\s*(.*)$", re.S)


def _cmd_name_token(text: str, strict: bool = False) -> tuple[str, str]:
    """Имя команды из начала текста: «<имя>» -> («имя», остаток).

    strict=False (подкоманды Изменить/Удалить/Показать и LLM-разбор):
    если угловых скобок нет, имя — первое слово. strict=True (выполнение
    «Команда <имя> …»): без скобок имя пустое — сервис ответит подсказкой.
    """
    text = (text or "").strip()
    m = _ANGLE_TOKEN_RE.match(text)
    if m:
        return m.group(1).strip(), m.group(2)
    if strict or not text:
        return "", text
    parts = text.split(None, 1)
    return parts[0], (parts[1] if len(parts) > 1 else "")


def _cmd_data_tokens(text: str) -> tuple[list, Optional[str]]:
    """Данные выполнения «… <данные1> <данные2>» -> ([данные], мусор|None).

    Каждое данное — в своих угловых скобках (см. задание). Если между
    скобками есть посторонний текст, он возвращается вторым элементом —
    сервис покажет ошибку формата.
    """
    data: list = []
    bad: Optional[str] = None
    pos = 0
    for m in re.finditer(r"<([^<>]*)>", text or ""):
        before = text[pos:m.start()]
        if before.strip():
            bad = bad or before.strip()
            break
        data.append(m.group(1).strip())
        pos = m.end()
    if bad is None:
        rest = (text or "")[pos:].strip()
        if rest:
            bad = rest
    return data, bad


def _extract_cmd_options(text: str) -> tuple[str, str, str]:
    """Выкусить «категория <…>» и «доступ <…>» из остатка команды.

    Возвращает (категория, спецификация доступа, остаток без опций).
    """
    category = ""
    access_spec = ""
    rest = text or ""
    cm = _CMD_CATEGORY_RE.search(rest)
    if cm:
        category = cm.group(1).strip()
        rest = rest[:cm.start()] + " " + rest[cm.end():]
    am = _CMD_ACCESS_RE.search(rest)
    if am:
        access_spec = am.group(1).strip()
        rest = rest[:am.start()] + " " + rest[am.end():]
    return category, access_spec, rest.strip()


def _parse_command_rest(rest: str) -> tuple[str, dict]:
    """Разбор тела после «Команда»/«sql команда».

    Возвращает (intent, params) для cmd_run / cmd_modify / cmd_delete /
    cmd_show. Подкоманды меняют категорию/доступ команды (SQL-режим).
    """
    rest = (rest or "").strip()
    sm = _CMD_SUB_RE.match(rest)
    if sm:
        sub = sm.group(1).lower()
        tail = sm.group(2).strip()
        name, tail = _cmd_name_token(tail)
        if sub in ("изменить", "обновить"):
            category, access_spec, _ = _extract_cmd_options(tail)
            return "cmd_modify", {"name": name, "category": category,
                                  "access_spec": access_spec}
        if sub == "удалить":
            return "cmd_delete", {"name": name}
        return "cmd_show", {"name": name}
    # выполнение: «Команда <имя> [<данные> …]» — имя строго в <>
    name, tail = _cmd_name_token(rest, strict=True)
    data, bad = _cmd_data_tokens(tail)
    return "cmd_run", {"name": name, "data": data, "bad": bad}


def parse_user_commands(text: str) -> Optional[dict]:
    """Интенты сохранённых команд (command_service) или None.

    Грамматика (доступна и без входа; права проверяет сервис):
      * `Команда <имя> [<данные> …]` — выполнить команду;
      * `Команда Изменить <имя> [категория <кат>] [доступ <уровень>]`;
      * `Команда Удалить <имя>` / `Команда Показать <имя>`;
      * `Сценарий <SQL> Сохранить команду <имя> [категория <кат>]
         [доступ <уровень>]` — сохранить новую команду (SQL-режим);
      * `вход <логин> <пароль>` / `выход` — сессия для команд «Доступ»;
      * `список команд [категория <кат>]` / `категории` — списки.
    """
    if not text or not text.strip():
        return None
    t = text.strip()

    # --- Сценарий <SQL> Сохранить команду <имя> [опции] --------------------
    m = _SCENARIO_RE.match(t)
    if m:
        rest = m.group(1)
        sm = _SAVE_CMD_RE.search(rest)
        if sm:
            body = rest[:sm.start()].strip()
            # сценарий — в угловых скобках (внутри могут быть < > сравнения,
            # поэтому скобки срезаем только по краям)
            if body.startswith("<") and body.endswith(">"):
                body = body[1:-1].strip()
            category, access_spec, _ = _extract_cmd_options(rest[sm.end():])
            return {"intent": "cmd_save", "params": {
                "body": body, "name": sm.group(1).strip(),
                "category": category, "access_spec": access_spec}}
        # «Сценарий …» без «Сохранить команду» — не наша команда (ниже
        # текст разберётся остальной грамматикой бота)

    # --- Команда … ----------------------------------------------------------
    m = _CMD_WORD_RE.match(t)
    if m:
        sub_cmd, sub_params = _parse_command_rest(m.group(1))
        if (sub_cmd == "cmd_run" and not sub_params["name"]):
            # «Команда …» без <имени> в скобках — скорее всего обычная
            # фраза, а не вызов: отдаём текст дальнейшей грамматике / LLM
            return None
        return {"intent": sub_cmd, "params": sub_params}

    # --- вход / выход (для команд уровня «Доступ») --------------------------
    m = _USER_LOGIN_RE.match(t)
    if m:
        body = m.group(1).strip()
        quoted = re.match(r"""^(['"])(.+?)\1(?:\s+(.+))?$""", body, re.S)
        if quoted:
            login = quoted.group(2).strip()
            password = (quoted.group(3) or "").strip()
        else:
            mm = re.match(r"^(\S+)(?:\s+(.+))?$", body, re.S)
            login = mm.group(1) if mm else ""
            password = (mm.group(2) or "").strip() if mm else ""
        return {"intent": "user_login",
                "params": {"login": login, "password": password}}
    if _USER_LOGOUT_RE.match(t):
        return {"intent": "user_logout", "params": {}}

    # --- списки команд и категорий ------------------------------------------
    m = _CMD_LIST_RE.match(t)
    if m:
        rest = m.group(1).strip()
        category = ""
        cm = _CMD_CATEGORY_RE.search(rest)
        if cm:
            category = cm.group(1).strip()
        elif rest:
            category = rest
        return {"intent": "cmd_list", "params": {"category": category}}
    if _CATEGORIES_LIST_RE.match(t):
        return {"intent": "cmd_categories", "params": {}}

    return None
