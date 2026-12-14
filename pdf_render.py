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
    Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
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

    info = [
        ("Описание", spec.get("text") or ""),
        ("Тип", spec.get("type") or ""),
        ("Номинал", spec.get("nominal") or ""),
        ("Температурный профиль", spec.get("profile") or ""),
    ]
    # тип измерения (LoadType) и нагрузочная ёмкость Cl (Loadvalue), пФ
    if spec.get("load_type_label"):
        info.append(("Тип измерения", spec["load_type_label"]))
    cl = spec.get("cl_value")
    if cl is not None and cl > 0:
        info.append(("Нагрузочная ёмкость, пФ", _fmt(cl, None)))
    story = _header_block(head, f"Спецификация {spec['spc']}", info)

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
    story += [t]

    # нормы нежелательных резонансов — если они есть в строке спецификации
    spur = spec.get("spur_norms") or []
    if spur:
        data = [[Paragraph(f"<b>{h}</b>", cell_b) for h in (
            "Полоса", "Частота, кГц — мин", "Частота, кГц — макс",
            "Ослабление, дБ — мин", "Ослабление, дБ — макс",
            "T начала, °C", "T конца, °C", "Ед. уровня")]]
        for b in spur:
            data.append([
                Paragraph(str(b.get("band") or ""), cell),
                Paragraph(_fmt(b.get("freq_min"), 2), cell),
                Paragraph(_fmt(b.get("freq_max"), 2), cell),
                Paragraph(_fmt(b.get("sup_min"), 1), cell),
                Paragraph(_fmt(b.get("sup_max"), 1), cell),
                Paragraph(_fmt(b.get("t_begin"), None), cell),
                Paragraph(_fmt(b.get("t_end"), None), cell),
                Paragraph(str(b.get("amp_unit") or ""), cell),
            ])
        t = Table(data, repeatRows=1,
                  colWidths=[20 * mm, 25 * mm, 25 * mm, 29 * mm, 29 * mm,
                             21 * mm, 21 * mm, 16 * mm])
        t.setStyle(_table_style(len(data)))
        story += [Spacer(1, 6 * mm), Paragraph("Нежелательные резонансы", head),
                  Spacer(1, 2 * mm), t]

    # нормы фазовых шумов — если они есть в строке спецификации
    phase = spec.get("phase_noise") or []
    if phase:
        data = [[Paragraph(f"<b>{h}</b>", cell_b) for h in
                 ("Норма", "Отстройка, Гц", "Min", "Max")]]
        for g in phase:
            data.append([
                Paragraph(str(g.get("n") or ""), cell),
                Paragraph(_fmt(g.get("offset"), None), cell),
                Paragraph(_fmt(g.get("min"), None), cell),
                Paragraph(_fmt(g.get("max"), None), cell),
            ])
        t = Table(data, repeatRows=1,
                  colWidths=[40 * mm, 60 * mm, 43 * mm, 43 * mm])
        t.setStyle(_table_style(len(data)))
        story += [Spacer(1, 6 * mm), Paragraph("Фазовые шумы", head),
                  Spacer(1, 2 * mm), t]

    story += [Spacer(1, 6 * mm), _footer_note(cell)]

    doc.build(story)
    return out_path


# ---------------------------------------------------------------------------
# PDF: протокол измерений (точная форма create_protocol из DashBoard_New,
# Temperature_Measure/Report.py: A4 portrait, QR, Courier-шапка, таблица
# параметры x резонаторы, подсветка брака, колонтитул «Страница/Исполнитель»)
# ---------------------------------------------------------------------------
_HDR_BG = colors.HexColor("#DDDDDD")
_NORM_BG = colors.HexColor("#E8E8E8")
_STAT_BG = colors.HexColor("#F5F5F5")
_ROW_BAD = colors.HexColor("#FFFACD")
_BAD_ORANGE = colors.HexColor("#FF9933")


def _qr_image(measure_id) -> Optional[object]:
    """QR-код measure_id как PNG-буфер (аналог generate_qr_code); None без qrcode."""
    try:
        import io as _io
        import qrcode
    except ImportError:
        log.warning("qrcode не установлен (pip install qrcode) — QR в протоколе "
                    "не будет отрисован")
        return None
    qr = qrcode.make(str(measure_id))
    buf = _io.BytesIO()
    qr.save(buf, format="PNG")
    buf.seek(0)
    return buf


def _load_type_string(view: dict) -> str:
    out_str = ""
    load_type = str(view.get("LoadType") or "")
    if load_type == "EQREACT":
        out_str = load_type + ("(по формуле)" if view.get("Virtual") == 1 else "")
    else:
        out_str = load_type
    if load_type != "SERIES":
        out_str += "  Нагрузочная емкость " + str(view.get("LoadValue") or 0) + " пФ"
    return out_str


def _poverka_string(view: dict) -> str:
    label = "Дата поверки" if view.get("Poverka") == 1 else "Дата калибровки"
    return f"{label}: {view.get('Poverka_Date') or ''}".rjust(40)


def _header_content_table(view: dict, font: str):
    """format_header_content из Report.py (Courier 10, значения справа)."""
    spc_name = str(view.get("Spc_Text") or "")
    if view.get("PMI") == 1:
        spc_name = "ПМИ " + spc_name
    elif view.get("PMI") == 2:
        spc_name = "SMD " + spc_name
    corr = ""
    if view.get("F_correction"):
        corr += " Точность настройки"
    if view.get("TCH_correction"):
        corr += "  ТЧХ"
    if not corr:
        corr = "Нет"
    data = [
        ["Протокол измерений резонаторов   ", spc_name],
        ["Дата выполнения", time.strftime("%d.%m.%Y")],
        ["MCK", str(view.get("MSK") or "")],
        ["Номинал", f"{view.get('Nominal') or ''} МГц"],
        ["Позиции", str(view.get("Position_str") or "")],
        ["Температурный профиль", f"{view.get('Profile') or ''} ({view.get('Temp') or ''})"],
        ["Тип ТЧХ", str(view.get("TCH_Type") or "")],
        ["Коррекция", corr],
        ["Файл", f"{view.get('FileName') or ''} ({view.get('File_ID') or ''})"],
        ["Режим измерений", _load_type_string(view)],
        ["Установка", str(view.get("Machine_Type") or "")],
        ["Серийный номер", f"N{view.get('Machine_Serial') or ''}"],
        [_poverka_string(view), ""],
    ]
    t = Table(data, colWidths=[250, None])
    t.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), font),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("LEADING", (0, 0), (-1, -1), 12),
        ("ALIGN", (0, 0), (0, -1), "LEFT"),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("SPAN", (-2, -1), (-1, -1)),
        ("LINEBELOW", (-2, -1), (-1, -1), 0.5, colors.lightgrey),
    ]))
    return t


def _protocol_header(view: dict, measure_id, page_width, font: str) -> Table:
    """create_header: контент слева + QR 10x10 мм справа."""
    buf = _qr_image(measure_id)
    qr_cell = Image(buf, width=10 * mm, height=10 * mm) if buf else ""
    t = Table(
        [[_header_content_table(view, font), qr_cell]],
        colWidths=[page_width * 0.95, page_width * 0.05])
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ALIGN", (0, 0), (0, 0), "LEFT"),
        ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("LEFTPADDING", (0, 0), (0, 0), 0),
        ("RIGHTPADDING", (1, 0), (1, 0), 0),
    ]))
    return t


def _stat_cell(col: str, metric: str, stats: dict, round_map: dict) -> str:
    """get_stat_cell_content + патч округления Archive_Print._stat_rounding_ctx."""
    if col == "Status":
        if metric in ("Брак", "Годные"):
            v = (stats.get("total") or {}).get(metric)
            return f"{int(v)}" if v is not None else "-"
        return "-"
    if col == "Numbers":
        return "-"
    v = (stats.get("by_param") or {}).get(col, {}).get(metric)
    if v is None:
        return "-"
    if metric in ("Брак", "Годные"):
        return f"{int(v)}"
    decimals = round_map.get(col)
    try:
        decimals = int(decimals) if decimals is not None else 2
    except (TypeError, ValueError):
        decimals = 2
    return f"{float(v):.{decimals}f}"


def _highlight_styles(columns: list[str], rows: list[list],
                      bad_params: list[set], data_offset: int = 9) -> list:
    """get_highlight_styles: бракованные строки и параметр-ячейки."""
    styles: list = []
    try:
        pos_idx = columns.index("Positions")
        num_idx = columns.index("Numbers")
        st_idx = columns.index("Status")
    except ValueError:
        return styles
    last = len(columns) - 1
    col_idx = {c: i for i, c in enumerate(columns)}
    for i, row in enumerate(rows):
        if str(row[st_idx]) != "Брак":
            continue
        y = i + data_offset
        styles.append(("BACKGROUND", (0, y), (last, y), _ROW_BAD))
        for idx in (pos_idx, num_idx, st_idx):
            styles.append(("BACKGROUND", (idx, y), (idx, y), _BAD_ORANGE))
        for param in bad_params[i] if i < len(bad_params) else ():
            idx = col_idx.get(param)
            if idx is not None:
                styles.append(("BACKGROUND", (idx, y), (idx, y), _BAD_ORANGE))
    return styles


def protocol_pdf(data: dict, out_path: str) -> str:
    reg, bold = _register_fonts()
    font = reg or "Helvetica"
    bold_font = bold or "Helvetica-Bold"
    view = dict(data.get("view") or {})
    table = data.get("table") or {}
    columns: list[str] = table.get("columns") or []
    rows: list[list] = table.get("rows") or []
    headers: dict = table.get("headers") or {}
    round_map: dict = table.get("round_map") or {}
    stats: dict = table.get("stats") or {}
    bad_params: list = table.get("bad_params") or []
    spc_dict: dict = data.get("spc_map") or {}
    measure_id = data.get("measure_id") or ""

    doc = SimpleDocTemplate(
        out_path, pagesize=A4,
        leftMargin=10 * mm, rightMargin=10 * mm,
        topMargin=10 * mm, bottomMargin=15 * mm,
        title=f"Протокол МСК {view.get('MSK') or ''}")

    title_style = ParagraphStyle(
        "ProtocolTitle", fontName=bold_font, fontSize=12, leading=14,
        alignment=1, spaceAfter=5 * mm)
    head_style = ParagraphStyle(
        "ProtocolHead", fontName=font, fontSize=6, leading=9,
        alignment=1, wordWrap="CJK")
    norm_style = ParagraphStyle(
        "ProtocolNorm", fontName=font, fontSize=8, leading=8, alignment=1,
        textColor=colors.black, backColor=_STAT_BG, borderWidth=0.5,
        borderColor=colors.gray, borderPadding=(2, 2, 2))
    stat_label_style = ParagraphStyle(
        "ProtocolStatLabel", fontName=font, fontSize=8, leading=9, alignment=1,
        textColor=colors.black, backColor=_NORM_BG, borderWidth=0.5,
        borderColor=colors.gray, borderPadding=(2, 2, 2))
    stat_data_style = ParagraphStyle(
        "ProtocolStatData", fontName=font, fontSize=8, leading=9, alignment=1,
        textColor=colors.black, backColor=_STAT_BG, borderWidth=0.5,
        borderColor=colors.gray, borderPadding=(2, 2, 2))

    elements: list = [
        _protocol_header(view, measure_id, doc.width, font),
        Spacer(1, 5 * mm),
        Paragraph(
            f"Протокол измерений {view.get('Protokol_Type') or ''}  № {measure_id}",
            title_style),
    ]

    def _spec(label: str, value) -> str:
        try:
            if value is None:
                return ""
            return f"<b>{label}:</b> {float(value):.2f}"
        except (TypeError, ValueError):
            return ""

    header_row = [Paragraph(headers.get(c, c), head_style) for c in columns]
    max_row = [Paragraph(
        _spec("Макс", spc_dict[c]["Max"]) if c in spc_dict else "", norm_style)
        for c in columns]
    min_row = [Paragraph(
        _spec("Мин", spc_dict[c]["Min"]) if c in spc_dict else "", norm_style)
        for c in columns]

    table_data: list = [header_row, max_row, min_row]
    for metric in ("Брак", "Годные", "Макс", "Мин", "Среднее", "СтОткл"):
        stat = [Paragraph(metric, stat_label_style)]
        for c in columns:
            if c == "Positions":
                continue
            stat.append(Paragraph(_stat_cell(c, metric, stats, round_map),
                                  stat_data_style))
        table_data.append(stat)
    table_data += rows

    num_cols = len(columns)
    main = Table(
        table_data,
        colWidths=[doc.width * 0.95 / num_cols] * num_cols if num_cols else None,
        repeatRows=9)
    style: list = [
        ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
        ("FONTNAME", (0, 0), (-1, -1), font),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BACKGROUND", (0, 0), (-1, 0), _HDR_BG),
        ("BACKGROUND", (0, 1), (-1, 2), _NORM_BG),
        ("BACKGROUND", (0, 3), (-1, 8), _STAT_BG),
        ("FONTSIZE", (0, 0), (-1, 0), 6),
        ("FONTSIZE", (0, 1), (-1, 2), 6),
        ("FONTSIZE", (0, 3), (-1, 8), 6),
        ("FONTSIZE", (0, 9), (-1, -1), 9),
        ("LEADING", (0, 0), (-1, -1), 9),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]
    for col_idx, col in enumerate(columns):
        if col not in spc_dict:
            style.append(("SPAN", (col_idx, 0), (col_idx, 2)))
    style += _highlight_styles(columns, rows, bad_params)
    main.setStyle(TableStyle(style))
    elements.append(main)

    def add_footer(canvas, doc_):
        canvas.saveState()
        canvas.setFont(font, 8)
        canvas.drawString(doc_.width - 20 * mm, 10 * mm,
                          f"Страница {canvas.getPageNumber()}")
        canvas.drawString(doc_.width - 170 * mm, 10 * mm,
                          f"Исполнитель   {view.get('Operator') or ''}")
        canvas.restoreState()

    doc.build(elements, onFirstPage=add_footer, onLaterPages=add_footer)
    return out_path


# ---------------------------------------------------------------------------
# PDF: график ТЧХ (аналог ResonatorGraph в DashBoard_New)
# ---------------------------------------------------------------------------
def tchx_chart_png(data: dict) -> str:
    """Серии ТЧХ -> PNG (matplotlib Agg)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(11, 7), dpi=150)
    n_scatter = sum(1 for s in data.get("series") or []
                    if s.get("kind") == "scatter")
    for s in data.get("series") or []:
        color = tuple(c / 255 for c in s.get("color") or (0, 0, 0))
        if s.get("kind") == "line":
            ax.plot(s["xs"], s["ys"], color=color, linewidth=1.2,
                    label=s.get("label"))
        else:
            ax.plot(s["xs"], s["ys"], ".", color=color, markersize=4,
                    label=s.get("label") if n_scatter <= 12 else None)
    ax.grid(True)
    ax.set_xlabel(data.get("xlabel") or "")
    ax.set_ylabel(data.get("ylabel") or "")
    ax.set_title(data.get("title") or "")
    if n_scatter <= 12:
        ax.legend(fontsize=8, loc="best")
    fig.tight_layout()
    fd, path = tempfile.mkstemp(prefix="rcbot_tchx_", suffix=".png")
    os.close(fd)
    fig.savefig(path)
    plt.close(fig)
    return path


def tchx_pdf(data: dict, out_path: str) -> str:
    reg, bold = _register_fonts()
    doc = SimpleDocTemplate(
        out_path, pagesize=landscape(A4),
        leftMargin=12 * mm, rightMargin=12 * mm,
        topMargin=10 * mm, bottomMargin=12 * mm,
        title=data.get("title") or "ТЧХ")
    title_style = ParagraphStyle(
        "TchxTitle", fontName=bold or reg or "Helvetica-Bold", fontSize=12,
        leading=14, alignment=1, spaceAfter=3 * mm)
    cell_style = ParagraphStyle(
        "TchxCaption", fontName=reg or "Helvetica", fontSize=9, leading=11,
        alignment=1)
    story = [Paragraph(data.get("title") or "ТЧХ", title_style)]
    try:
        png = tchx_chart_png(data)
        img_h = doc.height - 32 * mm
        img_w = min(doc.width, img_h * 11.0 / 7.0)
        img = Image(png, width=img_w, height=img_h)
        img.hAlign = "CENTER"
        story.append(img)
        story.append(Spacer(1, 3 * mm))
        story.append(Paragraph(data.get("caption") or "", cell_style))
    except Exception:
        log.exception("Не удалось отрисовать график ТЧХ")
        story.append(Paragraph("[ERR] Не удалось отрисовать график ТЧХ",
                               cell_style))
    doc.build(story)
    return out_path


# ---------------------------------------------------------------------------
# График плотности распределения (гистограмма + гауссово KDE)
# ---------------------------------------------------------------------------
def density_chart_png(data: dict) -> str:
    """
    Плотность распределения значений параметра -> PNG (matplotlib Agg).
    data: {values: [...], title, xlabel, norm_min, norm_max, mean, stdev}.
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    values = np.asarray(
        [v for v in data.get("values") or []
         if isinstance(v, (int, float))], dtype=float)
    if values.size < 5:
        raise ValueError("слишком мало значений для плотности распределения")

    sd = float(np.std(values, ddof=1)) if values.size > 1 else 0.0
    span = float(values.max() - values.min()) or (sd or 1.0)
    lo, hi = float(values.min()) - 0.1 * span, float(values.max()) + 0.1 * span
    grid = np.linspace(lo, hi, 300)

    dens = None
    h = 1.06 * sd * values.size ** (-1 / 5) if sd > 0 else 0.0
    if h > 0:
        dens = np.exp(-0.5 * ((grid[:, None] - values[None, :]) / h) ** 2) \
            .sum(axis=1) / (values.size * h * np.sqrt(2 * np.pi))

    fig, ax = plt.subplots(figsize=(9, 6), dpi=150)
    bins = max(10, min(40, int(np.ceil(np.sqrt(values.size)))))
    ax.hist(values, bins=bins, density=True, alpha=0.55,
            color="tab:blue", edgecolor="white", label="выборка")
    if dens is not None:
        ax.plot(grid, dens, color="tab:red", linewidth=1.8,
                label="плотность (KDE)")
    for label, key, color in (("Мин", "norm_min", "tab:orange"),
                              ("Макс", "norm_max", "tab:orange")):
        v = data.get(key)
        if isinstance(v, (int, float)) and lo <= float(v) <= hi:
            ax.axvline(float(v), color=color, linestyle="--", linewidth=1.2,
                       label=f"норма {label}: {v:g}")
    ax.grid(True, alpha=0.3)
    ax.set_xlabel(data.get("xlabel") or "")
    ax.set_ylabel("Плотность")
    ax.set_title(data.get("title") or "")
    handles, labels = ax.get_legend_handles_labels()
    if labels:
        ax.legend(fontsize=8, loc="best")
    fig.tight_layout()
    fd, path = tempfile.mkstemp(prefix="rcbot_density_", suffix=".png")
    os.close(fd)
    fig.savefig(path)
    plt.close(fig)
    return path


def stats_pdf(res: dict, out_path: str) -> str:
    """PDF-отчёт по статистике: реквизиты, таблица, графики плотности."""
    reg, bold = _register_fonts()
    doc = SimpleDocTemplate(
        out_path, pagesize=A4,
        leftMargin=12 * mm, rightMargin=12 * mm,
        topMargin=12 * mm, bottomMargin=14 * mm,
        title="Статистика измерений")
    title, head, cell, cell_b = _styles()

    info = []
    if res.get("rtype"):
        info.append(("Тип резонаторов", res["rtype"]))
    if res.get("msk"):
        info.append(("МСК", res["msk"]))
    from stats_service import format_period
    period = format_period(res.get("period_from"), res.get("period_to"))
    if period:
        info.append(("Период", period))
    info.append(("Всего записей (ПСИ)", str(res.get("records") or 0)))
    story = _header_block(head, "Статистика измерений (ПСИ)", info)

    for sec in res.get("sections") or []:
        story.append(Paragraph(
            f"Спецификация {sec.get('spc') or '—'}"
            + (f" — замер {sec['measure_id']}" if sec.get("measure_id") else ""),
            head))
        story.append(Paragraph(
            f"Записей: {sec.get('records')} (годных {sec.get('good')}, "
            f"брак {sec.get('bad')})", cell))
        story.append(Spacer(1, 2 * mm))
        data = [[Paragraph(f"<b>{h}</b>", cell_b) for h in
                 ("Параметр", "N", "Мин", "Макс", "Среднее", "Медиана",
                  "СтОткл", "Вне норм", "Выбросы IQR")]]
        for param in sec.get("order") or []:
            s = sec["stats"][param]
            data.append([
                Paragraph(str(param), cell),
                Paragraph(str(s["n"]), cell),
                Paragraph(_fmt(s["min"], None), cell),
                Paragraph(_fmt(s["max"], None), cell),
                Paragraph(_fmt(s["mean"], None), cell),
                Paragraph(_fmt(s["median"], None), cell),
                Paragraph(_fmt(s["stdev"], None), cell),
                Paragraph(str(s["out_norm"]), cell),
                Paragraph(", ".join(_fmt(v, None)
                                     for v in s["outliers"][:10]) or "—", cell),
            ])
        t = Table(data, repeatRows=1,
                  colWidths=[doc.width * w for w in
                             (0.16, 0.06, 0.10, 0.10, 0.11, 0.11,
                              0.10, 0.09, 0.17)])
        t.setStyle(_table_style(len(data)))
        story += [t, Spacer(1, 4 * mm)]

        for param in sec.get("order") or []:
            s = sec["stats"][param]
            if len(s.get("values") or []) < 5:
                continue
            try:
                png = density_chart_png({
                    "values": s["values"],
                    "title": f"Плотность распределения — {param}",
                    "xlabel": param,
                    "norm_min": s.get("norm_min"),
                    "norm_max": s.get("norm_max"),
                })
                img = Image(png, width=doc.width * 0.8,
                            height=doc.width * 0.8 * 6 / 9)
                img.hAlign = "CENTER"
                story += [img, Spacer(1, 3 * mm)]
            except Exception:
                log.exception("График плотности %s/%s", sec.get("spc"), param)

    for note in res.get("notes") or []:
        story.append(Paragraph(str(note), cell))
    story += [Spacer(1, 4 * mm), _footer_note(cell)]
    doc.build(story)
    return out_path


# ---------------------------------------------------------------------------
# PDF: полный результат SQL-запроса (SQL-режим, большие выборки)
# ---------------------------------------------------------------------------
_PDF_CELL_MAX = 400          # обрезка длинных значений в ячейке PDF


def _esc(text: str) -> str:
    """Экранирование HTML-разметки Paragraph (&, <, >)."""
    return (str(text).replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;"))


def _pdf_cell(v) -> str:
    """Значение ячейки PDF: строка с обрезкой слишком длинных значений."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return f"{v:g}"
    s = str(v).replace("\r", " ").replace("\n", " ")
    if len(s) > _PDF_CELL_MAX:
        s = s[:_PDF_CELL_MAX - 1] + "…"
    return s


def query_pdf(res: dict, sql: str, conn_label: str, out_path: str) -> str:
    """PDF с полным результатом SELECT (`sql запрос` / `sql ai`).

    Ландшафт A4: реквизиты (SQL, подключение, строки, длительность) и таблица
    со всеми строками и колонками (заголовок повторяется на каждой странице).
    Все значения приходят из БД и попадают в PDF экранированными.
    """
    reg, bold = _register_fonts()
    doc = SimpleDocTemplate(
        out_path, pagesize=landscape(A4),
        leftMargin=10 * mm, rightMargin=10 * mm,
        topMargin=10 * mm, bottomMargin=12 * mm,
        title="Результат SQL-запроса")
    title, head, cell, cell_b = _styles()

    info = [
        ("Подключение", conn_label or "—"),
        ("SQL", " ".join(str(sql or "").split())[:1200] or "—"),
        ("Строк", str(res.get("row_count")
                      or len(res.get("rows") or []))),
        ("Выполнено", f"{res.get('duration_ms') or 0} мс, "
                      f"{time.strftime('%d.%m.%Y %H:%M:%S')}"),
    ]
    if res.get("warning"):
        info.append(("Внимание", str(res["warning"])))
    story = _header_block(head, "Результат SQL-запроса", info)

    cols = [str(c) for c in (res.get("columns") or [])]
    rows = res.get("rows") or []
    if rows and not cols:
        # колонки не пришли от сервера — нумеруем сами
        cols = [f"col{i + 1}" for i in range(len(rows[0]))]
    if cols:
        n = len(cols)
        fs = 8 if n <= 10 else (7 if n <= 16 else 6)
        cell_s = ParagraphStyle("QCell", parent=cell,
                                fontSize=fs, leading=fs + 1.5)
        cell_b_s = ParagraphStyle("QCellB", parent=cell_b,
                                  fontSize=fs, leading=fs + 1.5)
        col_w = max(doc.width / n, 12 * mm)
        data = [[Paragraph(f"<b>{_esc(c)}</b>", cell_b_s) for c in cols]]
        for row in rows:
            vals = list(row) + [""] * (n - len(row)) if len(row) < n else list(row)
            data.append([Paragraph(_esc(_pdf_cell(v)), cell_s) for v in vals])
        t = Table(data, repeatRows=1, colWidths=[col_w] * n)
        t.setStyle(_table_style(len(data)))
        story += [t, Spacer(1, 4 * mm)]
    else:
        story.append(Paragraph("Запрос не вернул строк.", cell))
    story += [Spacer(1, 2 * mm), _footer_note(cell)]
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
