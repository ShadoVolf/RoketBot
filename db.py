"""Доступ к производственной MySQL-БД через SQLAlchemy.

Схема данных DashBoard_New (см. README):
  specification, spc_map_table, psidata, psidata_map_table,
  psi_measure_protokol_id, psi_protokol_archive.

Все функции не бросают исключений наружу при недоступной БД — возвращают
{'error': ...}, чтобы бот всегда отвечал в чат понятным текстом.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from config import SETTINGS

log = logging.getLogger(__name__)

_engine: Optional[Engine] = None
_engine_failed = False


def get_engine() -> Optional[Engine]:
    """Ленивое создание движка; None, если БД не сконфигурирована."""
    global _engine, _engine_failed
    if _engine is not None:
        return _engine
    if _engine_failed or not SETTINGS.db_url:
        return None
    try:
        _engine = create_engine(
            SETTINGS.db_url,
            pool_pre_ping=True,
            pool_recycle=3600,
            future=True,
        )
        with _engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        log.info("БД подключена")
    except Exception as e:
        _engine_failed = True
        log.error("Не удалось подключиться к БД: %s", e)
        return None
    return _engine


def db_available() -> bool:
    return get_engine() is not None


def fetchall(sql: str, params: Optional[dict] = None) -> list[dict]:
    engine = get_engine()
    if engine is None:
        raise ConnectionError("БД недоступна (проверьте DB_URL)")
    with engine.connect() as conn:
        result = conn.execute(text(sql), params or {})
        return [dict(row) for row in result.mappings()]


def fetchone(sql: str, params: Optional[dict] = None) -> Optional[dict]:
    rows = fetchall(sql + " LIMIT 1" if "limit" not in sql.lower() else sql, params)
    return rows[0] if rows else None


def db_error(e: Exception) -> dict:
    """Стандартный ответ-ошибка для сервисов."""
    log.warning("DB: %s", e)
    return {"error": f"Ошибка БД: {e}"}


def to_num(value: Any) -> Optional[float]:
    """Значение БД -> float или None ('', 'no', мусор -> None)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", ".")
    if not s or s.lower() == "no":
        return None
    try:
        return float(s)
    except ValueError:
        return None
