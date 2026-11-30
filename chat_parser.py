"""Детерминированный разбор запросов чата (без LLM).

Поддерживаемые формулировки:
  * «спецификация РК507-98.415М-220» / просто код спецификации сообщением
  * «спецификация pdf РК507-98.415М-220»      — то же + PDF в чат
  * «список спецификаций [текст]»
  * «протоколы мск 456» / «найди протоколы на МСК 456»
  * «протокол ID 42» / «42»                    — реквизиты протокола
  * «протокол pdf мск 456 номера JN4450-JN4455» — PDF в чат (МСК + номера)
  * «протокол pdf ID 42»                        — PDF сохранённого протокола
  * «help» / «помощь»

Возвращает {'intent': str, 'params': dict} или None.
"""
from __future__ import annotations

import re
from typing import Optional

from spec_resolver import SPEC_CODE_RE

_SPEC_WORD = r"(?:спецификац\w*|спек\w*|spc|spec)"
_PDF_KW_RE = re.compile(r"\b(?:pdf|пдф)\b|напечат\w*|распечат\w*|печать", re.I)

_HELP_RE = re.compile(r"^\s*(?:/start|help|помощь|команды|\?)\s*$", re.I)
_SPEC_LIST_RE = re.compile(
    rf"(?:список|покажи|показать|какие)\s+{_SPEC_WORD}"
    rf"|{_SPEC_WORD}\w*\s+список", re.I)
_SEARCH_SPEC_RE = re.compile(
    rf"(?:список|покажи|показать|найди|поищи)\s+{_SPEC_WORD}", re.I)

_PROTOCOL_KW_RE = re.compile(r"протокол", re.I)
_MSK_RE = re.compile(r"\b(?:мск|msk)\s*[:№]?\s*([A-Za-zА-Яа-я0-9][\w\-.]*)", re.I)
_PROTOCOL_ID_RE = re.compile(
    r"(?:протокол\w*[\s№#:]*(?:id\s*)?|id\s*протокол\w*[\s№#:]*)\s*(\d{2,})", re.I)
_ANY_ID_RE = re.compile(r"\b(?:id|№|no\.?)\s*[:=#]?\s*(\d{2,})", re.I)
_BARE_DIGITS_RE = re.compile(r"^\s*(\d{3,})\s*$")
_PSI_RE = re.compile(r"\bпси\b", re.I)
_OTK_RE = re.compile(r"\bотк\b|предъяв", re.I)
_NUMBERS_KW_RE = re.compile(
    r"номер\w*\s*[:\-]?\s*([^\n.;]+)", re.I)
_NUM_TOKEN_RE = re.compile(
    r"\b([A-Za-z]{0,4}\d{3,8}(?:\s*[-–—]\s*[A-Za-z]{0,4}\d{3,8})?)\b")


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


def _extract_msk(text: str) -> Optional[str]:
    m = _MSK_RE.search(text)
    if not m:
        return None
    return m.group(1).strip() or None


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


def parse(text: str) -> Optional[dict]:
    if not text or not text.strip():
        return None
    t = text.strip()
    low = t.lower()

    if _HELP_RE.match(low):
        return {"intent": "help", "params": {}}

    code = SPEC_CODE_RE.search(t)
    code_val = code.group(1) if code else None

    # --- спецификации ---------------------------------------------------
    if re.search(rf"{_SPEC_WORD}", low):
        if _SEARCH_SPEC_RE.search(t) or _SPEC_LIST_RE.search(t):
            m = re.search(rf"{_SPEC_WORD}\w*\s*[:№]?\s*(.+)", t, re.I)
            search = ""
            if m and not SPEC_CODE_RE.search(m.group(1) or ""):
                search = (m.group(1) or "").strip()
            if search.lower() in ("список", "pdf", "пдф"):
                search = ""
            return {"intent": "spec_list", "params": {"search": search}}
        if code_val:
            return {"intent": "spec_show", "params": {
                "spc": code_val, "pdf": bool(_PDF_KW_RE.search(low))}}
        return {"intent": "spec_list", "params": {"search": ""}}

    # код спецификации без ключевого слова («рк507-98.415м-220»)
    if code_val and re.fullmatch(
            SPEC_CODE_RE.pattern.replace(
                r"(?<![A-Za-zА-Яа-я0-9])", "").replace(
                r"(?![A-Za-zА-Яа-я0-9])", ""),
            t.strip()):
        return {"intent": "spec_show", "params": {
            "spc": code_val, "pdf": bool(_PDF_KW_RE.search(low))}}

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

    # голый ID протокола («42»)
    m = _BARE_DIGITS_RE.match(t)
    if m:
        return {"intent": "protocol_info",
                "params": {"protokol_id": int(m.group(1))}}

    return None
