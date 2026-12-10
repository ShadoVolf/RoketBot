"""Журнал ошибок и телеметрия активности для веб-консоли RocketBot.

Таблицы (создаются автоматически):
  bot_error_logs        — структурированный журнал ошибок веб-консоли и бота;
  bot_engagement_events — метрики пользовательских команд (intent, отклик, LLM).

Хранилище: основная MySQL-БД (через engine из db.py); если она недоступна или
не сконфигурирована — локальная SQLite (data/rocketbot_telemetry.db), чтобы
консоль работала в любых условиях. Обе СУБД работают через SQLAlchemy text(),
поэтому код записи/чтения единый, кроме пары диалект-специфичных фрагментов.
"""
from __future__ import annotations

import logging
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

import db
from config import BASE_DIR, SETTINGS

log = logging.getLogger(__name__)

# Хук веб-консоли: вызывается после каждой вставки записи об ошибке,
# чтобы разослать событие «error:new» по WebSocket.
on_error_record: Optional[Callable[[dict], None]] = None

_LEVELS = ("warning", "error", "critical")

_MYSQL_DDL = (
    """CREATE TABLE IF NOT EXISTS bot_error_logs (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        level VARCHAR(16) NOT NULL DEFAULT 'error',
        source VARCHAR(64) NOT NULL DEFAULT 'rocketbot',
        error_type VARCHAR(128) NOT NULL DEFAULT 'Error',
        message TEXT NOT NULL,
        stack_trace TEXT NULL,
        username VARCHAR(128) NULL,
        room_id VARCHAR(128) NULL,
        command TEXT NULL,
        resolved TINYINT(1) NOT NULL DEFAULT 0,
        resolved_at DATETIME NULL,
        resolution_note TEXT NULL,
        INDEX idx_bot_err (created_at), INDEX idx_bot_err_lvl (level),
        INDEX idx_bot_err_res (resolved)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS bot_engagement_events (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        username VARCHAR(128) NOT NULL,
        room_id VARCHAR(128) NULL,
        intent VARCHAR(64) NOT NULL,
        command_text TEXT NULL,
        response_ms INT NOT NULL DEFAULT 0,
        success TINYINT(1) NOT NULL DEFAULT 1,
        used_llm TINYINT(1) NOT NULL DEFAULT 0,
        INDEX idx_bot_eng (created_at), INDEX idx_bot_eng_u (username),
        INDEX idx_bot_eng_i (intent)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
)

_SQLITE_DDL = (
    """CREATE TABLE IF NOT EXISTS bot_error_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        level TEXT NOT NULL DEFAULT 'error',
        source TEXT NOT NULL DEFAULT 'rocketbot',
        error_type TEXT NOT NULL DEFAULT 'Error',
        message TEXT NOT NULL,
        stack_trace TEXT, username TEXT, room_id TEXT, command TEXT,
        resolved INTEGER NOT NULL DEFAULT 0,
        resolved_at TEXT, resolution_note TEXT)""",
    """CREATE TABLE IF NOT EXISTS bot_engagement_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        username TEXT NOT NULL, room_id TEXT, intent TEXT NOT NULL,
        command_text TEXT, response_ms INTEGER NOT NULL DEFAULT 0,
        success INTEGER NOT NULL DEFAULT 1,
        used_llm INTEGER NOT NULL DEFAULT 0)""",
)

_sqlite_engine: Optional[Engine] = None
_mysql_ready = False


def _sqlite_path() -> Path:
    return Path(SETTINGS.telemetry_db_path
                or str(BASE_DIR / "data" / "rocketbot_telemetry.db"))


def _get_sqlite_engine() -> Optional[Engine]:
    """Ленивый SQLite-движок фолбэка с созданием схемы."""
    global _sqlite_engine
    if _sqlite_engine is not None:
        return _sqlite_engine
    try:
        path = _sqlite_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(f"sqlite:///{path}", future=True)
        with engine.begin() as conn:
            for ddl in _SQLITE_DDL:
                conn.execute(text(ddl))
        _sqlite_engine = engine
        return engine
    except Exception as e:  # noqa: BLE001
        log.warning("SQLite fallback недоступен: %s", e)
        return None


def _active_engine() -> Optional[tuple[Engine, str]]:
    """(engine, 'mysql'|'sqlite') либо None — если нет ни MySQL, ни SQLite."""
    global _mysql_ready
    engine = db.get_engine()
    if engine is not None:
        if not _mysql_ready:
            try:
                with engine.begin() as conn:
                    for ddl in _MYSQL_DDL:
                        conn.execute(text(ddl))
                _mysql_ready = True
            except Exception as e:  # noqa: BLE001
                log.warning("Таблицы телеметрии MySQL недоступны: %s", e)
                if _get_sqlite_engine() is not None:
                    return _sqlite_engine, "sqlite"
                return None
        return engine, "mysql"
    sqlite_engine = _get_sqlite_engine()
    if sqlite_engine is not None:
        return sqlite_engine, "sqlite"
    return None


def _last_id(conn, driver: str) -> int:
    if driver == "mysql":
        return int(conn.execute(text("SELECT LAST_INSERT_ID()")).scalar() or 0)
    return int(conn.execute(text("SELECT last_insert_rowid()")).scalar() or 0)


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    return str(value)


def _record(row: Any) -> dict:
    def g(key: str) -> Any:
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return None

    level = str(g("level") or "error")
    return {
        "id": int(g("id") or 0),
        "created_at": _iso(g("created_at")) or "",
        "level": level if level in _LEVELS else "error",
        "source": str(g("source") or "rocketbot"),
        "error_type": str(g("error_type") or "Error"),
        "message": str(g("message") or ""),
        "stack_trace": g("stack_trace") or None,
        "username": g("username") or None,
        "room_id": g("room_id") or None,
        "command": g("command") or None,
        "resolved": bool(int(g("resolved") or 0)),
        "resolved_at": _iso(g("resolved_at")),
        "resolution_note": g("resolution_note") or None,
    }


def _notify(rec: dict) -> None:
    if on_error_record is not None:
        try:
            on_error_record(rec)
        except Exception:                                # noqa: BLE001
            pass


# ------------------------------------------------------------------ запись
def ensure_tables() -> None:
    """Инициализировать схему в доступной БД (вызывается при старте бота)."""
    _active_engine()


def insert_error_log(
    message: str,
    *,
    level: str = "error",
    source: str = "rocketbot",
    error_type: str = "Error",
    exc: Optional[BaseException] = None,
    stack_trace: Optional[str] = None,
    username: Optional[str] = None,
    room_id: Optional[str] = None,
    command: Optional[str] = None,
) -> Optional[dict]:
    """Добавить запись в bot_error_logs; возвращает её же (dict) или None."""
    active = _active_engine()
    if active is None:
        return None
    engine, driver = active
    trace = stack_trace
    if trace is None and exc is not None:
        trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    err_name = (error_type
                or (type(exc).__name__ if exc is not None else "Error")
                or "Error")
    params = {
        "level": level if level in _LEVELS else "error",
        "source": (source or "rocketbot")[:64],
        "error_type": err_name[:128],
        "message": str(message or "Error")[:4000],
        "stack_trace": trace,
        "username": (username[:128] if username else None),
        "room_id": (room_id[:128] if room_id else None),
        "command": (command[:1000] if command else None),
    }
    try:
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO bot_error_logs (level, source, error_type, "
                     "message, stack_trace, username, room_id, command) "
                     "VALUES (:level, :source, :error_type, :message, "
                     ":stack_trace, :username, :room_id, :command)"),
                params)
            new_id = _last_id(conn, driver)
            row = conn.execute(
                text("SELECT * FROM bot_error_logs WHERE id = :id"),
                {"id": new_id}).mappings().first()
        rec = _record(row)
        _notify(rec)
        return rec
    except Exception as e:  # noqa: BLE001
        log.warning("Запись в bot_error_logs не удалась: %s", e)
        return None


def log_error(
    message: str,
    *,
    level: str = "error",
    source: str = "rocketbot",
    error_type: str = "Error",
    exc: Optional[BaseException] = None,
    stack_trace: Optional[str] = None,
    username: Optional[str] = None,
    room_id: Optional[str] = None,
    command: Optional[str] = None,
) -> Optional[dict]:
    """Обёртка insert_error_log без исключений (безопасна в любом месте бота)."""
    try:
        return insert_error_log(
            message, level=level, source=source, error_type=error_type,
            exc=exc, stack_trace=stack_trace, username=username,
            room_id=room_id, command=command)
    except Exception as e:  # noqa: BLE001
        log.warning("log_error: %s", e)
        return None


def log_engagement(
    username: str,
    intent: str,
    *,
    room_id: Optional[str] = None,
    command_text: Optional[str] = None,
    response_ms: int = 0,
    success: bool = True,
    used_llm: bool = False,
) -> None:
    """Записать пользовательскую команду в bot_engagement_events (не бросает)."""
    active = _active_engine()
    if active is None:
        return
    engine, _ = active
    params = {
        "username": (username or "unknown")[:128],
        "room_id": (room_id[:128] if room_id else None),
        "intent": (intent or "unknown")[:64],
        "command_text": (command_text[:1000] if command_text else None),
        "response_ms": max(0, int(response_ms or 0)),
        "success": 1 if success else 0,
        "used_llm": 1 if used_llm else 0,
    }
    try:
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO bot_engagement_events (username, room_id, "
                     "intent, command_text, response_ms, success, used_llm) "
                     "VALUES (:username, :room_id, :intent, :command_text, "
                     ":response_ms, :success, :used_llm)"),
                params)
    except Exception as e:  # noqa: BLE001
        log.warning("log_engagement: %s", e)


# ------------------------------------------------------------------ чтение
def get_db_status() -> dict:
    """Статус хранилища телеметрии: драйвер, задержка, счётчики."""
    started = time.monotonic()
    active = _active_engine()
    if active is None:
        return {"driver": "none", "connected": False, "target": "—",
                "latencyMs": 0, "errorLogsCount": 0, "engagementCount": 0,
                "error": "БД недоступна (MySQL и SQLite-фолбэк)"}
    engine, driver = active
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            errors = conn.execute(
                text("SELECT COUNT(*) FROM bot_error_logs")).scalar()
            events = conn.execute(
                text("SELECT COUNT(*) FROM bot_engagement_events")).scalar()
        target = (SETTINGS.db_url.split("@")[-1].split("?")[0]
                  if driver == "mysql" else str(_sqlite_path()))
        return {
            "driver": driver,
            "connected": True,
            "target": target,
            "latencyMs": int((time.monotonic() - started) * 1000),
            "errorLogsCount": int(errors or 0),
            "engagementCount": int(events or 0),
        }
    except Exception as e:  # noqa: BLE001
        return {"driver": driver, "connected": False, "target": "—",
                "latencyMs": int((time.monotonic() - started) * 1000),
                "errorLogsCount": 0, "engagementCount": 0, "error": str(e)}


_SUMMARY_SQL = (
    "SELECT COUNT(*) AS total, "
    "SUM(CASE WHEN resolved = 0 THEN 1 ELSE 0 END) AS unresolved, "
    "SUM(CASE WHEN level = 'critical' AND resolved = 0 THEN 1 ELSE 0 END) AS critical, "
    "SUM(CASE WHEN level = 'error' AND resolved = 0 THEN 1 ELSE 0 END) AS error, "
    "SUM(CASE WHEN level = 'warning' AND resolved = 0 THEN 1 ELSE 0 END) AS warning "
    "FROM bot_error_logs")


def list_error_logs(
    level: Optional[str] = None,
    resolved: Optional[bool] = None,
    search: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """Выборка журнала ошибок с фильтрами + сводка по уровням."""
    limit = max(1, min(200, int(limit or 50)))
    offset = max(0, int(offset or 0))
    active = _active_engine()
    if active is None:
        return {"items": [], "total": 0,
                "summary": {"total": 0, "unresolved": 0, "critical": 0,
                            "error": 0, "warning": 0}}
    engine, _ = active
    conds, params = [], {"limit": limit, "offset": offset}
    if level in _LEVELS:
        conds.append("level = :level")
        params["level"] = level
    if resolved is not None:
        conds.append("resolved = :resolved")
        params["resolved"] = 1 if resolved else 0
    if search and search.strip():
        conds.append("(message LIKE :like OR error_type LIKE :like "
                     "OR source LIKE :like OR COALESCE(username,'') LIKE :like "
                     "OR COALESCE(command,'') LIKE :like)")
        params["like"] = f"%{search.strip()}%"
    where = f"WHERE {' AND '.join(conds)}" if conds else ""
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(f"SELECT * FROM bot_error_logs {where} "
                     "ORDER BY id DESC LIMIT :limit OFFSET :offset"),
                params).mappings().all()
            total = conn.execute(
                text(f"SELECT COUNT(*) FROM bot_error_logs {where}"),
                params).scalar()
            summary = conn.execute(
                text(_SUMMARY_SQL)).mappings().first()
        return {"items": [_record(r) for r in rows], "total": int(total or 0),
                "summary": {k: int(summary[k] or 0) for k in
                            ("total", "unresolved", "critical", "error",
                             "warning")}}
    except Exception as e:  # noqa: BLE001
        log.warning("list_error_logs: %s", e)
        return {"items": [], "total": 0,
                "summary": {"total": 0, "unresolved": 0, "critical": 0,
                            "error": 0, "warning": 0}}


def resolve_error_log(err_id: int, resolved: bool = True,
                      note: Optional[str] = None) -> Optional[dict]:
    """Отметить ошибку решённой/нерешённой; возвращает обновлённую запись."""
    active = _active_engine()
    if active is None:
        return None
    engine, driver = active
    res_int = 1 if resolved else 0
    params = {"id": int(err_id), "resolved": res_int,
              "note": str(note)[:1000] if note is not None else None}
    resolved_at = ("CURRENT_TIMESTAMP" if driver == "mysql"
                   else "datetime('now')")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(f"UPDATE bot_error_logs SET resolved = :resolved, "
                     f"resolved_at = CASE WHEN :resolved = 1 THEN {resolved_at} "
                     f"ELSE NULL END, "
                     f"resolution_note = COALESCE(:note, resolution_note) "
                     f"WHERE id = :id"),
                params)
            row = conn.execute(
                text("SELECT * FROM bot_error_logs WHERE id = :id"),
                {"id": int(err_id)}).mappings().first()
        return _record(row) if row else None
    except Exception as e:  # noqa: BLE001
        log.warning("resolve_error_log: %s", e)
        return None


def delete_error_log(err_id: int) -> bool:
    active = _active_engine()
    if active is None:
        return False
    try:
        with active[0].begin() as conn:
            res = conn.execute(
                text("DELETE FROM bot_error_logs WHERE id = :id"),
                {"id": int(err_id)})
            return bool(res.rowcount)
    except Exception as e:  # noqa: BLE001
        log.warning("delete_error_log: %s", e)
        return False


def clear_resolved_error_logs() -> int:
    active = _active_engine()
    if active is None:
        return 0
    try:
        with active[0].begin() as conn:
            res = conn.execute(
                text("DELETE FROM bot_error_logs WHERE resolved = 1"))
            return int(res.rowcount or 0)
    except Exception as e:  # noqa: BLE001
        log.warning("clear_resolved: %s", e)
        return 0


def get_engagement_metrics() -> dict:
    """Агрегаты активности: итоги, интенты, пользователи, 24 ч, последние."""
    empty = {"totalRequests": 0, "uniqueUsers": 0, "successRate": 0.0,
             "avgResponseMs": 0, "llmSharePercent": 0.0,
             "intentBreakdown": [], "topUsers": [], "hourlyTimeline": [],
             "recentEvents": []}
    active = _active_engine()
    if active is None:
        return empty
    engine, driver = active
    hour_expr = ("DATE_FORMAT(created_at, '%H:00')" if driver == "mysql"
                 else "strftime('%H:00', created_at)")
    day_group = ("DATE_FORMAT(created_at, '%Y-%m-%d %H:00')"
                 if driver == "mysql" else "strftime('%Y-%m-%d %H:00', created_at)")
    since = ("DATE_SUB(NOW(), INTERVAL 24 HOUR)" if driver == "mysql"
             else "datetime('now', '-24 hours')")
    try:
        with engine.connect() as conn:
            agg = conn.execute(text(
                "SELECT COUNT(*) AS totalRequests, "
                "COUNT(DISTINCT username) AS uniqueUsers, "
                "COALESCE(AVG(CASE WHEN success = 1 THEN 100.0 ELSE 0.0 END),0) "
                "AS successRate, COALESCE(AVG(response_ms),0) AS avgResponseMs, "
                "COALESCE(AVG(CASE WHEN used_llm = 1 THEN 100.0 ELSE 0.0 END),0) "
                "AS llmSharePercent FROM bot_engagement_events"
            )).mappings().first()
            intents = conn.execute(text(
                "SELECT intent, COUNT(*) AS cnt, ROUND(AVG(response_ms)) AS avgMs, "
                "SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) AS failures "
                "FROM bot_engagement_events GROUP BY intent "
                "ORDER BY cnt DESC LIMIT 10")).mappings().all()
            users = conn.execute(text(
                "SELECT username, COUNT(*) AS cnt, ROUND(AVG(response_ms)) AS avgMs, "
                "ROUND(AVG(CASE WHEN success = 1 THEN 100.0 ELSE 0.0 END),1) AS successRate, "
                "MAX(created_at) AS lastSeen FROM bot_engagement_events "
                "GROUP BY username ORDER BY cnt DESC LIMIT 10")).mappings().all()
            timeline = conn.execute(text(
                f"SELECT {hour_expr} AS hour, COUNT(*) AS requests, "
                f"SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) AS failures, "
                f"ROUND(AVG(response_ms)) AS avgMs FROM bot_engagement_events "
                f"WHERE created_at >= {since} GROUP BY {day_group}, {hour_expr} "
                f"ORDER BY MIN(created_at) ASC")).mappings().all()
            recent = conn.execute(text(
                "SELECT id, created_at, username, intent, command_text, "
                "response_ms, success, used_llm FROM bot_engagement_events "
                "ORDER BY id DESC LIMIT 15")).mappings().all()
        def gi(row, key):
            try:
                return row[key]
            except (KeyError, IndexError, TypeError):
                return None
        return {
            "totalRequests": int(agg["totalRequests"] or 0),
            "uniqueUsers": int(agg["uniqueUsers"] or 0),
            "successRate": round(float(agg["successRate"] or 0), 1),
            "avgResponseMs": int(float(agg["avgResponseMs"] or 0)),
            "llmSharePercent": round(float(agg["llmSharePercent"] or 0), 1),
            "intentBreakdown": [{"intent": str(r["intent"]),
                                 "count": int(r["cnt"] or 0),
                                 "avgMs": int(r["avgMs"] or 0),
                                 "failures": int(r["failures"] or 0)}
                                for r in intents],
            "topUsers": [{"username": str(r["username"]),
                          "count": int(r["cnt"] or 0),
                          "avgMs": int(r["avgMs"] or 0),
                          "successRate": float(r["successRate"] or 0),
                          "lastSeen": _iso(r["lastSeen"]) or ""}
                         for r in users],
            "hourlyTimeline": [{"hour": str(r["hour"]),
                                "requests": int(r["requests"] or 0),
                                "failures": int(r["failures"] or 0),
                                "avgMs": int(r["avgMs"] or 0)}
                               for r in timeline],
            "recentEvents": [{"id": int(r["id"] or 0),
                              "created_at": _iso(r["created_at"]) or "",
                              "username": str(r["username"] or ""),
                              "intent": str(r["intent"] or ""),
                              "command_text": gi(r, "command_text"),
                              "response_ms": int(r["response_ms"] or 0),
                              "success": bool(int(r["success"] or 0)),
                              "used_llm": bool(int(r["used_llm"] or 0))}
                             for r in recent],
        }
    except Exception as e:  # noqa: BLE001
        log.warning("get_engagement_metrics: %s", e)
        return empty


def test_mysql_connection(override: Optional[dict] = None) -> dict:
    """Проверка подключения к MySQL с переопределением параметров формы."""
    ov = {k: str(v).strip() for k, v in (override or {}).items()
          if v is not None and str(v).strip() != ""}
    db_url = ov.get("DB_URL") or SETTINGS.db_url
    target = db_url.split("@")[-1].split("?")[0]
    started = time.monotonic()
    engine = None
    try:
        engine = create_engine(
            db_url, pool_pre_ping=True, future=True,
            connect_args={"connect_timeout": 4} if db_url.startswith("mysql") else {})
        with engine.begin() as conn:
            conn.execute(text("SELECT 1"))
            for ddl in _MYSQL_DDL:
                conn.execute(text(ddl))
            tables = [str(r[0]) for r in
                      conn.execute(text("SHOW TABLES")).fetchall()]
        return {"ok": True, "latencyMs": int((time.monotonic() - started) * 1000),
                "target": target, "tables": tables}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "latencyMs": int((time.monotonic() - started) * 1000),
                "target": target, "tables": [], "error": str(e)}
    finally:
        if engine is not None:
            try:
                engine.dispose()
            except Exception:                            # noqa: BLE001
                pass
