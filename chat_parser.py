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
  * «w2200» / «состояние установок» — таблица состояния установок ПСИ
    (w2200_status); «w2200 76648» — состояние одной установки
  * «скрин 76648» / «w2200 скрин 76648» — ПОСЛЕДНИЙ скриншот экрана
    установки (картинка в чат, без пароля); «скрины» / «w2200 скрины» —
    последние скриншоты всех установок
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
# --- состояние установок W2200 (таблицы w2200_status/w2200_last_screen) ------
_W2200_KW_RE = re.compile(r"\bw2200\b", re.I)
_SCREEN_KW_RE = re.compile(
    r"\b(?:скрин\w*|снимок\w*|screens?|shots?)\b", re.I)
_INSTALL_KW_RE = re.compile(r"\b(?:установ\w*|камер\w*)\b", re.I)
_STATUS_KW_RE = re.compile(r"\b(?:состояни\w*|статус)\b", re.I)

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


# ------------------------------------------------------------- W2200 / скрины
def _w2200_extract_inst(t: str) -> Optional[str]:
    """Номер установки из текста команды (IP или серийный/Program_ID).

    Токен w2200 вырезается заранее (иначе его «2200» станет номером).
    """
    s = _W2200_KW_RE.sub(" ", t)
    m = re.search(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", s)          # IP
    if m:
        return m.group(1)
    m = re.search(r"(?:\bid\b|№|#)\s*[:№]?\s*(\d{1,10})", s, re.I)
    if m:
        return m.group(1)
    m = re.search(r"(?<![A-Za-zА-Яа-я0-9])(\d{1,10})(?![A-Za-zА-Яа-я0-9])", s)
    if m:
        return m.group(1)
    return None


def parse_w2200(text: str) -> Optional[dict]:
    """Разбор команд состояния установок W2200 и их скриншотов.

    Триггеры — «w2200», «скрин/скриншот/снимок» или «состояние/статус
    установок/камер»:
      «w2200» / «состояние установок»      — все установки (w2200_status);
      «w2200 76648» / «состояние установки 76648» — одна установка;
      «скрин 76648» / «w2200 скрин 76648» — ПОСЛЕДНИЙ скриншот установки;
      «скрины» / «w2200 скрины» — последние скриншоты всех установок.
    """
    t = (text or "").strip()
    if not t:
        return None
    low = t.lower()
    has_screen = bool(_SCREEN_KW_RE.search(low))
    if not has_screen and not _W2200_KW_RE.search(low):
        # «состояние установок ПСИ» / «статус камер» — тоже команда состояния
        if not (_STATUS_KW_RE.search(low) and _INSTALL_KW_RE.search(low)):
            return None
    inst = _w2200_extract_inst(t)
    if has_screen:
        if inst:
            return {"intent": "w2200", "params": {"cmd": "screen", "inst": inst}}
        return {"intent": "w2200", "params": {"cmd": "screens"}}
    return {"intent": "w2200", "params": {"cmd": "status", "inst": inst}}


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

    # --- режим документации (Documentation_Editor): префикс «док …» --------
    # Сразу после SQL-режима: тот же принцип — строгий синтаксис, не гоняем
    # через LLM-фолбэк.
    docsweb = parse_docsweb(t)
    if docsweb is not None:
        return docsweb

    # --- состояние установок W2200 / скриншоты (без пароля) -----------------
    # До остальных команд: «w2200», «скрин …», «состояние установок» —
    # узкие ключевые слова, с остальными интентами не пересекаются.
    w2200 = parse_w2200(t)
    if w2200 is not None:
        return w2200

    if _HELP_RE.match(low):
        return {"intent": "help", "params": {}}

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
    "help": "help", "справка": "help", "команды": "help", "?": "help",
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
    # сценарии: именованные SQL-шаблоны с параметрами
    "сценарий": "scenario", "сценарии": "scenario", "сцен": "scenario",
    "scenario": "scenario", "запросы": "scenario",
    # графики по данным SELECT
    "график": "chart", "построй": "chart", "chart": "chart",
    "plot": "chart",
    "гистограмма": "chart_hist", "гистаграмма": "chart_hist",
    "hist": "chart_hist", "histogram": "chart_hist",
    "плотность": "chart_density", "kde": "chart_density",
    "density": "chart_density", "распределение": "chart_density",
    # статистика по данным SELECT
    "статистика": "chart_stats", "stats": "chart_stats",
}


def mask_password(text: str) -> str:
    """Спрятать пароль из «sql вход <логин> <пароль>» (логи, телеметрия).

    Пароль — весь остаток строки (может содержать пробелы). Команды без
    пароля и любой другой текст возвращаются без изменений.
    """
    if not text:
        return text
    m = re.search(
        r"""(?i)\b(?:sql|скл)\s+(?:вход|войти|login|log)\s+"""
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


# --- сценарии: грамматика ---------------------------------------------
# `sql сценарий создать <имя> <SQL>` / `sql сценарий удалить <имя>` /
# `sql сценарий показать <имя>` / `sql сценарии` / `sql сценарий <имя> [значения]`
_SCENARIO_CREATE_RE = re.compile(
    r"^(?:создать|сохранить|create|new|add|обновить|update)\s+(.+)$",
    re.I | re.S)
_SCENARIO_DEL_RE = re.compile(
    r"^(?:удалить|delete|del|rm)\s+(.+)$", re.I | re.S)
_SCENARIO_SHOW_RE = re.compile(
    r"^(?:показать|покажи|смотреть|show|info)\s+(.+)$", re.I | re.S)
_SCENARIO_RUN_RE = re.compile(
    r"^(?:запустить|запуск|выполнить|run|exec)\s+(.+)$", re.I | re.S)


def _parse_sqlweb_scenario(body: str) -> dict:
    """Разбор `sql сценарий …` (cmd=scenario).

    Подкоманды: создать/удалить/показать/запустить; пустое тело или
    «список» — список сценариев; иначе первый токен — имя сценария,
    остаток — значения его параметров.
    """
    body = (body or "").strip()
    if not body or body.lower() in ("список", "list"):
        return {"intent": "sqlweb", "params": {"cmd": "scenario_list"}}

    m = _SCENARIO_CREATE_RE.match(body)
    if m:
        name, sql = _sqlweb_table_token(m.group(1))
        return {"intent": "sqlweb", "params": {
            "cmd": "scenario_create", "name": name,
            "sql": (sql or "").strip()}}

    m = _SCENARIO_DEL_RE.match(body)
    if m:
        return {"intent": "sqlweb", "params": {
            "cmd": "scenario_delete", "name": m.group(1).strip()}}

    m = _SCENARIO_SHOW_RE.match(body)
    if m:
        return {"intent": "sqlweb", "params": {
            "cmd": "scenario_show", "name": m.group(1).strip()}}

    m = _SCENARIO_RUN_RE.match(body)
    if m:
        name, args = _sqlweb_table_token(m.group(1))
        return {"intent": "sqlweb", "params": {
            "cmd": "scenario_run", "name": name, "args": args.strip()}}

    # `sql сценарий <имя> [значения…]` — запуск сохранённого сценария
    name, args = _sqlweb_table_token(body)
    return {"intent": "sqlweb", "params": {
        "cmd": "scenario_run", "name": name, "args": args.strip()}}


# --- графики/статистика: грамматика ------------------------------------
# Общий вид:
#   sql график [N] [сценарий <имя> [значения…] | <SQL>] [x <колонка>] [y <колонка>] [база <имя>]
#   sql гистограмма … [корзин <n>]
#   sql плотность …
#   sql статистика … [по <колонке>]
_CHART_SCEN_RE = re.compile(
    r"\b(?:сценарий|сценария|сценарием|scenario)\s+([^\s;,]+)", re.I)
_CHART_X_RE = re.compile(
    r"(?:^|\s)(?:x|х|по\s+оси\s+x)\s*[=:]\s*(\S+)", re.I)
_CHART_Y_RE = re.compile(
    r"(?:^|\s)(?:y|у|по\s+оси\s+y)\s*[=:]\s*(\S+)", re.I)
_CHART_COL_RE = re.compile(r"\b(?:по|колонк\w*|column|col)\s+([^\s;,]+)",
                           re.I)
_CHART_BINS_RE = re.compile(
    r"\b(?:корзин|бинов|bins|bin)\s*[=: ]\s*(\d{1,3})", re.I)
_CHART_DB_RE = re.compile(r"\b(?:база|бд|database|db)\s+(\S+)", re.I)


def _parse_sqlweb_chart(cmd: str, body: str) -> dict:
    """Разбор `sql график|гистограмма|плотность|статистика …`."""
    p: dict = {"cmd": cmd}
    body = (body or "").strip()

    # номер подключения в начале: «sql график 1 SELECT …» / «… 1 сценарий x»
    nm = _SQL_NUM_RE.match(body)
    if nm:
        p["num"] = int(nm.group(1))
        body = nm.group(2)

    # база данных
    dm = _CHART_DB_RE.search(body)
    if dm:
        p["database"] = dm.group(1).strip("`\"'")
        body = (body[:dm.start()] + " " + body[dm.end():]).strip()

    # параметры-колонки
    if cmd == "chart":
        xm = _CHART_X_RE.search(body)
        if xm:
            p["x"] = xm.group(1).strip("`\"'")
            body = (body[:xm.start()] + " " + body[xm.end():]).strip()
        ym = _CHART_Y_RE.search(body)
        if ym:
            p["y"] = ym.group(1).strip("`\"'")
            body = (body[:ym.start()] + " " + body[ym.end():]).strip()
    if cmd in ("chart_hist", "chart_density"):
        # «по <колонка>» = выбор колонки для гистограммы/плотности
        ym = _CHART_Y_RE.search(body)
        if ym:
            p["y"] = ym.group(1).strip("`\"'")
            body = (body[:ym.start()] + " " + body[ym.end():]).strip()
        cm = _CHART_COL_RE.search(body)
        if cm:
            p.setdefault("y", cm.group(1).strip("`\"'"))
            body = (body[:cm.start()] + " " + body[cm.end():]).strip()
    if cmd == "chart_stats":
        cm = _CHART_COL_RE.search(body)
        if cm:
            p["column"] = cm.group(1).strip("`\"'")
            body = (body[:cm.start()] + " " + body[cm.end():]).strip()
    if cmd == "chart_hist":
        bm = _CHART_BINS_RE.search(body)
        if bm:
            p["bins"] = int(bm.group(1))
            body = (body[:bm.start()] + " " + body[bm.end():]).strip()

    # сценарий-источник данных
    sm = _CHART_SCEN_RE.search(body)
    if sm:
        p["scenario"] = sm.group(1).strip("`\"'")
        after = body[sm.end():].strip()
        if after:
            p["args"] = after
        body = (body[:sm.start()]).strip()

    body = body.strip()
    if not p.get("scenario"):
        # остальное — SQL (SELECT) или пусто (подсказка)
        p["sql"] = body
    elif body:
        # текст между командой и «сценарий» — мусор; SQL со сценарием
        # одновременно не задаём
        p.pop("sql", None)
    return {"intent": "sqlweb", "params": p}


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

    if cmd in ("help", "logout", "who", "server", "connections"):
        return {"intent": "sqlweb", "params": p}

    if cmd == "nl_sql":
        # `sql ai <фраза>` — LLM сама пишет SQL по описанию (см.
        # sqlweb_service.op_ai_sql). Разбирается ДО номера подключения:
        # фраза может начинаться с числа («10 последних строк …»).
        p["phrase"] = body.strip()
        return {"intent": "sqlweb", "params": p}

    # --- сценарии: `sql сценарий создать|удалить|показать|<имя> [параметры]`
    if cmd == "scenario":
        return _parse_sqlweb_scenario(body)

    # --- графики/гистограммы/плотность/статистика: разбор ДО номера,
    # потому что SQL или имя сценария может начинаться с цифры
    if cmd in ("chart", "chart_hist", "chart_density", "chart_stats"):
        return _parse_sqlweb_chart(cmd, body)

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
# Режим документации (Documentation_Editor): грамматика команд с префиксом
# «док …». Обработчик — handlers._do_docsweb; права — docsweb_service (роль
# «Администратор» + пароль). Параметры интента docsweb: {'cmd': str, ...}.
# ==========================================================================

# префикс «док» / «docs» / «документация» (в других командах бота слово
# «док» не встречается, конфликтов нет)
_DOCS_PREFIX_RE = re.compile(
    r"^(?:док|docs?|документация)\s*$|^(?:док|docs?|документация)\s+(.+)$",
    re.I | re.S)
# первый токен команды
_DOCS_CMD_RE = re.compile(r"^\s*([A-Za-zА-Яа-яЁё]+)\s*(.*)$", re.S)
# вид документации: техническая/пользовательская/tech/user
_DOCS_KIND_TECH_RE = re.compile(r"\b(?:техническ\w*|tech)\b", re.I)
_DOCS_KIND_USER_RE = re.compile(r"\b(?:пользовательск\w*|user)\b", re.I)

# слово команды -> каноническое имя cmd
_DOCSWEB_CMDS = {
    "help": "help", "справка": "help", "?": "help",
    "вход": "login", "войти": "login", "login": "login",
    "выход": "logout", "выйти": "logout", "logout": "logout",
    "exit": "logout",
    "кто": "who", "who": "who", "whoami": "who",
    "сервер": "server", "статус": "server", "server": "server",
    "health": "server", "healthcheck": "server",
    "программы": "programs", "программ": "programs",
    "программа": "programs", "programs": "programs",
    "статьи": "docs", "статей": "docs", "docs": "docs",
    "статья": "doc", "статью": "doc", "doc": "doc",
    "поиск": "search", "найти": "search", "search": "search",
    "ревизии": "revisions", "ревизия": "revision",
    "revisions": "revisions",
    "история": "history",
    "экспорт": "export", "выгрузить": "export", "export": "export",
    "создать": "create", "новая": "create", "create": "create",
    "изменить": "update", "обновить": "update", "update": "update",
    "edit": "update",
    "удалить": "delete", "delete": "delete", "del": "delete",
    "вернуть": "restore", "восстановить": "restore", "restore": "restore",
    # сохранённые команды: `док команда…` / список `док команды`
    "команда": "command", "command": "command",
    "команды": "command_list",
}


def _docsweb_norm_kind(text: str) -> Optional[str]:
    """«техническая»/«пользовательская» -> 'tech'/'user' (или None)."""
    if _DOCS_KIND_TECH_RE.search(text or ""):
        return "tech"
    if _DOCS_KIND_USER_RE.search(text or ""):
        return "user"
    return None


def mask_docsweb_password(text: str) -> str:
    """Спрятать пароль из «док вход <логин> <пароль>» (логи, телеметрия).

    Пароль — весь остаток строки (может содержать пробелы). Команды без
    пароля и любой другой текст возвращаются без изменений.
    """
    if not text:
        return text
    m = re.search(
        r"""(?i)\b(?:док|docs?|документация)\s+"""
        r"""(?:вход|войти|login)\s+"""
        r"""("(?:[^"]*)"|'(?:[^']*)'|«(?:[^»]*)»|\S+)\s+(.+)$""",
        text)
    if not m:
        return text
    return text[:m.start(2)] + "***"


# подкоманды `док команда …`
_DOCS_CMD_CREATE_RE = re.compile(
    r"^(?:создать|сохранить|create|new|add|обновить|update)\s+(.+)$",
    re.I | re.S)
_DOCS_CMD_DEL_RE = re.compile(
    r"^(?:удалить|delete|del|rm)\s+(.+)$", re.I | re.S)
_DOCS_CMD_SHOW_RE = re.compile(
    r"^(?:показать|покажи|смотреть|show|info)\s+(.+)$", re.I | re.S)


def _parse_docsweb_command(body: str) -> dict:
    """Разбор `док команда …` (cmd=command / command_list)."""
    body = (body or "").strip()
    if not body or body.lower() in ("список", "list"):
        return {"intent": "docsweb", "params": {"cmd": "command_list"}}

    m = _DOCS_CMD_CREATE_RE.match(body)
    if m:
        # имя — первый токен, остаток — тело команды (с $параметрами)
        name, command = _sqlweb_table_token(m.group(1))
        return {"intent": "docsweb", "params": {
            "cmd": "command_create", "name": name,
            "command": (command or "").strip()}}

    m = _DOCS_CMD_DEL_RE.match(body)
    if m:
        return {"intent": "docsweb", "params": {
            "cmd": "command_delete", "name": m.group(1).strip()}}

    m = _DOCS_CMD_SHOW_RE.match(body)
    if m:
        return {"intent": "docsweb", "params": {
            "cmd": "command_show", "name": m.group(1).strip()}}

    # `док команда <имя> [значения…]` — запуск сохранённой команды
    name, args = _sqlweb_table_token(body)
    return {"intent": "docsweb", "params": {
        "cmd": "command_run", "name": name, "args": args.strip()}}


# пары «ключ=значение» для `док создать/изменить` («текст=…» — до конца
# строки, может содержать пробелы)
_DOCS_PAIR_TEXT_RE = re.compile(
    r"\b(?:текст|text|содержимое|content)\s*[=:]\s*(.*)$", re.I | re.S)
_DOCS_PAIR_KV_RE = re.compile(r"\b([A-Za-zА-Яа-яЁё_]+)\s*[=:]\s*"
                              r"([^\s;]+)", re.I)


def _docsweb_pairs(body: str) -> tuple[dict, str]:
    """Пары «ключ=значение» из остатка: (dict, заголовок-текст до пар).

    «текст=…»/«содержимое=…» — спец-пара: значение до конца строки
    (текст статьи с пробелами). Остальные пары — одиночные токены.
    """
    text_val: Optional[str] = None
    head = body
    m = _DOCS_PAIR_TEXT_RE.search(body or "")
    if m:
        text_val = m.group(1).strip().strip('"\'')
        head = body[:m.start()]
    args: dict = {}
    for pm in _DOCS_PAIR_KV_RE.finditer(head):
        key = pm.group(1).lower()
        val = pm.group(2).strip().strip('"\'')
        args[key] = val
    if text_val is not None:
        args["content"] = text_val
    return args, head.strip()


def parse_docsweb(text: str) -> Optional[dict]:
    """Команды режима документации (префикс «док …») -> intent 'docsweb'.

    Возвращает None, если сообщение не начинается с «док»/«docs»/
    «документация» — тогда parse() разбирает его как обычную команду бота.
    """
    if not text:
        return None
    m = _DOCS_PREFIX_RE.match(text.strip())
    if not m:
        return None
    rest = (m.group(1) or "").strip()
    if not rest:
        return {"intent": "docsweb", "params": {"cmd": "help"}}

    cm = _DOCS_CMD_RE.match(rest)
    if not cm:
        return {"intent": "docsweb", "params": {"cmd": "help"}}
    word = cm.group(1).lower()
    body = (cm.group(2) or "").strip()

    cmd = _DOCSWEB_CMDS.get(word)
    if cmd is None:
        return {"intent": "docsweb", "params": {"cmd": "help"}}

    p: dict = {"cmd": cmd}

    if cmd in ("help", "logout", "who", "server"):
        return {"intent": "docsweb", "params": p}

    if cmd == "login":
        # Логин в кавычках может содержать пробелы ("Ghjrjamtd Д.В.",
        # «Ghjrjamtd Д.В.»); пароль — остаток строки и тоже может
        # содержать пробелы (как в `sql вход`).
        quoted = re.match(r"""^[«"']([^»"']+)[»"'](?:\s+(.+))?$""",
                          body, re.S)
        if quoted:
            p["login"] = quoted.group(1).strip()
            p["password"] = (quoted.group(2) or "").strip()
        else:
            mm = re.match(r"^(\S+)(?:\s+(.+))?$", body, re.S)
            p["login"] = mm.group(1) if mm else ""
            p["password"] = (mm.group(2) or "").strip() if mm else ""
        return {"intent": "docsweb", "params": p}

    # --- сохранённые команды: `док команда создать|удалить|показать|<имя>`
    if cmd in ("command", "command_list"):
        return _parse_docsweb_command(body)

    if cmd == "programs":
        # `док программы [ID|часть имени]`
        p["search"] = body.strip()
        return {"intent": "docsweb", "params": p}

    if cmd == "docs":
        # `док статьи [ID|имя программы] [вид]`
        kind = _docsweb_norm_kind(body)
        ref = body
        if kind:
            ref = (_DOCS_KIND_TECH_RE.sub(" ",
                    _DOCS_KIND_USER_RE.sub(" ", ref))).strip()
        p["program_ref"] = ref.strip()
        p["kind"] = kind
        return {"intent": "docsweb", "params": p}

    if cmd == "doc":
        # `док статья <ID>`
        p["doc_id"] = int(body.strip() or 0) if body.strip().isdigit() else 0
        return {"intent": "docsweb", "params": p}

    if cmd == "search":
        # `док поиск <текст> [программа <ID|имя>] [вид]`
        kind = _docsweb_norm_kind(body)
        if kind:
            body = (_DOCS_KIND_TECH_RE.sub(" ",
                    _DOCS_KIND_USER_RE.sub(" ", body))).strip()
        program_ref = ""
        pm = re.search(r"\b(?:программ\w*|program)\s*[=:]?\s*(\S+)", body,
                       re.I)
        if pm:
            program_ref = pm.group(1)
            body = (body[:pm.start()] + " " + body[pm.end():]).strip()
        p.update({"q": body.strip(), "program_ref": program_ref,
                  "kind": kind})
        return {"intent": "docsweb", "params": p}

    if cmd == "revisions":
        # `док ревизии <ID статьи>`
        p["doc_id"] = int(body.strip() or 0) if body.strip().isdigit() else 0
        return {"intent": "docsweb", "params": p}

    if cmd == "revision":
        # `док ревизия <ID>`
        p["rev_id"] = int(body.strip() or 0) if body.strip().isdigit() else 0
        return {"intent": "docsweb", "params": p}

    if cmd == "history":
        # `док история <ID|имя>` / `док история добавить <ID> <текст>`
        first = body.split(None, 1)
        if first and first[0].lower() in ("добавить", "добавь", "add"):
            rest = first[1] if len(first) > 1 else ""
            ref, text_val = _sqlweb_table_token(rest)
            p["cmd"] = "history_add"
            p["program_ref"] = ref
            p["text"] = text_val.strip()
            return {"intent": "docsweb", "params": p}
        p["program_ref"] = body.strip()
        return {"intent": "docsweb", "params": p}

    if cmd == "export":
        # `док экспорт статья <ID> <fmt>` /
        # `док экспорт программа <ID|имя> <fmt> [вид]`
        m2 = re.match(r"^(?:стать[юяи]|doc)\s+(\d+)\s+([A-Za-z]+)\s*(.*)$",
                      body, re.I | re.S)
        m3 = re.match(r"^(?:программ\w*|program)\s+(.+?)\s+([A-Za-z]+)\s*(.*)$",
                      body, re.I | re.S)
        if m2:
            p["cmd"] = "export_doc"
            p["doc_id"] = int(m2.group(1))
            p["fmt"] = m2.group(2).lower()
            kind = _docsweb_norm_kind(m2.group(3) or "")
            if kind:
                p["kind"] = kind
        elif m3:
            p["cmd"] = "export_program"
            p["program_ref"] = m3.group(1).strip()
            p["fmt"] = m3.group(2).lower()
            kind = _docsweb_norm_kind(m3.group(3) or "")
            if kind:
                p["kind"] = kind
        else:
            return {"intent": "docsweb", "params": {
                "cmd": "help",
                "_hint": ("Формат: `док экспорт статья <ID> "
                          "<docx|pdf|html>` или `док экспорт программа "
                          "<ID|имя> <docx|pdf|html> [вид]`.")}}
        return {"intent": "docsweb", "params": p}

    if cmd == "create":
        # `док создать <заголовок> [slug=…] [программа=ID] [вид=…]
        #  [раздел=…] [порядок=n] [текст=…]`
        title, pairs_body = _sqlweb_table_token(body)
        args, _head = _docsweb_pairs(pairs_body)
        p["title"] = title
        p["args"] = args
        return {"intent": "docsweb", "params": p}

    if cmd == "update":
        # `док изменить <ID> [текст=…] [заголовок=…] [раздел=…] [программа=ID]`
        doc_id_tok, pairs_body = _sqlweb_table_token(body)
        p["doc_id"] = int(doc_id_tok) if doc_id_tok.isdigit() else 0
        args, _head = _docsweb_pairs(pairs_body)
        p["args"] = args
        return {"intent": "docsweb", "params": p}

    if cmd == "delete":
        # `док удалить <ID статьи>`
        p["doc_id"] = int(body.strip() or 0) if body.strip().isdigit() else 0
        return {"intent": "docsweb", "params": p}

    if cmd == "restore":
        # `док вернуть <ID ревизии>`
        p["rev_id"] = int(body.strip() or 0) if body.strip().isdigit() else 0
        return {"intent": "docsweb", "params": p}

    return {"intent": "docsweb", "params": {"cmd": "help"}}

