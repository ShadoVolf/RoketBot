"""Графики и гистограммы по данным SQL-запросов (SQL-режим).

Три вида картинок из результата SELECT (matplotlib Agg, PNG во временном
файле, отправка файлом в чат):

  * line  — линейный график: X — первая числовая колонка, Y — остальные
    числовые колонки (до SQLWEB_CHART_MAX_SERIES серий);
  * hist  — гистограмма: одна числовая колонка (первые две, если X и Y
    обе числовые и пользователь не указал);
  * density — плотность распределения: гистограмма выборки + гауссово KDE
    (как pdf_render.density_chart_png у статистики измерений).

Данные — уже полученный результат Sql-web-client (res['columns'],
res['rows']); модуль никуда не ходит по сети.
"""
from __future__ import annotations

import logging
import os
import tempfile
from typing import Optional

from config import SETTINGS

log = logging.getLogger(__name__)

MAX_SERIES = 6          # линий на одном графике
MAX_POINTS = 20000      # точек на серию (защита от огромных выборок)
MIN_DENSITY_VALUES = 5  # меньше — плотность не строится


def _to_float(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return float(v)
        s = str(v).strip().replace(",", ".")
        return float(s) if s else None
    except (TypeError, ValueError):
        return None


def _numeric_columns(res: dict) -> list[str]:
    """Имена колонок, где достаточно числовых значений (>= 80% непустых)."""
    cols = [str(c) for c in (res.get("columns") or [])]
    rows = res.get("rows") or []
    if not cols or not rows:
        return []
    out = []
    for idx, col in enumerate(cols):
        vals = [_to_float(r[idx]) if idx < len(r) else None for r in rows]
        good = sum(1 for v in vals if v is not None)
        if good >= max(3, int(len(rows) * 0.8)):
            out.append(col)
    return out


def _series_values(res: dict, col: str) -> list[float]:
    cols = [str(c) for c in (res.get("columns") or [])]
    if col not in cols:
        return []
    idx = cols.index(col)
    out = []
    for r in (res.get("rows") or [])[:MAX_POINTS]:
        v = _to_float(r[idx]) if idx < len(r) else None
        if v is not None:
            out.append(v)
    return out


def _png_path(prefix: str) -> str:
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".png")
    os.close(fd)
    return path


def _table_hint(res: dict) -> str:
    return f"{int(res.get('row_count') or len(res.get('rows') or []))} строк"


def _pick_columns(res: dict, x: str, y: str, numeric: list[str],
                  what: str) -> tuple[Optional[str], list[str], str]:
    """Выбор X/Y колонок: пользовательские (если числовые) или автоматом.

    Возвращает (x_col, y_cols, ошибка). Для hist/density y_cols — одна
    колонка.
    """
    cols = [str(c) for c in (res.get("columns") or [])]
    low_cols = {c.lower(): c for c in cols}
    y_real = low_cols.get((y or "").strip().lower()) if y else None
    if y and not y_real:
        return None, [], f"Колонки «{y}» нет в результате ({', '.join(cols)})."
    x_real = low_cols.get((x or "").strip().lower()) if x else None
    if x and not x_real:
        return None, [], f"Колонки «{x}» нет в результате ({', '.join(cols)})."
    if what == "line":
        if not numeric:
            return None, [], ("Нет числовых колонок — график не построить. "
                              f"Колонки: {', '.join(cols)}.")
        xc = x_real if x_real in numeric else (
            numeric[0] if len(numeric) > 1 else None)
        ys = [y_real] if y_real and y_real in numeric else None
        if ys is None:
            ys = [c for c in numeric if c != xc][:MAX_SERIES]
        if not ys:
            # единственная числовая колонка — рисуем её по номеру строки
            if xc is not None:
                return xc, numeric[:1], ""
            return None, [], "Нужно хотя бы две числовые колонки."
        return xc, ys, ""
    # hist / density: одна числовая колонка
    if not numeric:
        return None, [], ("Нет числовых колонок — гистограмма не построится. "
                          f"Колонки: {', '.join(cols)}.")
    yc = y_real if y_real in numeric else (
        numeric[1] if (x_real in numeric and len(numeric) > 1) else numeric[0])
    return None, [yc], ""


def _axes_labels(x_col: Optional[str], y_cols: list[str], title: str):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(10, 6), dpi=150)
    ax.grid(True, alpha=0.3)
    ax.set_title(title)
    ax.set_ylabel(", ".join(y_cols) if len(y_cols) <= 2 else y_cols[0])
    if x_col:
        ax.set_xlabel(x_col)
    return fig, ax


def _legend(ax) -> None:
    handles, labels = ax.get_legend_handles_labels()
    if handles:
        ax.legend(fontsize=8, loc="best")


def line_chart(res: dict, title: str, x: str = "", y: str = "",
               table: str = "", bins: int = 0) -> dict:
    """Линейный график по числовым колонкам результата SELECT.

    bins не используется (для совместимого вызова через build()).
    """
    numeric = _numeric_columns(res)
    x_col, y_cols, err = _pick_columns(res, x, y, numeric, "line")
    if err:
        return {"error": err}
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(10, 6), dpi=150)
    ax.grid(True, alpha=0.3)
    ax.set_title(title)
    ax.set_ylabel(", ".join(y_cols[:3]) + ("…" if len(y_cols) > 3 else ""))
    xs = None
    if x_col:
        xs = _series_values(res, x_col)
        ax.set_xlabel(x_col)
    n_pts = None
    for i, col in enumerate(y_cols):
        ys = _series_values(res, col)
        if not ys:
            continue
        if xs is None:
            ax.plot(range(1, len(ys) + 1), ys, linewidth=1.4, marker=".",
                    markersize=4, label=col)
            n_pts = len(ys)
        else:
            n = min(len(xs), len(ys))
            ax.plot(xs[:n], ys[:n], linewidth=1.4, marker=".", markersize=4,
                    label=col)
            n_pts = n
    _legend(ax)
    fig.tight_layout()
    path = _png_path("rcbot_sql_line_")
    fig.savefig(path)
    plt.close(fig)
    caption = (f"График: {', '.join(y_cols)}"
               + (f" от {x_col}" if x_col else " по номеру строки")
               + (f" | таблица {table}" if table else "")
               + f" | {n_pts or 0} точек")
    return {"png": path, "caption": caption, "x": x_col, "y": y_cols}


def hist_chart(res: dict, title: str, x: str = "", y: str = "",
               table: str = "", bins: int = 0) -> dict:
    """Гистограмма одной числовой колонки."""
    numeric = _numeric_columns(res)
    _, y_cols, err = _pick_columns(res, x, y, numeric, "hist")
    if err:
        return {"error": err}
    col = y_cols[0]
    values = _series_values(res, col)
    if len(values) < 2:
        return {"error": f"В колонке «{col}» меньше двух числовых значений."}
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    nbins = bins or max(10, min(40, int(np.ceil(np.sqrt(len(values))))))
    fig, ax = plt.subplots(figsize=(9, 6), dpi=150)
    ax.hist(values, bins=nbins, color="tab:blue", edgecolor="white",
            alpha=0.85)
    ax.grid(True, alpha=0.3)
    ax.set_title(title)
    ax.set_xlabel(col)
    ax.set_ylabel("Частота")
    fig.tight_layout()
    path = _png_path("rcbot_sql_hist_")
    fig.savefig(path)
    plt.close(fig)
    caption = (f"Гистограмма {col}"
               + (f" | таблица {table}" if table else "")
               + f" | N={len(values)}, диапазон "
                 f"{min(values):g}..{max(values):g}, корзин {nbins}")
    return {"png": path, "caption": caption, "y": col}


def density_chart(res: dict, title: str, x: str = "", y: str = "",
                  table: str = "", bins: int = 0) -> dict:
    """Плотность распределения: гистограмма выборки + гауссово KDE.

    bins не используется (число корзин подбирается автоматически).
    """
    numeric = _numeric_columns(res)
    _, y_cols, err = _pick_columns(res, x, y, numeric, "density")
    if err:
        return {"error": err}
    col = y_cols[0]
    values = _series_values(res, col)
    if len(values) < MIN_DENSITY_VALUES:
        return {"error": (f"В колонке «{col}» меньше {MIN_DENSITY_VALUES} "
                          "числовых значений — плотность не строится.")}
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    arr = np.asarray(values, dtype=float)
    sd = float(np.std(arr, ddof=1)) if arr.size > 1 else 0.0
    span = float(arr.max() - arr.min()) or (sd or 1.0)
    lo, hi = float(arr.min()) - 0.1 * span, float(arr.max()) + 0.1 * span
    grid = np.linspace(lo, hi, 300)
    dens = None
    h = 1.06 * sd * arr.size ** (-1 / 5) if sd > 0 else 0.0
    if h > 0:
        dens = np.exp(-0.5 * ((grid[:, None] - arr[None, :]) / h) ** 2) \
            .sum(axis=1) / (arr.size * h * np.sqrt(2 * np.pi))

    fig, ax = plt.subplots(figsize=(9, 6), dpi=150)
    bins = max(10, min(40, int(np.ceil(np.sqrt(arr.size)))))
    ax.hist(arr, bins=bins, density=True, alpha=0.55, color="tab:blue",
            edgecolor="white", label="выборка")
    if dens is not None:
        ax.plot(grid, dens, color="tab:red", linewidth=1.8,
                label="плотность (KDE)")
    ax.grid(True, alpha=0.3)
    ax.set_title(title)
    ax.set_xlabel(col)
    ax.set_ylabel("Плотность")
    _legend(ax)
    fig.tight_layout()
    path = _png_path("rcbot_sql_density_")
    fig.savefig(path)
    plt.close(fig)
    caption = (f"Плотность распределения {col}"
               + (f" | таблица {table}" if table else "")
               + f" | N={len(values)}, среднее {float(arr.mean()):.6g}, "
                 f"СКО {sd:.6g}")
    return {"png": path, "caption": caption, "y": col}


KINDS = {
    "line": ("график", line_chart),
    "hist": ("гистограмма", hist_chart),
    "density": ("плотность", density_chart),
}


def build(kind: str, res: dict, title: str, x: str = "", y: str = "",
          table: str = "", bins: int = 0) -> dict:
    """Точка входа: kind из команды -> картинка. {'png','caption'} или
    {'error'}."""
    item = KINDS.get(kind)
    if not item:
        return {"error": f"Неизвестный вид графика «{kind}»: "
                + ", ".join(f"{k} ({n})" for k, n in KINDS.items()) + "."}
    try:
        return item[1](res, title, x=x, y=y, table=table, bins=bins)
    except Exception as e:                          # noqa: BLE001
        log.exception("Не удалось построить %s", kind)
        return {"error": f"Не удалось построить {item[0]}: "
                f"{type(e).__name__}: {e}"}
