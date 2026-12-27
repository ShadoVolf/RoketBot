"""Веб-консоль RocketBot (FastAPI + uvicorn).

Замена Node.js-стека (server.ts + React/Vite) из ветки WEB_UI: консоль теперь
работает внутри процесса бота — запускается автоматически из main.py и
попадает в PyInstaller-сборку без Node.js.

API (аналог server.ts):
  GET  /api/health                    — живость: бот + БД
  GET  /api/bot/status                — состояние цикла бота
  POST /api/bot/start|stop|restart    — управление циклом бота (в потоке)
  POST /api/bot/check                 — диагностика окружения (аналог --check)
  POST /api/bot/parse-test            — тест парсера команд (chat_parser.parse)
  POST /api/alert-server/start|stop   — HTTP-сервер оповещений (в потоке)
  GET/DELETE /api/logs                — журнал приложения (кольцевой буфер)
  GET  /api/metrics                   — система + бот + БД + метрики + ошибки
  GET/POST /api/errors                — журнал ошибок (bot_error_logs)
  PATCH /api/errors/{id}/resolve      — отметить решённой
  DELETE /api/errors/{id}             — удалить запись
  DELETE /api/errors                  — очистить решённые
  GET/PUT /api/settings               — чтение/сохранение .env (секреты маскируются)
  POST /api/settings/test-db|test-rc|test-llm|test-sqlweb|test-docsweb — проверки подключений
  POST /api/auth/login                — вход (пользователи MySQL или пароль из .env)
  POST /api/auth/logout               — выход (сброс сессии)
  GET  /api/auth/me                   — текущая сессия и режим авторизации
  WS   /ws                            — живые события (логи, статус, телеметрия)

Авторизация: панель «Обзор» и её данные (/api/health, /api/bot/status,
/api/metrics) открыты всем; остальные /api/* и WebSocket требуют сессию
(cookie rb_session, см. auth_service.py). При подключённой MySQL вход по
таблице пользователей (роль «Администратор» или право Rocket_Chat_Bot),
без БД — по паролю WEB_UI_PASSWORD из .env.

Статика консоли — static/ (без Node-сборки, plain HTML/JS/CSS).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import Body, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import auth_service
import error_log_service
from bot_manager import BotManager, TELEMETRY_INTERVAL_SEC
from config import BASE_DIR, SETTINGS

APP_VERSION = "1.0.0"
APP_TITLE = "RocketBot Console"

# --------------------------------------------------------------------------
# Ключи .env, управляемые через консоль (аналог server/settings.ts)
# --------------------------------------------------------------------------
SECRET_KEYS = (
    "RC_BOT_PASSWORD",
    "DB_PASSWORD",
    "DB_URL",
    "LLM_API_KEY",
    "ALERT_HTTP_TOKEN",
    "WEB_UI_PASSWORD",
    "SQLWEB_PASSWORD",
    "SQLWEB_ADMIN_PASSWORD",
    "DOCSWEB_PASSWORD",
    "DOCSWEB_ADMIN_PASSWORD",
    "MAIN_PASSWORD",
)

SETTING_KEYS = (
    "RC_URL", "RC_BOT_USER", "RC_BOT_PASSWORD", "RC_POLL_INTERVAL",
    "RC_STARTUP_CHANNEL", "RC_VERIFY_SSL", "RC_CA_BUNDLE",
    "DB_URL", "DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD",
    "DB_SPEC_TABLE", "DB_PSIDATA_TABLE", "DB_PSIDATA_TEMP_TABLE",
    "DB_SPC_MAP_TABLE", "DB_PSIDATA_MAP_TABLE", "DB_PROTOCOL_HEADER_TABLE",
    "LLM_ENABLED", "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY",
    "LLM_TIMEOUT", "LLM_TEMPERATURE", "LLM_MAX_TOKENS",
    "BOT_REPORTS_DIR", "BOT_LOG_LEVEL", "BOT_MAX_ROWS_IN_CHAT", "BOT_FONTS_DIR",
    "ALERT_CHANNEL", "PSI_CHANNEL",
    "ALERT_HTTP_HOST", "ALERT_HTTP_PORT", "ALERT_HTTP_TOKEN",
    # авторизация веб-консоли (auth_service.py)
    "WEB_UI_PASSWORD", "WEB_UI_SESSION_HOURS",
    "DB_AUTH_USERS_TABLE", "DB_AUTH_ROLES_TABLE", "DB_AUTH_ROLES_DATA_TABLE",
    "DB_AUTH_ADMIN_ROLE", "DB_AUTH_BOT_FEATURE",
    "DB_AUTH_COL_LOGIN", "DB_AUTH_COL_PASSWORD", "DB_AUTH_COL_ROLE",
    # режим SQL-сервера Sql-web-client (sqlweb_*.py)
    "SQLWEB_ENABLED", "SQLWEB_BASE_URL", "SQLWEB_LOGIN", "SQLWEB_PASSWORD",
    "SQLWEB_ADMIN_PASSWORD", "SQLWEB_SESSION_HOURS",
    "SQLWEB_DEFAULT_CONNECTION_ID", "SQLWEB_TIMEOUT", "SQLWEB_PAGE_SIZE",
    "SQLWEB_MAX_ROWS_IN_CHAT", "SQLWEB_CELL_LIMIT",
    "SQLWEB_VERIFY_SSL", "SQLWEB_CA_BUNDLE",
    "SQLWEB_LLM_ENABLED", "SQLWEB_LLM_SQL", "SQLWEB_LLM_MAX_TABLES",
    "SQLWEB_LLM_SCHEMA_LIMIT", "SQLWEB_QUERY_PDF", "SQLWEB_PDF_ROWS_MIN",
    "SQLWEB_SCENARIOS_ENABLED", "SQLWEB_SCENARIOS_FILE",
    # режим документации Documentation_Editor (docsweb_*.py)
    "DOCSWEB_ENABLED", "DOCSWEB_BASE_URL", "DOCSWEB_LOGIN",
    "DOCSWEB_PASSWORD", "DOCSWEB_ADMIN_PASSWORD", "DOCSWEB_SESSION_HOURS",
    "DOCSWEB_TIMEOUT", "DOCSWEB_VERIFY_SSL", "DOCSWEB_CA_BUNDLE",
    "DOCSWEB_COMMANDS_ENABLED", "DOCSWEB_COMMANDS_FILE",
    "DOCSWEB_LIST_LIMIT", "DOCSWEB_REV_LIMIT", "DOCSWEB_PDF_CHARS_MIN",
    # состояние установок W2200 и скриншоты (w2200_service/main_client)
    "MAIN_BASE_URL", "MAIN_LOGIN", "MAIN_PASSWORD", "MAIN_AUTOLOGIN",
    "MAIN_TIMEOUT", "MAIN_VERIFY_SSL", "MAIN_CA_BUNDLE",
    "MAIN_SERVERLIST_TABLE", "MAIN_SERVER_SCHEME", "MAIN_SERVERS_TIMEOUT",
    "DB_W2200_STATUS_TABLE", "DB_W2200_SCREENS_TABLE",
    "DB_PROGRAM_OPTIONS_TABLE", "DB_MACHINES_TABLE",
    "W2200_FRESH_MINUTES", "W2200_STATUS_LIMIT", "W2200_SCREENS_LIMIT",
)

ENV_DEFAULTS: dict[str, str] = {
    "RC_URL": "https://rc.morion.com.ru",
    "RC_BOT_USER": "MeasureBot",
    "RC_BOT_PASSWORD": "",
    "RC_POLL_INTERVAL": "2",
    "RC_STARTUP_CHANNEL": "PKRF_Data",
    "RC_VERIFY_SSL": "true",
    "RC_CA_BUNDLE": "",
    "DB_URL": "",
    "DB_HOST": "127.0.0.1",
    "DB_PORT": "3306",
    "DB_NAME": "coordinator",
    "DB_USER": "xampp",
    "DB_PASSWORD": "",
    "DB_SPEC_TABLE": "specification",
    "DB_PSIDATA_TABLE": "psidata",
    "DB_PSIDATA_TEMP_TABLE": "psidatatemp",
    "DB_SPC_MAP_TABLE": "spc_map_table",
    "DB_PSIDATA_MAP_TABLE": "psidata_map_table",
    "DB_PROTOCOL_HEADER_TABLE": "psi_measure_protokol_id",
    "LLM_ENABLED": "true",
    "LLM_BASE_URL": "http://172.16.36.76:1234",
    "LLM_MODEL": "google/gemma-4-e4b-it",
    "LLM_API_KEY": "",
    "LLM_TIMEOUT": "60",
    "LLM_TEMPERATURE": "0.2",
    "LLM_MAX_TOKENS": "512",
    "BOT_REPORTS_DIR": "./reports",
    "BOT_LOG_LEVEL": "INFO",
    "BOT_MAX_ROWS_IN_CHAT": "60",
    "BOT_FONTS_DIR": "./fonts",
    "ALERT_CHANNEL": "alerts",
    # Канал ПСИ (Start/Stop установок с портала Main): по умолчанию
    # PKRF_Notification, меняется в веб-консоли (alert_server.py).
    "PSI_CHANNEL": "PKRF_Notification",
    "ALERT_HTTP_HOST": "0.0.0.0",
    "ALERT_HTTP_PORT": "8085",
    "ALERT_HTTP_TOKEN": "",
    # --- авторизация веб-консоли (auth_service.py) ---------------------------
    "WEB_UI_PASSWORD": "",
    "WEB_UI_SESSION_HOURS": "12",
    "DB_AUTH_USERS_TABLE": "пользователи",
    "DB_AUTH_ROLES_TABLE": "users_roles_id",
    "DB_AUTH_ROLES_DATA_TABLE": "users_roles_data",
    "DB_AUTH_ADMIN_ROLE": "Администратор",
    "DB_AUTH_BOT_FEATURE": "Rocket_Chat_Bot",
    "DB_AUTH_COL_LOGIN": "",
    "DB_AUTH_COL_PASSWORD": "",
    "DB_AUTH_COL_ROLE": "Role",
    # --- режим SQL-сервера Sql-web-client (sqlweb_*.py) ----------------------
    # Дефолты задания: сервер D-0215:8000, сервисная учётка admin/admin —
    # это начальный администратор сервера Sql-web-client (bootstrap_admin).
    "SQLWEB_ENABLED": "true",
    "SQLWEB_BASE_URL": "http://D-0215:8000",
    "SQLWEB_LOGIN": "admin",
    "SQLWEB_PASSWORD": "admin",
    "SQLWEB_ADMIN_PASSWORD": "",
    "SQLWEB_SESSION_HOURS": "4",
    "SQLWEB_DEFAULT_CONNECTION_ID": "0",
    "SQLWEB_TIMEOUT": "30",
    "SQLWEB_PAGE_SIZE": "10",
    "SQLWEB_MAX_ROWS_IN_CHAT": "25",
    "SQLWEB_CELL_LIMIT": "24",
    "SQLWEB_VERIFY_SSL": "true",
    "SQLWEB_CA_BUNDLE": "",
    "SQLWEB_LLM_ENABLED": "true",
    "SQLWEB_LLM_SQL": "true",
    "SQLWEB_LLM_MAX_TABLES": "40",
    "SQLWEB_LLM_SCHEMA_LIMIT": "3",
    "SQLWEB_QUERY_PDF": "true",
    "SQLWEB_PDF_ROWS_MIN": "50",
    "SQLWEB_SCENARIOS_ENABLED": "true",
    "SQLWEB_SCENARIOS_FILE": "",
    # --- режим документации Documentation_Editor (docsweb_*.py) --------------
    # Дефолт выключен: адрес конкретного сервера документации зависит от
    # деплоя (Documentation_Editor слушает 127.0.0.1 на свободном порте,
    # по умолчанию 8097). Учётка admin/admin — начальный пользователь,
    # которого создаёт мастер первого входа Documentation_Editor.
    "DOCSWEB_ENABLED": "false",
    "DOCSWEB_BASE_URL": "http://127.0.0.1:8097",
    "DOCSWEB_LOGIN": "admin",
    "DOCSWEB_PASSWORD": "admin",
    "DOCSWEB_ADMIN_PASSWORD": "",
    "DOCSWEB_SESSION_HOURS": "4",
    "DOCSWEB_TIMEOUT": "30",
    "DOCSWEB_VERIFY_SSL": "true",
    "DOCSWEB_CA_BUNDLE": "",
    "DOCSWEB_COMMANDS_ENABLED": "true",
    "DOCSWEB_COMMANDS_FILE": "",
    "DOCSWEB_LIST_LIMIT": "30",
    "DOCSWEB_REV_LIMIT": "20",
    "DOCSWEB_PDF_CHARS_MIN": "1200",
    # --- установки W2200: состояние и скриншоты (w2200_service/main_client) --
    # Серверы приложений для PNG-скриншотов читаются из таблицы serverlist
    # БД (тип Application, Active=1, Online=1); MAIN_BASE_URL — запасной
    # адрес, если таблицы нет. MAIN_LOGIN — ID пользователя из таблицы
    # «пользователи» (как в форме входа портала); пусто = автовход учёткой
    # из БД (MAIN_AUTOLOGIN=true).
    "MAIN_BASE_URL": "",
    "MAIN_LOGIN": "",
    "MAIN_PASSWORD": "",
    "MAIN_AUTOLOGIN": "true",
    "MAIN_TIMEOUT": "30",
    "MAIN_VERIFY_SSL": "true",
    "MAIN_CA_BUNDLE": "",
    "MAIN_SERVERLIST_TABLE": "serverlist",
    "MAIN_SERVER_SCHEME": "http",
    "MAIN_SERVERS_TIMEOUT": "10",
    "DB_W2200_STATUS_TABLE": "w2200_status",
    "DB_W2200_SCREENS_TABLE": "w2200_screens",
    "DB_PROGRAM_OPTIONS_TABLE": "Program_Options_ID",
    "DB_MACHINES_TABLE": "machines",
    "W2200_FRESH_MINUTES": "30",
    "W2200_STATUS_LIMIT": "600",
    "W2200_SCREENS_LIMIT": "60",
}

# Имена таблиц БД: пустое значение в .env недопустимо — оно перекрывает
# default в config.py, в SQL уходит пустое имя таблицы и MySQL возвращает
# ошибку 1103 "Incorrect table name ''" (пустая строка "DB_..._TABLE="
# появляется в .env, если очистить поле в веб-консоли и сохранить).
# Поэтому пустое значение при чтении/сохранении заменяется дефолтом.
TABLE_KEYS_NONEMPTY = {
    "DB_SPEC_TABLE", "DB_PSIDATA_TABLE", "DB_PSIDATA_TEMP_TABLE",
    "DB_SPC_MAP_TABLE", "DB_PSIDATA_MAP_TABLE", "DB_PROTOCOL_HEADER_TABLE",
    "DB_W2200_STATUS_TABLE", "DB_W2200_SCREENS_TABLE",
    "DB_PROGRAM_OPTIONS_TABLE", "DB_MACHINES_TABLE",
}


def _env_file_path() -> Path:
    """.env рядом с main.py или .exe (не cwd!)."""
    return BASE_DIR / ".env"


def _parse_env_content(content: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if (val.startswith('"') and val.endswith('"')) or \
                (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        if key:
            result[key] = val
    return result


def read_env_file() -> dict[str, str]:
    path = _env_file_path()
    if not path.is_file():
        return {}
    try:
        return _parse_env_content(path.read_text(encoding="utf-8"))
    except Exception:                                    # noqa: BLE001
        return {}


def get_raw_settings() -> dict[str, str]:
    """Значения настроек: файл .env > переменные окружения > дефолты."""
    file_values = read_env_file()
    merged: dict[str, str] = {}
    for key in SETTING_KEYS:
        if key in file_values:
            merged[key] = str(file_values[key]).strip()
        elif os.environ.get(key) is not None:
            merged[key] = str(os.environ[key]).strip()
        else:
            merged[key] = ENV_DEFAULTS.get(key, "")
    # имена таблиц с пустым значением показываем как дефолт:
    # пустое имя таблицы в SQL недопустимо (MySQL 1103)
    for key in TABLE_KEYS_NONEMPTY:
        if not merged.get(key):
            merged[key] = ENV_DEFAULTS.get(key, "")
    return merged


def get_masked_settings() -> dict:
    raw = get_raw_settings()
    values = dict(raw)
    secret_set: dict[str, bool] = {}
    for sk in SECRET_KEYS:
        secret_set[sk] = bool((raw.get(sk) or "").strip())
        values[sk] = ""                                  # секрет не отдаём
    return {
        "values": values,
        "secretSet": secret_set,
        "envFileExists": _env_file_path().is_file(),
        "envFilePath": str(_env_file_path()),
        "requiresRestart": True,
    }


def _format_env_value(val: str) -> str:
    if val == "":
        return ""
    if re.search(r'[\s#"`]', val) or '"' in val or "'" in val:
        return '"' + val.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return val


def save_settings(updates: dict[str, str],
                  clear_secrets: Optional[dict[str, bool]] = None) -> dict:
    """Сохранить настройки в .env (атомарно) и обновить os.environ."""
    clear_secrets = clear_secrets or {}
    existing = read_env_file()
    next_env: dict[str, str] = dict(existing)

    for key in SETTING_KEYS:
        incoming = updates.get(key)
        if key in SECRET_KEYS:
            if clear_secrets.get(key):
                next_env[key] = ""
                os.environ[key] = ""
                continue
            if isinstance(incoming, str) and incoming.strip():
                next_env[key] = incoming.strip()
                os.environ[key] = incoming.strip()
        elif key in updates:
            val = str(updates[key]).strip()
            # пустое имя таблицы заменяем дефолтом: иначе после очистки
            # поля в .env уходит строка "DB_..._TABLE=", и бот падает
            # с MySQL 1103 "Incorrect table name ''"
            if key in TABLE_KEYS_NONEMPTY and not val:
                val = ENV_DEFAULTS.get(key, "")
            next_env[key] = val
            os.environ[key] = val

    # самолечение уже записанных пустых имён таблиц: если в .env была
    # строка "DB_..._TABLE=", при очередном сохранении она заменяется
    # дефолтом и os.environ синхронизируется
    for key in TABLE_KEYS_NONEMPTY:
        if not (next_env.get(key) or "").strip():
            next_env[key] = ENV_DEFAULTS.get(key, "")
            os.environ[key] = next_env[key]

    lines: list[str] = [
        "# Конфигурация RocketBot (управляется через веб-консоль / .env)",
        "",
    ]
    written: set[str] = set()
    for key in SETTING_KEYS:
        lines.append(f"{key}={_format_env_value(next_env.get(key) or '')}")
        written.add(key)
    for k, v in next_env.items():
        if k not in written:
            lines.append(f"{k}={_format_env_value(v)}")
    lines.append("")

    path = _env_file_path()
    # with_name, а не with_suffix: для имени ".env" (скрытый файл без суффикса)
    # with_suffix(".env.tmp") дал бы ".env.env.tmp"
    tmp = path.with_name(".env.tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, path)
    return {"ok": True}


def _valid_http_url(raw: str) -> bool:
    return bool(re.match(r"^https?://.+", str(raw or "").strip()))


# --------------------------------------------------------------------------
# Приложение
# --------------------------------------------------------------------------
def _static_dir() -> Path:
    """Папка статики: внутри PyInstaller — _MEIPASS, иначе рядом с модулем."""
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    else:
        base = Path(__file__).resolve().parent
    return base / "static"


def create_app(manager: BotManager) -> FastAPI:
    app = FastAPI(title=APP_TITLE, version=APP_VERSION)
    static_dir = _static_dir()

    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # ------------------------------------------------ авторизация (middleware)
    # Публичные GET-эндпоинты: данные панели «Обзор» (она доступна без входа)
    # плюс /api/auth/* (сам вход/выход/статус сессии). Всё остальное /api/*
    # и /ws — только с валидной сессией (cookie rb_session).
    PUBLIC_GET_API = {
        "/api/health", "/api/bot/status", "/api/metrics",
    }

    @app.middleware("http")
    async def _auth_middleware(request: Request, call_next):
        path = request.url.path
        is_public = (
            path == "/"
            or path.startswith("/static")
            or path.startswith("/api/auth")
            or (request.method == "GET" and path in PUBLIC_GET_API)
        )
        if is_public:
            return await call_next(request)
        session = auth_service.get_session(
            request.cookies.get(auth_service.SESSION_COOKIE))
        if session is None:
            return JSONResponse({"detail": "Требуется авторизация"},
                                status_code=401)
        request.state.auth = session
        return await call_next(request)

    async def _broadcast(event_type: str, payload: Any) -> None:
        for ws in list(_ws_clients):
            try:
                await ws.send_text(json.dumps(
                    {"type": event_type, "payload": payload},
                    ensure_ascii=False))
            except Exception:                            # noqa: BLE001
                try:
                    _ws_clients.discard(ws)
                except Exception:                        # noqa: BLE001
                    pass

    _ws_clients: set[WebSocket] = set()
    loop: Optional[asyncio.AbstractEventLoop] = None
    # Строгие ссылки на фоновые задачи: asyncio хранит задачи только слабо,
    # без ссылки их может собрать GC (телеметрия/рассылка «замолчат»).
    _bg_tasks: set[asyncio.Task] = set()

    def _spawn(coro) -> None:
        task = asyncio.create_task(coro)
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)

    def _on_manager_event(event_type: str, payload: Any) -> None:
        """Мост из потоков бота в event loop (логи, статусы)."""
        if not _ws_clients or loop is None:
            return
        try:
            loop.call_soon_threadsafe(
                lambda: _spawn(_broadcast(event_type, payload)))
        except RuntimeError:                             # loop ещё не готов
            pass

    _unsubscribe = manager.subscribe(_on_manager_event)

    def _on_error_record(rec: dict) -> None:
        _on_manager_event("error:new", rec)

    # webhook ошибок журнала -> WS
    error_log_service.on_error_record = _on_error_record

    @app.on_event("startup")
    async def _on_startup() -> None:
        nonlocal loop
        loop = asyncio.get_running_loop()

        async def _telemetry_loop() -> None:
            while True:
                await asyncio.sleep(TELEMETRY_INTERVAL_SEC)
                sample = manager.collect_system_sample()
                await _broadcast("telemetry:tick", {
                    "sample": sample,
                    "status": manager.status(),
                })

        _spawn(_telemetry_loop())
        manager.append_log("SYSTEM", "web.server",
                           f"{APP_TITLE} готова (версия {APP_VERSION})")

    @app.on_event("shutdown")
    async def _on_shutdown() -> None:
        _unsubscribe()
        error_log_service.on_error_record = None

    @app.get("/", include_in_schema=False)
    async def root():
        return RedirectResponse(url="/static/index.html")

    # ------------------------------------------------------------------ auth
    @app.get("/api/auth/me")
    async def auth_me(request: Request):
        """Состояние сессии; для неавторизованных — режим входа (db/env)."""
        session = auth_service.get_session(
            request.cookies.get(auth_service.SESSION_COOKIE))
        authed = session is not None
        mode = session["mode"] if authed else auth_service.preferred_mode()
        return {
            "authenticated": authed,
            "username": session["username"] if authed else None,
            "role": session["role"] if authed else None,
            "mode": mode,
            "dbConnected": mode == "db",
        }

    @app.post("/api/auth/login")
    async def auth_login(request: Request, payload: dict = Body(default={})):
        ip = request.client.host if request.client else "unknown"
        if not auth_service.login_allowed(ip):
            raise HTTPException(
                status_code=429,
                detail="Слишком много попыток входа — подождите минуту")
        username = str(payload.get("username") or "").strip()[:128]
        password = str(payload.get("password") or "")
        result = auth_service.authenticate(username, password)
        if not result.get("ok"):
            manager.append_log("WARNING", "web.auth",
                               f"Неудачная попытка входа ({ip}): "
                               f"{result.get('error')}")
            raise HTTPException(
                status_code=401,
                detail=result.get("error") or "Неверный логин или пароль")
        token = auth_service.create_session(
            result["username"], result.get("role"), result["mode"])
        manager.append_log("SYSTEM", "web.auth",
                           f"Вход: {result['username']} "
                           f"(режим: {result['mode']}, роль: {result.get('role')})")
        response = JSONResponse({
            "ok": True,
            "username": result["username"],
            "role": result.get("role"),
            "mode": result["mode"],
        })
        response.set_cookie(
            auth_service.SESSION_COOKIE, token,
            max_age=auth_service.session_ttl_seconds(),
            httponly=True, samesite="lax", path="/")
        return response

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request):
        token = request.cookies.get(auth_service.SESSION_COOKIE)
        if token:
            session = auth_service.get_session(token)
            if session:
                manager.append_log("SYSTEM", "web.auth",
                                   f"Выход: {session['username']}")
            auth_service.drop_session(token)
        response = JSONResponse({"ok": True})
        response.delete_cookie(auth_service.SESSION_COOKIE, path="/")
        return response

    # ------------------------------------------------------------- health
    @app.get("/api/health")
    async def health():
        return {
            "ok": True,
            "version": APP_VERSION,
            "bot": manager.status(),
            "db": error_log_service.get_db_status(),
        }

    # -------------------------------------------------------- bot control
    # stop/restart/check и alert-сервер блокируют (join потока бота, сетевые
    # проверки с таймаутами до ~15 c) — выполняем в отдельном потоке
    # (asyncio.to_thread), чтобы не замораживать event loop: иначе на время
    # операции «виснут» UI и отваливаются WebSocket-клиенты по ping-timeout.
    @app.get("/api/bot/status")
    async def bot_status():
        return manager.status()

    @app.post("/api/bot/start")
    async def bot_start():
        return await asyncio.to_thread(manager.start_bot)

    @app.post("/api/bot/stop")
    async def bot_stop():
        return await asyncio.to_thread(manager.stop_bot)

    @app.post("/api/bot/restart")
    async def bot_restart():
        return await asyncio.to_thread(manager.restart_bot)

    @app.post("/api/bot/check")
    async def bot_check():
        manager.append_log("SYSTEM", "diagnostics",
                           "Запуск проверки окружения из веб-консоли...")
        return await asyncio.to_thread(manager.run_diagnostics_check)

    @app.post("/api/alert-server/start")
    async def alert_start():
        return await asyncio.to_thread(manager.start_alert_server)

    @app.post("/api/alert-server/stop")
    async def alert_stop():
        return await asyncio.to_thread(manager.stop_alert_server)

    # ---------------------------------------------------------- parse-test
    @app.post("/api/bot/parse-test")
    async def parse_test(payload: dict = Body(default={})):
        text = str(payload.get("text") or "").strip()
        username = str(payload.get("username") or "web-operator").strip()[:64]
        if not text or len(text) > 500:
            raise HTTPException(
                status_code=400,
                detail="Введите текст команды (от 1 до 500 символов)")
        started = time.monotonic()
        try:
            # прямой вызов парсера (без дочерних процессов, как в server.ts)
            from chat_parser import parse
            parsed = parse(text)
        except Exception as e:  # noqa: BLE001
            elapsed_ms = max(1, int((time.monotonic() - started) * 1000))
            error_log_service.log_error(
                f"Тест команды от @{username}: {e}",
                level="error", source="web.parse_test",
                error_type=type(e).__name__, username=username, command=text)
            manager.append_log("ERROR", "web.parse_test",
                               f"Тест команды от @{username}: {e}")
            raise HTTPException(status_code=500, detail=str(e)) from None
        elapsed_ms = max(1, int((time.monotonic() - started) * 1000))
        intent = str((parsed or {}).get("intent") or "unrecognized")
        success = bool(parsed)
        error_log_service.log_engagement(
            username, intent, room_id="web-console", command_text=text,
            response_ms=elapsed_ms, success=success, used_llm=False)
        manager.append_log(
            "INFO" if success else "WARNING", "chat_parser",
            f"Тест команды от @{username}: \"{text}\" -> intent={intent} "
            f"({elapsed_ms}ms)")
        return {"ok": True, "parsed": parsed, "intent": intent,
                "responseMs": elapsed_ms}

    # ---------------------------------------------------------------- logs
    @app.get("/api/logs")
    async def get_logs(limit: int = Query(default=300, ge=1, le=1000)):
        return {"items": manager.get_logs(limit)}

    @app.delete("/api/logs")
    async def clear_logs():
        manager.clear_logs()
        return {"ok": True}

    # ------------------------------------------------------------- metrics
    @app.get("/api/metrics")
    async def metrics():
        try:
            engagement = error_log_service.get_engagement_metrics()
        except Exception as e:  # noqa: BLE001
            engagement = {"error": str(e)}
        try:
            errors = error_log_service.list_error_logs(limit=5)
        except Exception as e:  # noqa: BLE001
            errors = {"items": [], "total": 0,
                      "summary": {"total": 0, "unresolved": 0, "critical": 0,
                                  "error": 0, "warning": 0}}
        return {
            "system": manager.system_snapshot(),
            "bot": manager.status(),
            "db": error_log_service.get_db_status(),
            "engagement": engagement,
            "errors": errors.get("summary"),
        }

    # -------------------------------------------------------------- errors
    @app.get("/api/errors")
    async def get_errors(
        level: Optional[str] = Query(default=None),
        resolved: Optional[str] = Query(default=None),
        search: Optional[str] = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ):
        resolved_val: Optional[bool]
        if resolved in ("true", "1"):
            resolved_val = True
        elif resolved in ("false", "0"):
            resolved_val = False
        else:
            resolved_val = None
        return error_log_service.list_error_logs(
            level=level, resolved=resolved_val, search=search,
            limit=limit, offset=offset)

    @app.post("/api/errors", status_code=201)
    async def add_error(payload: dict = Body(default={})):
        message = str(payload.get("message") or "").strip()
        if not message:
            raise HTTPException(status_code=400, detail="Поле message обязательно")
        rec = error_log_service.insert_error_log(
            message,
            level=str(payload.get("level") or "error"),
            source=str(payload.get("source") or "web.manual"),
            error_type=str(payload.get("error_type") or "ManualEntry"),
            stack_trace=payload.get("stack_trace"),
            username=payload.get("username"),
            command=payload.get("command"),
        )
        return rec

    @app.patch("/api/errors/{err_id}/resolve")
    async def resolve_error(err_id: int, payload: dict = Body(default={})):
        if err_id <= 0:
            raise HTTPException(status_code=400, detail="Некорректный ID записи")
        resolved_val = bool(payload.get("resolved", True))
        note = payload.get("note")
        rec = error_log_service.resolve_error_log(
            err_id, resolved_val,
            str(note) if note is not None else None)
        if not rec:
            raise HTTPException(status_code=404, detail="Запись не найдена")
        return rec

    @app.delete("/api/errors/{err_id}")
    async def delete_error(err_id: int):
        return {"ok": error_log_service.delete_error_log(err_id)}

    @app.delete("/api/errors")
    async def clear_resolved():
        deleted = error_log_service.clear_resolved_error_logs()
        return {"ok": True, "deleted": deleted}

    # ------------------------------------------------------------ settings
    @app.get("/api/settings")
    async def get_settings():
        return get_masked_settings()

    @app.put("/api/settings")
    async def put_settings(payload: dict = Body(default={})):
        body_values = payload.get("values") or {}
        clear_secrets = payload.get("clearSecrets") or {}
        updates: dict[str, str] = {}
        for key in SETTING_KEYS:
            val = body_values.get(key)
            if val is not None:
                updates[key] = str(val)
        if updates.get("RC_URL") and not _valid_http_url(updates["RC_URL"]):
            raise HTTPException(
                status_code=400,
                detail="RC_URL должен начинаться с http:// или https://")
        if updates.get("LLM_BASE_URL") and not _valid_http_url(updates["LLM_BASE_URL"]):
            raise HTTPException(
                status_code=400,
                detail="LLM_BASE_URL должен начинаться с http:// или https://")
        clear: dict[str, bool] = {
            sk: bool(clear_secrets.get(sk)) for sk in SECRET_KEYS}
        save_settings(updates, clear)
        # сервисный клиент Sql-web-client строится из настроек один раз:
        # после правки SQLWEB_* сбрасываем, чтобы новая учётка/адрес
        # подхватились без перезапуска (см. sqlweb_service.drop_client)
        try:
            import sqlweb_service
            sqlweb_service.drop_client()
            sqlweb_service.reset_limits_cache()
        except Exception:                                # noqa: BLE001
            pass
        # клиент Documentation_Editor — тот же принцип (docsweb_* в .env)
        try:
            import docsweb_service
            docsweb_service.drop_client()
        except Exception:                                # noqa: BLE001
            pass
        # клиент портала Main для скриншотов W2200 (MAIN_* в .env)
        try:
            import main_client
            main_client.reset_client()
        except Exception:                                # noqa: BLE001
            pass
        manager.append_log("SYSTEM", "settings",
                           "Конфигурация .env обновлена через веб-консоль")
        return {"ok": True, "requiresRestart": True, **get_masked_settings()}

    @app.post("/api/settings/test-db")
    async def test_db(payload: dict = Body(default={})): 
        return error_log_service.test_mysql_connection(payload.get("values") or {})

    @app.post("/api/settings/test-rc")
    async def test_rc(payload: dict = Body(default={})): 
        raw = get_raw_settings()
        body = payload.get("values") or {}
        rc_url = str(body.get("RC_URL") or raw.get("RC_URL") or "").strip()
        if not _valid_http_url(rc_url):
            return {"ok": False, "latencyMs": 0, "error": "Некорректный RC_URL"}
        user = str(body.get("RC_BOT_USER") or raw.get("RC_BOT_USER") or "")
        password = str(body.get("RC_BOT_PASSWORD") or raw.get("RC_BOT_PASSWORD") or "")
        started = time.monotonic()
        try:
            from rc_client import RocketChatClient
            client = RocketChatClient(rc_url, user, password)
            return {
                "ok": True,
                "latencyMs": int((time.monotonic() - started) * 1000),
                "info": f"вошли как {client.bot_username}",
            }
        except Exception as e:  # noqa: BLE001
            return {
                "ok": False,
                "latencyMs": int((time.monotonic() - started) * 1000),
                "error": str(e),
            }

    @app.post("/api/settings/test-llm")
    async def test_llm(payload: dict = Body(default={})): 
        import urllib.request
        raw = get_raw_settings()
        body = payload.get("values") or {}
        base_url = str(body.get("LLM_BASE_URL") or raw.get("LLM_BASE_URL") or "").strip()
        if not _valid_http_url(base_url):
            return {"ok": False, "latencyMs": 0, "error": "Некорректный LLM_BASE_URL"}
        api_key = str(body.get("LLM_API_KEY") or raw.get("LLM_API_KEY") or "").strip()
        started = time.monotonic()
        req = urllib.request.Request(base_url.rstrip("/") + "/v1/models")
        if api_key:
            req.add_header("Authorization", f"Bearer {api_key}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
            models = [
                str(m.get("id")) for m in (data.get("data") or [])
                if isinstance(m, dict) and m.get("id")
            ]
            return {"ok": True,
                    "latencyMs": int((time.monotonic() - started) * 1000),
                    "models": models}
        except Exception as e:  # noqa: BLE001
            return {"ok": False,
                    "latencyMs": int((time.monotonic() - started) * 1000),
                    "error": str(e)}

    @app.post("/api/settings/test-sqlweb")
    async def test_sqlweb(payload: dict = Body(default={})):
        """Проверка сервера Sql-web-client (SQL-режим бота).

        Шаги: GET /api/health (без входа) -> вход сервисной учёткой
        -> список подключений -> мягкий выход. Значения берутся из формы
        консоли (body.values), пароль — из body, иначе из .env (маскируется,
        поэтому в форме пусто — берётся сохранённый/дефолт admin).
        """
        raw = get_raw_settings()
        body = payload.get("values") or {}
        base_url = str(body.get("SQLWEB_BASE_URL")
                       or raw.get("SQLWEB_BASE_URL") or "").strip()
        login = str(body.get("SQLWEB_LOGIN")
                    or raw.get("SQLWEB_LOGIN") or "").strip() or "admin"
        # секрет в форме пуст (маскируется): пустое поле = сохранённое значение
        password = str(body.get("SQLWEB_PASSWORD") or "").strip() \
            or str(raw.get("SQLWEB_PASSWORD") or "").strip() or "admin"
        if not _valid_http_url(base_url):
            return {"ok": False, "latencyMs": 0,
                    "error": "Некорректный SQLWEB_BASE_URL (нужен http://...)"}
        try:
            timeout = float(str(body.get("SQLWEB_TIMEOUT")
                                or raw.get("SQLWEB_TIMEOUT") or "8") or 8.0)
        except ValueError:
            timeout = 8.0
        timeout = min(max(timeout, 3.0), 15.0)
        started = time.monotonic()
        import sqlweb_client
        try:
            client = sqlweb_client.SqlWebClient(base_url, login, password,
                                                timeout=timeout)
            health = client.health()                 # без авторизации
            try:
                conns = client.connections()          # вход + список
            except sqlweb_client.SqlWebError:
                conns = []
            role = str((client.user or {}).get("role") or "?")
            client.logout()                           # мягко, ошибки игнорируются
            return {
                "ok": True,
                "latencyMs": int((time.monotonic() - started) * 1000),
                "info": (f"сервер v{health.get('version') or '?'} "
                         f"(env: {health.get('app_env') or '?'}); вход "
                         f"{login} (роль {role}); подключений: {len(conns)}"),
            }
        except sqlweb_client.SqlWebError as e:
            return {"ok": False,
                    "latencyMs": int((time.monotonic() - started) * 1000),
                    "error": str(e)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False,
                    "latencyMs": int((time.monotonic() - started) * 1000),
                    "error": f"{type(e).__name__}: {e}"}

    @app.post("/api/settings/test-docsweb")
    async def test_docsweb(payload: dict = Body(default={})):
        """Проверка сервера Documentation_Editor (режим документации бота).

        Шаги: GET /api/health (без входа) -> вход сервисной учёткой
        (cookie-сеанс) -> список программ -> мягкий выход. Значения
        берутся из формы консоли (body.values), пароль — из body, иначе
        из .env (маскируется, поэтому в форме пусто — берётся
        сохранённое/дефолтное значение).
        """
        raw = get_raw_settings()
        body = payload.get("values") or {}
        base_url = str(body.get("DOCSWEB_BASE_URL")
                       or raw.get("DOCSWEB_BASE_URL") or "").strip()
        login = str(body.get("DOCSWEB_LOGIN")
                    or raw.get("DOCSWEB_LOGIN") or "").strip() or "admin"
        # секрет в форме пуст (маскируется): пустое поле = сохранённое значение
        password = str(body.get("DOCSWEB_PASSWORD") or "").strip() \
            or str(raw.get("DOCSWEB_PASSWORD") or "").strip() or "admin"
        if not _valid_http_url(base_url):
            return {"ok": False, "latencyMs": 0,
                    "error": "Некорректный DOCSWEB_BASE_URL (нужен http://...)"}
        try:
            timeout = float(str(body.get("DOCSWEB_TIMEOUT")
                                or raw.get("DOCSWEB_TIMEOUT") or "8") or 8.0)
        except ValueError:
            timeout = 8.0
        timeout = min(max(timeout, 3.0), 15.0)
        started = time.monotonic()
        import docsweb_client
        try:
            client = docsweb_client.DocsWebClient(base_url, login, password,
                                                  timeout=timeout)
            health = client.health()                 # без авторизации
            programs = client.programs()              # вход + список
            user = (client.user or {}).get("Login") or login
            role = str((client.user or {}).get("Role") or "?")
            client.logout()                           # мягко, ошибки игнорируются
            db_state = str(health.get("database") or "?")
            return {
                "ok": True,
                "latencyMs": int((time.monotonic() - started) * 1000),
                "info": (f"сервер v{health.get('version') or '?'} "
                         f"(база: {db_state}); вход {user} (роль {role}); "
                         f"программ: {len(programs)}"),
            }
        except docsweb_client.DocsWebError as e:
            return {"ok": False,
                    "latencyMs": int((time.monotonic() - started) * 1000),
                    "error": str(e)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False,
                    "latencyMs": int((time.monotonic() - started) * 1000),
                    "error": f"{type(e).__name__}: {e}"}

    # ------------------------------------------------------------ websocket
    @app.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket):
        # живые события (логи, статусы, телеметрия) — только авторизованным;
        # close() до accept() отклоняет handshake с 403
        if auth_service.get_session(
                websocket.cookies.get(auth_service.SESSION_COOKIE)) is None:
            await websocket.close(code=1008)
            return
        await websocket.accept()
        _ws_clients.add(websocket)
        try:
            await websocket.send_text(json.dumps(
                {
                    "type": "init",
                    "payload": {
                        "status": manager.status(),
                        "logs": manager.get_logs(300),
                        "system": manager.system_snapshot(),
                    },
                },
                ensure_ascii=False))
            # держим соединение; входящие сообщения не используются,
            # но читаем их, чтобы обнаружить отключение клиента
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        except Exception:                                # noqa: BLE001
            pass
        finally:
            _ws_clients.discard(websocket)

    return app
