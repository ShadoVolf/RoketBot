"""Конфигурация RocketBot-сервера.

Порядок приоритетов: переменные окружения > файл .env > значения по умолчанию.

Файл .env кладётся рядом с main.py / rocketbot.exe (см. .env.example).
При запуске из PyInstaller-сборки .env ищется рядом с .exe.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path


def _get_base_dir() -> Path:
    """Папка с .exe (PyInstaller) или с исходниками."""
    if getattr(sys, "frozen", False):
        # Запущено как собранный .exe — берём каталог, где лежит бинарник
        return Path(sys.executable).resolve().parent
    # Обычный запуск из исходников
    return Path(__file__).resolve().parent


_BASE_DIR = _get_base_dir()
# Публичный алиас: используется сервисами (error_log_service, webapp и др.)
BASE_DIR = _BASE_DIR


def _load_dotenv(path: Path) -> None:
    """Мини-загрузчик .env: не переопределяет уже заданные переменные."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


_load_dotenv(_BASE_DIR / ".env")


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _get_table(name: str, default: str) -> str:
    """Имя таблицы из окружения; пустое значение считается «не задано».

    Веб-консоль сохраняет ВСЕ ключи в .env, включая пустые: строка вида
    "DB_PROTOCOL_HEADER_TABLE=" создаёт переменную окружения с пустым
    значением, _get вернёт её вместо default, и в SQL уйдёт пустое имя
    таблицы -> MySQL 1103 "Incorrect table name ''". Поэтому для имён
    таблиц пустое значение перекрывается значением по умолчанию.
    """
    return _get(name) or default


def _get_int(name: str, default: int) -> int:
    try:
        return int(_get(name, str(default)))
    except ValueError:
        return default


def _get_float(name: str, default: float) -> float:
    try:
        return float(_get(name, str(default)).replace(",", "."))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    # --- Rocket.Chat -------------------------------------------------------
    rc_url: str = _get("RC_URL", "https://rc.morion.com.ru")
    rc_bot_user: str = _get("RC_BOT_USER")
    rc_bot_password: str = _get("RC_BOT_PASSWORD")
    poll_interval: float = float(_get_int("RC_POLL_INTERVAL", 2))
    # Проверка SSL-сертификата сервера: true/false или путь к CA-бандлу
    # (корпоративный корневой сертификат), см. RC_VERIFY_SSL / RC_CA_BUNDLE.
    rc_ca_bundle: str = _get("RC_CA_BUNDLE")
    rc_verify_ssl: bool = _get("RC_VERIFY_SSL", "true").lower() not in (
        "0", "false", "no", "off")
    # Канал, куда бот пишет о готовности при старте (пусто = не писать)
    startup_channel: str = _get("RC_STARTUP_CHANNEL", "PKRF_Data")

    # --- БД (MySQL, как в DashBoard_New) ------------------------------------
    # Пустой DB_URL (после сохранения настроек через веб-консоль в .env
    # попадает строка "DB_URL=") не должен перекрывать сборку строки
    # подключения из отдельных переменных DB_HOST/DB_USER/...
    db_url: str = _get("DB_URL") or (
        "mysql+pymysql://{user}:{password}@{host}:{port}/{db}?charset=utf8mb4"
    ).format(
        user=_get("DB_USER", "root"),
        password=_get("DB_PASSWORD", ""),
        host=_get("DB_HOST", "127.0.0.1"),
        port=_get("DB_PORT", "3306"),
        db=_get("DB_NAME", "resonator"),
    )

    # --- Схема данных (при несовпадении имён таблиц правится здесь/в .env) --
    # Имена таблиц читаются через _get_table: пустое значение в .env
    # (строка "DB_..._TABLE=" из веб-консоли) не перекрывает default —
    # иначе в SQL уходит пустое имя таблицы (MySQL 1103).
    psidata_table: str = _get_table("DB_PSIDATA_TABLE", "psidata")
    psidata_temp_table: str = _get_table("DB_PSIDATA_TEMP_TABLE", "psidatatemp")
    # алиас, используемый protocol_service.load_temperatures
    psidatatemp_table: str = psidata_temp_table
    spec_table: str = _get_table("DB_SPEC_TABLE", "specification")
    spc_map_table: str = _get_table("DB_SPC_MAP_TABLE", "spc_map_table")
    psidata_map_table: str = _get_table("DB_PSIDATA_MAP_TABLE", "psidata_map_table")
    protocol_header_table: str = _get_table(
        "DB_PROTOCOL_HEADER_TABLE", "psi_measure_protokol_id")

    # --- Веб-консоль (Web UI) ------------------------------------------------
    # Собственный HTTP-сервер консоли запускается автоматически вместе с ботом
    # (main.py / rocketbot.exe). Выключить: WEB_UI_ENABLED=false
    web_ui_enabled: bool = _get("WEB_UI_ENABLED", "true").lower() not in (
        "0", "false", "no", "off")
    web_ui_host: str = _get("WEB_UI_HOST", "0.0.0.0")
    web_ui_port: int = _get_int("WEB_UI_PORT", 3000)
    # Локальная SQLite-БД телеметрии (фолбэк, когда MySQL недоступен)
    telemetry_db_path: str = _get(
        "TELEMETRY_DB_PATH", str(_BASE_DIR / "data" / "rocketbot_telemetry.db"))

    # --- LLM: AI-разбор команд (как модуль Assistant в DashBoard_New) ---------
    # OpenAI-совместимый API (LM Studio). false = только детерминированный парсер.
    llm_enabled: bool = _get("LLM_ENABLED", "true").lower() not in (
        "0", "false", "no", "off")
    llm_base_url: str = _get("LLM_BASE_URL", "http://172.16.36.76:1234")
    llm_model: str = _get("LLM_MODEL", "google/gemma-4-e4b-it")
    llm_api_key: str = _get("LLM_API_KEY")
    llm_timeout: float = _get_float("LLM_TIMEOUT", 60.0)
    llm_temperature: float = _get_float("LLM_TEMPERATURE", 0.2)
    llm_max_tokens: int = _get_int("LLM_MAX_TOKENS", 512)

    # --- Sql-web-client: управление сервером БД из чата ----------------------
    # REST API сервера Sql-web-client (ветка feat/table-designer). Бот входит
    # сервисной учёткой (SQLWEB_LOGIN/SQLWEB_PASSWORD) и держит пару JWT
    # (access+refresh) с автоматическим обновлением.
    # Дефолты (задание 4): сервер D-0215:8000, учётка admin/admin — это
    # начальный администратор, который сервер Sql-web-client создаёт сам при
    # первом старте (bootstrap_admin: admin_initial_password = "admin").
    # Пустое значение в .env НЕ выключает дефолт (режим работает с D-0215);
    # отключить режим целиком: SQLWEB_ENABLED=false.
    sqlweb_enabled: bool = _get("SQLWEB_ENABLED", "true").lower() not in (
        "0", "false", "no", "off")
    sqlweb_base_url: str = _get("SQLWEB_BASE_URL") or "http://D-0215:8000"
    sqlweb_login: str = _get("SQLWEB_LOGIN") or "admin"
    sqlweb_password: str = _get("SQLWEB_PASSWORD") or "admin"
    # Запасной пароль входа в режим SQL в чате, когда таблица пользователей
    # MySQL недоступна (аналог WEB_UI_PASSWORD веб-консоли). Логин при этом
    # не проверяется, роль считается «Администратор (локальный доступ)».
    sqlweb_admin_password: str = _get("SQLWEB_ADMIN_PASSWORD")
    # Сколько часов живёт сессия входа в режим SQL в чате
    sqlweb_session_hours: float = _get_float("SQLWEB_SESSION_HOURS", 4.0)
    # Подключение Sql-web-client по умолчанию (ID из «sql подключения»;
    # 0 = бот сам предложит список, когда подключений несколько)
    sqlweb_default_connection: int = _get_int("SQLWEB_DEFAULT_CONNECTION_ID", 0)
    # Таймауты и SSL (HTTP-запросы к Sql-web-client)
    sqlweb_timeout: float = _get_float("SQLWEB_TIMEOUT", 30.0)
    sqlweb_verify_ssl: bool = _get("SQLWEB_VERIFY_SSL", "true").lower() not in (
        "0", "false", "no", "off")
    sqlweb_ca_bundle: str = _get("SQLWEB_CA_BUNDLE")
    # Постраничный просмотр таблиц и лимиты вывода в чат
    sqlweb_page_size: int = _get_int("SQLWEB_PAGE_SIZE", 10)
    sqlweb_max_rows_in_chat: int = _get_int("SQLWEB_MAX_ROWS_IN_CHAT", 25)
    # Ширина ячейки таблицы в чате (символы; значение обрезается)
    sqlweb_cell_limit: int = _get_int("SQLWEB_CELL_LIMIT", 24)

    # --- Sql-web-client: LLM-помощники (каждая функция отключается отдельно) --
    # 1) LLM-разбор естественных фраз вошедшего администратора: бот переводит
    #    фразу («покажи таблицы базы resonator») в команду режима «sql …».
    #    Работает только при активной сессии SQL-режима, когда детерминированный
    #    парсер не распознал сообщение. Требует LLM_ENABLED=true.
    #    Выключить: SQLWEB_LLM_ENABLED=false
    sqlweb_llm_enabled: bool = _get("SQLWEB_LLM_ENABLED", "true").lower() not in (
        "0", "false", "no", "off")
    # 2) LLM сама пишет SQL по описанию: команда `sql ai <фраза>`. SELECT
    #    выполняется сразу, изменяющие операторы — как обычно, после
    #    подтверждения «да». Выключить: SQLWEB_LLM_SQL=false
    sqlweb_llm_sql: bool = _get("SQLWEB_LLM_SQL", "true").lower() not in (
        "0", "false", "no", "off")
    # Сколько имен таблиц отдавать LLM в контекст схемы (защита от больших БД)
    sqlweb_llm_max_tables: int = _get_int("SQLWEB_LLM_MAX_TABLES", 40)
    # Для скольких упомянутых во фразе таблиц запрашивать колонки/PK
    sqlweb_llm_schema_limit: int = _get_int("SQLWEB_LLM_SCHEMA_LIMIT", 3)

    # --- Sql-web-client: большие выборки SELECT -> PDF ------------------------
    # Когда результат запроса не меньше SQLWEB_PDF_ROWS_MIN строк, полный
    # результат уходит в чат PDF-файлом (в чате остаётся превью первых строк).
    # Выключить: SQLWEB_QUERY_PDF=false
    sqlweb_query_pdf: bool = _get("SQLWEB_QUERY_PDF", "true").lower() not in (
        "0", "false", "no", "off")
    # Порог строк результата, начиная с которого результат уходит в PDF
    sqlweb_pdf_rows_min: int = _get_int("SQLWEB_PDF_ROWS_MIN", 50)

    # --- Sql-web-client: сценарии, графики, статистика -----------------------
    # Именованные SQL-шаблоны с параметрами (`sql сценарий …`), графики /
    # гистограммы / плотность распределения и статистика по данным SELECT
    # (`sql график|гистограмма|плотность|статистика …`). Значения параметров
    # подставляются и экранируются на стороне бота.
    # Выключить всё сразу: SQLWEB_SCENARIOS_ENABLED=false
    sqlweb_scenarios_enabled: bool = _get(
        "SQLWEB_SCENARIOS_ENABLED", "true").lower() not in (
        "0", "false", "no", "off")
    # Файл хранилища сценариев (JSON; по умолчанию
    # data/sqlweb_scenarios.json рядом с main.py / .exe)
    sqlweb_scenarios_file: str = _get("SQLWEB_SCENARIOS_FILE")

    # --- Documentation_Editor: сервер документации из чата --------------------
    # REST API сервера https://github.com/ShadoVolf/Documentation_Editor.
    # Вход сервисной учёткой (DOCSWEB_LOGIN/DOCSWEB_PASSWORD) — cookie-сеанс
    # de_session; все команды бота идут от её имени.
    # Дефолт ВЫключен: адрес сервера Documentation_Editor зависит от деплоя
    # (сервер слушает 127.0.0.1 на свободном порте, по умолчанию 8097).
    # Включить: DOCSWEB_ENABLED=true + DOCSWEB_BASE_URL=http://<хост>:<порт>.
    docsweb_enabled: bool = _get("DOCSWEB_ENABLED", "false").lower() in (
        "1", "true", "yes", "on")
    docsweb_base_url: str = _get("DOCSWEB_BASE_URL") or "http://127.0.0.1:8097"
    docsweb_login: str = _get("DOCSWEB_LOGIN") or "admin"
    docsweb_password: str = _get("DOCSWEB_PASSWORD") or "admin"
    # Запасной пароль входа в режим документации в чате, когда таблица
    # пользователей MySQL недоступна (аналог SQLWEB_ADMIN_PASSWORD).
    # Логин при этом не проверяется, роль считается локальным администратором.
    docsweb_admin_password: str = _get("DOCSWEB_ADMIN_PASSWORD")
    # Сколько часов живёт сессия входа в режим документации в чате
    docsweb_session_hours: float = _get_float("DOCSWEB_SESSION_HOURS", 4.0)
    # Таймауты и SSL (HTTP-запросы к Documentation_Editor)
    docsweb_timeout: float = _get_float("DOCSWEB_TIMEOUT", 30.0)
    docsweb_verify_ssl: bool = _get("DOCSWEB_VERIFY_SSL", "true").lower() not in (
        "0", "false", "no", "off")
    docsweb_ca_bundle: str = _get("DOCSWEB_CA_BUNDLE")
    # Сохранение команд режима (docsweb_commands.py, JSON-файл):
    # именованные команды с параметрами $1..$N / $имя
    docsweb_commands_enabled: bool = _get(
        "DOCSWEB_COMMANDS_ENABLED", "true").lower() not in (
        "0", "false", "no", "off")
    # Файл хранилища команд (JSON; по умолчанию data/docsweb_commands.json
    # рядом с main.py / .exe)
    docsweb_commands_file: str = _get("DOCSWEB_COMMANDS_FILE")
    # Статей в списке / ревизий на страницу, выводимых прямо в чат
    docsweb_list_limit: int = _get_int("DOCSWEB_LIST_LIMIT", 30)
    docsweb_rev_limit: int = _get_int("DOCSWEB_REV_LIMIT", 20)
    # Порог символов текста статьи, начиная с которого полный текст уходит
    # PDF-файлом (в чате — превью)
    docsweb_pdf_chars_min: int = _get_int("DOCSWEB_PDF_CHARS_MIN", 1200)

    # --- Main: состояние установок W2200 и скриншоты -------------------------
    # Таблицы журналов сервера Main (ветка w2200-status-screens; заполняет
    # клиент JavaSync_New цикл ScreenShotSync, см. W2200Status.java):
    #   w2200_status  — состояние камер (RUN/STOP, температуры, тревоги);
    #   w2200_screens — метаданные скриншотов (PNG лежат на диске сервера).
    # Бот читает их напрямую из MySQL (как остальные таблицы) — команды
    # `w2200` / `скрин <№ установки>` работают без пароля в чате.
    w2200_status_table: str = _get_table("DB_W2200_STATUS_TABLE", "w2200_status")
    w2200_screens_table: str = _get_table("DB_W2200_SCREENS_TABLE", "w2200_screens")
    # справочник установок сервера Main (Serial -> Program_ID) и машин
    program_options_table: str = _get_table(
        "DB_PROGRAM_OPTIONS_TABLE", "Program_Options_ID")
    machines_table: str = _get_table("DB_MACHINES_TABLE", "machines")
    # Свежесть последней записи камеры, минут (как FRESH_MINUTES w2200Data.jsp)
    w2200_fresh_minutes: float = _get_float("W2200_FRESH_MINUTES", 30.0)
    # Сколько последних строк w2200_status/w2200_screens читать за один запрос
    # (как STATUS_LIMIT/SCREENS_LIMIT в w2200Data.jsp)
    w2200_status_limit: int = _get_int("W2200_STATUS_LIMIT", 600)
    w2200_screens_limit: int = _get_int("W2200_SCREENS_LIMIT", 60)

    # --- Main: серверы приложений (получение PNG-скриншотов) ------------------
    # Скриншот лежит на диске сервера приложений Main и отдаётся порталом
    # (w2200Shot.jsp?ID=..), страница требует входа. АДРЕСА СЕРВЕРОВ
    # БЕРУТСЯ ИЗ ТАБЛИЦЫ serverlist БД БОТА АВТОМАТИЧЕСКИ: тип Application
    # (в таблице пишется 'Aplication'), Active=1 И Online=1 — как
    # Servers.listServers("Aplication") на портале Main; PNG ищется на ВСЕХ
    # серверах по очереди, отдаёт тот, у которого файл есть.
    # MAIN_BASE_URL — запасной одиночный адрес, если таблицы serverlist
    # нет (или она пуста). Бот входит сам:
    #   1) сервисная учётка MAIN_LOGIN/MAIN_PASSWORD из .env (Login — ID
    #      пользователя из таблицы «пользователи», как в форме входа);
    #   2) пусто — АВТОВХОД: учётка берётся из таблицы «пользователи»
    #      напрямую (ID+Password, доступ с AccessLevel <= 10) — тот же
    #      приём, что автовход web-интерфейсов psiInstallations.jsp.
    # Пароль в чат вводить НЕ нужно (MAIN_AUTOLOGIN=false отключает п.2).
    # Ни serverlist, ни MAIN_BASE_URL -> команда «скрин» показывает
    # метаданные из БД без PNG-картинки.
    main_base_url: str = _get("MAIN_BASE_URL")
    main_login: str = _get("MAIN_LOGIN")
    main_password: str = _get("MAIN_PASSWORD")
    main_autologin: bool = _get("MAIN_AUTOLOGIN", "true").lower() not in (
        "0", "false", "no", "off")
    main_timeout: float = _get_float("MAIN_TIMEOUT", 30.0)
    main_verify_ssl: bool = _get("MAIN_VERIFY_SSL", "true").lower() not in (
        "0", "false", "no", "off")
    main_ca_bundle: str = _get("MAIN_CA_BUNDLE")
    # Таблица адресов серверов приложений (serverlist в дампе БД; в коде
    # Main используется написание ServerList — при ошибке читаются оба)
    main_serverlist_table: str = _get_table("MAIN_SERVERLIST_TABLE",
                                           "serverlist")
    # схема URL для серверов из serverlist (портал за HTTPS-прокси — https)
    main_server_scheme: str = _get("MAIN_SERVER_SCHEME", "http").strip() \
        or "http"
    # таймаут запроса к ОДНОМУ серверу при переборе (зависший сервер не
    # должен задерживать проверку остальных; MAIN_TIMEOUT — одиночный адрес)
    main_servers_timeout: float = _get_float("MAIN_SERVERS_TIMEOUT", 10.0)

    # --- Прочее -------------------------------------------------------------
    # Пустое значение (строка "BOT_REPORTS_DIR=" из веб-консоли) — откат
    # к папке reports рядом с main.py / .exe, а не к cwd процесса.
    reports_dir: Path = Path(
        _get("BOT_REPORTS_DIR") or str(_BASE_DIR / "reports"))
    log_level: str = _get("BOT_LOG_LEVEL", "INFO")
    max_rows_in_chat: int = _get_int("BOT_MAX_ROWS_IN_CHAT", 60)
    pdf_font_dirs: tuple = field(
        default_factory=lambda: tuple(
            p
            for p in (
                # пустое значение — откат к fonts/ рядом с main.py / .exe
                _get("BOT_FONTS_DIR") or str(_BASE_DIR / "fonts"),
                "/usr/share/fonts/truetype/dejavu",
                "/usr/share/fonts/dejavu",
                "/Library/Fonts",
                "C:/Windows/Fonts",
            )
            if p
        )
    )


SETTINGS = Settings()
