"""Рендер PDF (reportlab): таблица спецификации и протокол измерений.

Шрифт с кириллицей ищется в ./fonts и стандартных каталогах системы
(DejaVuSans / Liberation / Arial). Если ни один не найден — PDF будет
создан встроенным Helvetica (кириллица заменится на '?'), в лог пишется
предупреждение: положите DejaVuSans.ttf (+DejaVuSans-Bold.ttf) в ./fonts.
"""
from __future__ import annotations

import logging
import os
import tempfile
import time
from typing import Optional

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)

from config import SETTINGS

log = logging.getLogger(__name__)

_FONT: Optional[str] = None
_FONT_BOLD: Optional[str] = None

_FONT_CANDIDATES = (
    ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
    ("DejaVuSans.ttf", "DejaVuSans.ttf"),
    ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf"),
    ("arial.ttf", "arialbd.ttf"),
)

_BLUE = colors.HexColor("#1f4e79")
_LIGHT = colors.HexColor("#eef3f8")
_GRID = colors.HexColor("#9fb3c8")


def _register_fonts() -> tuple[Optional[str], Optional[str]]:
    """Найти и зарегистрировать шрифт с кириллицей. (regular, bold)."""
    global _FONT, _FONT_BOLD
    if _FONT is not None:
        return _FONT, _FONT_BOLD
    for regular, bold in _FONT_CANDIDATES:
        reg_path = bold_path = None
        for d in SETTINGS.pdf_font_dirs:
            r, b = os.path.join(d, regular), os.path.join(d, bold)
            if os.path.isfile(r) and not reg_path:
                reg_path = r
            if os.path.isfile(b) and not bold_path:
                bold_path = b
        if reg_path:
            try:
                pdfmetrics.registerFont(TTFont("BotSans", reg_path))
                _FONT = "BotSans"
                if bold_path:
                    pdfmetrics.registerFont(TTFont("BotSans-Bold", bold_path))
                    _FONT_BOLD = "BotSans-Bold"
                log.info("PDF шрифт: %s", reg_path)
            except Exception as e:
                log.warning("Шрифт %s не зарегистрирован: %s", reg_path, e)
                _FONT = None
                continue
            return _FONT, _FONT_BOLD
    if _FONT is None:
        log.warning(
            "Не найден шрифт с кириллицей — положите DejaVuSans.ttf в ./fonts")
        _FONT = "Helvetica"
        _FONT_BOLD = "Helvetica-Bold"
    return _FONT, _FONT_BOLD


def _styles():
    reg, bold = _register_fonts()
    base = getSampleStyleSheet()
    title = ParagraphStyle(
        "BotTitle", parent=base["Title"], fontName=bold or reg, fontSize=15)
    head = ParagraphStyle(
        "BotHead", parent=base["Normal"], fontName=bold or reg, fontSize=10)
    cell = ParagraphStyle(
        "BotCell", parent=base["Normal"], fontName=reg or "Helvetica", fontSize=8)
    cell_b = ParagraphStyle(
        "BotCellB", parent=cell, fontName=bold or reg, fontSize=8)
    return title, head, cell, cell_b


def _fmt(v, rnd: Optional[int]) -> str:
    if v is None:
        return ""
    try:
        if rnd is not None:
            return f"{float(v):.{rnd}f}"
    except (TypeError, ValueError):
        pass
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _table_style(n_rows: int) -> TableStyle:
    style: list = [
        ("BACKGROUND", (0, 0), (-1, 0), _BLUE),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), _FONT_BOLD or "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.4, _GRID),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]
    for i in range(1, n_rows):
        if i % 2 == 0:
            style.append(("BACKGROUND", (0, i), (-1, i), _LIGHT))
    return TableStyle(style)


def _header_block(head_style, title: str, lines: list[tuple[str, str]]):
    """Пара (заголовок, мини-таблица реквизитов)."""
    data = [[Paragraph(f"<b>{k}:</b>", head_style), Paragraph(str(v or "—"), head_style)]
            for k, v in lines]
    t = Table(data, colWidths=[45 * mm, None])
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 1),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
    ]))
    return [Paragraph(title, head_style), Spacer(1, 4 * mm), t, Spacer(1, 4 * mm)]


def _footer_note(cell_style) -> Paragraph:
    stamp = time.strftime("%d.%m.%Y %H:%M")
    return Paragraph(
        f"Сформировано RocketBot {stamp} по данным производственной БД",
        cell_style)


# ---------------------------------------------------------------------------
# PDF: таблица спецификации
# ---------------------------------------------------------------------------
def spec_pdf(spec: dict, out_path: str) -> str:
    title, head, cell, cell_b = _styles()
    doc = SimpleDocTemplate(
        out_path, pagesize=A4,
        leftMargin=12 * mm, rightMargin=12 * mm,
        topMargin=12 * mm, bottomMargin=14 * mm,
        title=f"Спецификация {spec['spc']}")

    story = _header_block(
        head, f"Спецификация {spec['spc']}", [
            ("Описание", spec.get("text") or ""),
            ("Тип", spec.get("type") or ""),
            ("Номинал", spec.get("nominal") or ""),
            ("Температурный профиль", spec.get("profile") or ""),
        ])

    data = [[Paragraph("<b>Параметр</b>", cell_b),
             Paragraph("<b>Описание</b>", cell_b),
             Paragraph("<b>Min</b>", cell_b),
             Paragraph("<b>Max</b>", cell_b)]]
    for n in spec["norms"]:
        data.append([
            Paragraph(str(n["parameter"]), cell),
            Paragraph(str(n["note_mini"] or n["note"] or ""), cell),
            Paragraph(_fmt(n["min"], n["round"]), cell),
            Paragraph(_fmt(n["max"], n["round"]), cell),
        ])
    t = Table(data, colWidths=[32 * mm, 80 * mm, 32 * mm, 24 * mm], repeatRows=1)
    t.setStyle(_table_style(len(data)))
    story += [t, Spacer(1, 6 * mm), _footer_note(cell)]

    doc.build(story)
    return out_path


# ---------------------------------------------------------------------------
# PDF: протокол измерений
# ---------------------------------------------------------------------------
def protocol_pdf(data: dict, out_path: str) -> str:
    title, head, cell, cell_b = _styles()
    doc = SimpleDocTemplate(
        out_path, pagesize=landscape(A4),
        leftMargin=10 * mm, rightMargin=10 * mm,
        topMargin=10 * mm, bottomMargin=12 * mm,
        title=f"Протокол МСК {data.get('msk') or ''}")

    p_n = data.get("protokol_n") or ""
    label = f"Протокол {p_n} " if p_n else "Протокол измерений "
    story = _header_block(
        head, label.strip(), [
            ("МСК", data.get("msk") or ""),
            ("Спецификация", (data.get("spc") or "")
             + (f" ({data['spec_text']})" if data.get("spec_text") else "")),
            ("Номинал", data.get("nominal") or ""),
            ("Дата измерений", data.get("date") or ""),
            ("Тип", data.get("type") or "ОТК"),
        ])

    # Нормы спецификации
    if data.get("norms"):
        story.append(Paragraph("Нормы спецификации", head))
        story.append(Spacer(1, 2 * mm))
        nd = [[Paragraph("<b>Параметр</b>", cell_b),
               Paragraph("<b>Описание</b>", cell_b),
               Paragraph("<b>Min</b>", cell_b),
               Paragraph("<b>Max</b>", cell_b)]]
        for n in data["norms"]:
            nd.append([
                Paragraph(str(n["parameter"]), cell),
                Paragraph(str(n["note_mini"] or n["note"] or ""), cell),
                Paragraph(_fmt(n["min"], n["round"]), cell),
                Paragraph(_fmt(n["max"], n["round"]), cell),
            ])
        nt = Table(nd, colWidths=[30 * mm, 70 * mm, 30 * mm, 25 * mm], repeatRows=1)
        nt.setStyle(_table_style(len(nd)))
        story += [nt, Spacer(1, 5 * mm)]

    # Измерения: строки — параметры, столбцы — резонаторы (кусками по 8)
    measured = data.get("measured") or []
    numbers = [m["number"] for m in measured]
    if numbers:
        col_chunk = 8
        col_width = 24 * mm
        story.append(Paragraph("Результаты измерений", head))
        story.append(Spacer(1, 2 * mm))
        for start in range(0, len(numbers), col_chunk):
            chunk = measured[start:start + col_chunk]
            hdr = [Paragraph("<b>Параметр</b>", cell_b)]
            hdr += [Paragraph(f"<b>{m['number']}</b>", cell_b) for m in chunk]
            rows = [hdr]
            for n in data.get("norms") or []:
                row = [Paragraph(
                    str(n["note_mini"] or n["parameter"]), cell)]
                for m in chunk:
                    row.append(Paragraph(
                        _fmt(m["values"].get(n["parameter"]), n["round"]), cell))
                rows.append(row)
            t = Table(rows, colWidths=[55 * mm] + [col_width] * len(chunk),
                      repeatRows=1)
            t.setStyle(_table_style(len(rows)))
            story += [t, Spacer(1, 4 * mm)]
            if start + col_chunk < len(numbers):
                story.append(Paragraph(
                    f"Продолжение (номера {numbers[start + col_chunk]}…)",
                    cell))
                story.append(Spacer(1, 2 * mm))

    story += [Spacer(1, 5 * mm), _footer_note(cell)]
    doc.build(story)
    return out_path


def make_filename(prefix: str, key: str) -> str:
    """reports/<prefix>_<key>_<YYYYmmdd_HHMMSS>.pdf"""
    safe = "".join(c for c in key if c.isalnum() or c in "-._")[:60] or "x"
    directory = SETTINGS.reports_dir
    directory.mkdir(parents=True, exist_ok=True)
    return str(directory / f"{prefix}_{safe}_{time.strftime('%Y%m%d_%H%M%S')}.pdf")


def pdf_pages_png(pdf_path: str, dpi: int = 150) -> list[str]:
    """
    Страницы PDF -> PNG (запасной вариант, если загрузка файла не проходит).
    Требует PyMuPDF (pip install pymupdf); без него возвращает [].
    """
    try:
        import pymupdf as fitz
    except ImportError:
        try:
            import fitz  # старое имя PyMuPDF
        except ImportError:
            log.warning("PyMuPDF не установлен — отправка страницами-картинками "
                        "недоступна (pip install pymupdf)")
            return []
    out_dir = tempfile.mkdtemp(prefix="rcbot_pdf_")
    base = os.path.splitext(os.path.basename(pdf_path))[0]
    paths: list[str] = []
    with fitz.open(pdf_path) as doc:
        for i, page in enumerate(doc):
            pix = page.get_pixmap(dpi=dpi)
            p = os.path.join(out_dir, f"{base}_p{i + 1}.png")
            pix.save(p)
            paths.append(p)
    return paths
