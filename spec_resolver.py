"""Разрешение имени спецификации по свободному вводу.

Логика повторяет Assistant/archive_tools.resolve_spec_name из DashBoard_New:
  * нормализация похожих букв (Р/R/P, К/K, М/M, запятая/точка, тире);
  * сопоставление по наборам «ключей» (токенов) имени;
  * точное совпадение -> подстрока -> список кандидатов.

Отдельно важен случай «рк507-98.415м-220» (кириллица, запятая вместо точки)
против «RK507-98.415M-220» в БД.

Режим auto_pick:
  * True  — прежнее поведение: при частичном совпадении единственный
    «ближайший» вариант выбирается автоматически (неинтерактивные вызовы,
    например ТЧХ по данным psidata);
  * False — любое неоднозначное совпадение (часть имени вроде «РК411»,
    несколько похожих имён) возвращает список кандидатов: оператору в чат
    выводится нумерованный выбор «1. | 2. | 3. …» (handlers._consume_pending).
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

# Похожие буквы: пользователь с клавиатуры набирает и кириллицу, и латиницу.
_TRANSLIT = str.maketrans({
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H",
    "О": "O", "Р": "P", "С": "C", "Т": "T", "У": "Y", "Х": "X",
    "а": "a", "в": "b", "е": "e", "к": "k", "м": "m", "н": "h",
    "о": "o", "р": "p", "с": "c", "т": "t", "у": "y", "х": "x",
    "ё": "e", "Ё": "E",
})
# Все разделители кода спецификации эквивалентны: . / , - – — _
_CANON = str.maketrans({
    ",": "-", ".": "-", "/": "-", "\\": "-", "_": "-",
    "–": "-", "—": "-",
})


# Максимум кандидатов в подсказке-«вариантах» сообщения об ошибке
_MAX_CANDIDATES = 20
# Максимум строк нумерованного выбора для оператора (auto_pick=False)
_MAX_CANDIDATES_CHOICE = 50


def _clean(s: str) -> str:
    s = (s or "").strip().lower().replace("ё", "е")
    s = s.translate(_CANON)
    return re.sub(r"\s+", "", s)


def _keys(name: str) -> set[str]:
    """Набор ключей имени: как набрано + полная транслитерация."""
    base = _clean(name)
    if not base:
        return set()
    return {base, base.translate(_TRANSLIT)}


def resolve_spec_name(query: str | None, all_names: Iterable[str],
                      auto_pick: bool = True) -> dict:
    """Найти каноническое имя спецификации.

    auto_pick=True: при нескольких «близких» частичных совпадениях
    автоматически выбирается единственный ближайший вариант (старое
    поведение для неинтерактивных вызовов).
    auto_pick=False: неоднозначность всегда отдаётся оператору — возвращается
    полный список кандидатов для нумерованного выбора в чате.

    Возвращает:
      {'spc': str, 'matched': 'exact'|'partial'}          — однозначно
      {'spc': None, 'candidates': [...], 'error': str,    — нет/неоднозначно
       'total': int, 'truncated': bool}
    """
    q = (query or "").strip()
    if not q:
        return {"spc": None, "candidates": [], "error": "Спецификация не указана"}

    q_keys = _keys(q)
    if not q_keys:
        return {"spc": None, "candidates": [], "error": f"Пустой ключ для {q!r}"}

    names = [n.strip() for n in all_names if n and str(n).strip()]
    if not names:
        return {"spc": q, "candidates": [], "note": "Справочник спецификаций пуст, используем как есть"}

    cap = _MAX_CANDIDATES if auto_pick else _MAX_CANDIDATES_CHOICE

    def nkeys(n: str) -> set[str]:
        return _keys(n)

    # 1) точное совпадение: пересечение наборов ключей
    exact = [n for n in names if nkeys(n) & q_keys]
    if len(exact) == 1:
        return {"spc": exact[0], "matched": "exact", "query": q}
    if len(exact) > 1:
        for n in exact:
            if n.casefold() == q.casefold():
                return {"spc": n, "matched": "exact", "query": q}
        return {
            "spc": None,
            "candidates": exact[:cap],
            "total": len(exact),
            "truncated": len(exact) > cap,
            "error": f"Несколько спецификаций совпадают с {q!r}",
            "hint": "Уточните имя или укажите номер из списка",
        }

    # 2) подстрока по любому ключу
    partial = []
    for n in names:
        nk = nkeys(n)
        if any(qk in item or item in qk for qk in q_keys for item in nk):
            partial.append(n)
    partial.sort(
        key=lambda n: min(abs(len(a) - len(b)) for a in nkeys(n) for b in q_keys))

    if len(partial) == 1:
        return {"spc": partial[0], "matched": "partial", "query": q}
    if len(partial) > 1:
        if not auto_pick:
            # Неоднозначно (например «РК411» — модель с десятками спецификаций):
            # никаких автоподстановок, оператор сам выбирает номер из списка.
            return {
                "spc": None,
                "candidates": partial[:cap],
                "total": len(partial),
                "truncated": len(partial) > cap,
                "error": f"Несколько спецификаций похожи на {q!r}",
                "hint": "Укажите номер спецификации из списка или «отмена»",
            }
        best = partial[0]
        best_dist = min(abs(len(a) - len(b)) for a in nkeys(best) for b in q_keys)
        close = [
            n for n in partial
            if min(abs(len(a) - len(b)) for a in nkeys(n) for b in q_keys)
            <= best_dist + 1
        ]
        if len(close) == 1:
            return {"spc": close[0], "matched": "partial", "query": q}
        return {
            "spc": None,
            "candidates": partial[:cap],
            "total": len(partial),
            "truncated": len(partial) > cap,
            "error": f"Несколько спецификаций похожи на {q!r}",
            "hint": "Уточните: " + ", ".join(partial[:8]),
        }

    return {
        "spc": None,
        "candidates": [],
        "error": f"Спецификация {q!r} не найдена",
        "hint": "Проверьте буквы (Р/R/P, К/K, М/M) и точку/запятую в номере",
    }


# Код спецификации вида РК507-98.415М-220 (как в Assistant/spec_parser.py).
# Разделители взаимозаменяемы: - / . , – —
# Дробная часть частоты необязательна (РК450-10М-145-5, РК469-56М);
# у модели и частоты бывают буквенные суффиксы (РК546Н-100М, РК386МД, РК449а);
# хвостовых групп может быть несколько, в т.ч. с буквами
# (РК505-100М-162-1, РК469-100М-SC/5, РК450-10М-144-1SWCA1, РК450-16М-Кровен).
SPEC_CODE_RE = re.compile(
    r"(?<![A-Za-zА-Яа-я0-9])"
    r"([A-Za-zА-Яа-я]{1,4}\d{2,4}[A-Za-zА-Яа-я]{0,2}"
    r"(?:[-–—./,][0-9A-Za-zА-Яа-я]{1,8}){1,6})"
    r"(?![A-Za-zА-Яа-я0-9])"
)

# Модель без частоты («РК450», «РК546Н») — поиск по типу (NameR)
SPEC_MODEL_RE = re.compile(
    r"[A-Za-zА-Яа-я]{1,4}\d{2,4}[A-Za-zА-Яа-я]{0,2}")


def extract_spec_code(text: str) -> Optional[str]:
    """Вытащить из текста код спецификации (первый найденный)."""
    m = SPEC_CODE_RE.search(text or "")
    return m.group(1) if m else None
