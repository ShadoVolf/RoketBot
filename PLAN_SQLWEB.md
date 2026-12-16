# План: режим «SQL-сервер» — управление Sql-web-client из чата RocketBot

Задача: добавить в RocketBot возможность управлять сервером
[Sql-web-client](https://github.com/ShadoVolf/Sql-web-client/tree/feat/table-designer)
и получать с него данные прямо в чате Rocket.Chat. Доступ к режиму — по
паролю, только у пользователей с ролью «Администратор». Все изменения —
в ветке `feat/sqlweb-integration`.

Архитектура: сервер Sql-web-client не изменяется — бот подключается к его
REST API как клиент (JWT-логин сервисной учёткой, авто-refresh токена).
Новые модули: `sqlweb_client.py` (HTTP-клиент), `sqlweb_service.py` (сессии
и форматирование), команды с префиксом `sql …` в `chat_parser.py` /
`handlers.py`. SQL-команды намеренно НЕ пропускаются через LLM-парсер.

## Статус: выполнено полностью

## Шаги

- [x] **1. Новая ветка** `feat/sqlweb-integration` от `main` — все изменения только здесь.
- [x] **2. Настройки `SQLWEB_*`**
  - `config.py`: SQLWEB_ENABLED, SQLWEB_BASE_URL, SQLWEB_LOGIN/PASSWORD
    (сервисная учётка бота на сервере), SQLWEB_ADMIN_PASSWORD (запасной вход
    без БД), SQLWEB_SESSION_HOURS, SQLWEB_DEFAULT_CONNECTION_ID, таймауты,
    SSL, SQLWEB_PAGE_SIZE / MAX_ROWS_IN_CHAT / CELL_LIMIT;
  - `.env.example`: документированная секция режима;
  - `webapp.py`: ключи добавлены в SETTING_KEYS / SECRET_KEYS / ENV_DEFAULTS —
    редактирование через веб-консоль (пароли маскируются).
- [x] **3. Вход в режим по паролю, только «Администратор»** (`auth_service.py`)
  - `authenticate_admin()`: проверка по таблице пользователей MySQL (как у
    веб-консоли), роль — только `DB_AUTH_ADMIN_ROLE` («Администратор»);
    право `Rocket_Chat_Bot` не принимается;
  - фолбэк без БД: `SQLWEB_ADMIN_PASSWORD` из .env;
  - пароль никуда не пишется (логи/телеметрия — см. шаг 7).
- [x] **4. REST-клиент сервера** (`sqlweb_client.py`)
  - вход `/api/auth/login`, авто-refresh `/api/auth/refresh` при 401,
    повторный вход при отозванной refresh-сессии;
  - подключения (список/карточка/test), базы, таблицы, структура (колонки,
    PK, индексы, DDL), постраничные строки (поиск/сортировка/фильтры),
    изменения строк (updates/inserts/deletes), SQL-запрос, скрипт,
    экспорт xlsx/csv (бинарный ответ), health, query_limits, me, logout;
  - ошибки API `{"error": {code, message}}` -> `SqlWebError` с готовым
    текстом для чата.
- [x] **5. Сервис режима** (`sqlweb_service.py`)
  - сессии чата (user_id -> роль/TTL), лимит неудачных входов (5/мин на логин);
  - выбор подключения: номер из «sql подключения» -> запомненное ->
    `SQLWEB_DEFAULT_CONNECTION_ID` -> единственное;
  - форматирование для чата: моноширинные таблицы с обрезкой ячеек,
    нумерованные подключения, структура с DDL, страницы с подсказкой
    «далее/назад», результаты SELECT и скриптов, диф перед правкой строки;
  - разбор пар `колонка=значение` (NULL/true/false/числа/кавычки);
  - подтверждение опасных операций (confirm-диалог);
  - `mask_password` импортируется из chat_parser (единый источник).
- [x] **6. Грамматика команд** (`chat_parser.py`)
  - `parse_sqlweb()`: префикс `sql`/`скл` — вход/выход/кто, сервер,
    подключения, базы, таблицы (+база/поиск), структура, строки (+стр/искать/
    сорт), далее/назад, найти, запрос, скрипт, добавить/изменить/удалить
    (строки), опустошить, удалить таблицу, экспорт xlsx/csv, help;
  - проверяется в `parse()` первым: SQL-режим не попадает в LLM-фолбэк;
  - `mask_password()`: `sql вход admin ***` для логов и телеметрии;
  - старые команды (спецификации/протоколы/статистика) не задеты.
- [x] **7. Обработчик** (`handlers.py`, `rc_client.py`)
  - `_do_sqlweb()`: гейт доступа (справка и вход — без сессии), диспетчер
    команд, отправка файлов, confirm-диалог через `_pending`
    (`_consume_sql_confirm`: «да»/«нет»/«отмена»);
  - HELP_TEXT дополнен строкой про `sql help`;
  - маскирование пароля: лог разбора запроса, телеметрия engagement,
    превью входящих в `rc_client._preview()`;
  - телеметрия: `intent=sqlweb.<команда>`.
- [x] **8. Автотесты** (`tests_sqlweb.py`, запуск `python tests_sqlweb.py`)
  - заглушка REST API Sql-web-client на localhost (http.server);
  - ~100 проверок: клиент (вход, refresh после 401, все операции, ошибки),
    парсер (все команды + маска + несовпадение со старыми), сервис (сессии,
    лимит попыток, пары значений, форматирование, confirm-поток, фолбэк-вход
    без БД), обработчик (закрытый режим, вход, подтверждения, маска пароля
    в телеметрии); старые тесты `tests_multi_msk.py` / `tests_spec_loadtype.py`
    проходят без изменений.
- [x] **9. Документация** (`README.md`)
  - раздел «SQL-режим: управление Sql-web-client из чата»: доступ,
    таблица команд, настройка .env; строка в общей таблице команд.
- [x] **10. План с отметками** (`PLAN_SQLWEB.md` — этот файл), коммиты по
  шагам, PR `feat/sqlweb-integration` -> `main`.

## Настройка после слияния (что сделать вручную)

1. В Sql-web-client создать сервисную учётку бота (рекомендуется роль `admin`).
2. В .env бота (или через веб-консоль) задать: `SQLWEB_BASE_URL`,
   `SQLWEB_LOGIN`, `SQLWEB_PASSWORD`; при необходимости
   `SQLWEB_ADMIN_PASSWORD` и `SQLWEB_DEFAULT_CONNECTION_ID`.
3. Перезапустить бота; в чате: `sql help` -> `sql вход <логин> <пароль>`.

---

## Этап 11 (итерация 4): все настройки в веб-консоли, дефолты D-0215/admin/admin, сверка с сервером

Задача: вынести ВСЕ настройки режима в веб-интерфейс RocketBot Console,
задать настройки по умолчанию (IP/хост `D-0215`, логин `admin`, пароль
`admin` — начальный администратор, который сервер Sql-web-client создаёт
сам при первом старте) и повторно сверить работу клиента с REST API
сервера `feat/table-designer`.

## Статус: выполнено полностью

## Шаги

- [x] **1. Сверка контрактов с сервером** (маршруты и модели
  `backend/app/{main,api/{auth,connections,tables,queries},models/{auth,tables,queries},services/query_safety}.py`):
  - auth: `POST /api/auth/login {login,password}` -> `{access_token,
    refresh_token, token_type, expires_in, user}` — совпадает с клиентом;
    refresh/logout `{refresh_token}` — совпадает;
  - connections: список/карточка/`test`/`databases`/`tables` — совпадают;
  - tables: `GET .../structure` (columns/PK/indexes/DDL),
    `POST .../rows` (TableReadRequest), `POST .../changes`,
    `POST .../export/{csv|xlsx}` — совпадают;
  - queries: `GET /api/queries/limits`, `POST .../query`,
    `POST .../script` — совпадают; health `{status,app,version,app_env,
    uptime_seconds}` — совпадает.
- [x] **2. Найденные расхождения устранены**:
  - `sqlweb_client.rows`: `page_size` зажимается в 1..500 — у
    `TableReadRequest` сервера стоит `le=500`, иначе HTTP 422;
  - `sqlweb_service.op_query`: читающий SELECT при включённом PDF
    получает `limit = max_rows` сервера (из `GET /api/queries/limits`,
    кэш 5 минут) — раньше результат обрезался `default_limit` сервера
    (500 строк) и полный результат не попадал в PDF; лимит вне
    1..max_rows сервер отклоняет (HTTP 400 `max_rows_exceeded`);
  - `webapp.put_settings`: после сохранения настроек вызывается
    `sqlweb_service.drop_client()` + `reset_limits_cache()` — новая
    учётка/адрес подхватываются без перезапуска (как и было заявлено
    в docs/technical.md, но ранее не выполнялось).
- [x] **3. Дефолты задания** (`config.py`, `webapp.py`, `.env.example`):
  - `SQLWEB_BASE_URL = http://D-0215:8000` (D-0215 — хост сервера,
    8000 — стандартный порт Sql-web-client из config.ini);
  - `SQLWEB_LOGIN = admin`, `SQLWEB_PASSWORD = admin` (bootstrap_admin
    сервера: `admin_initial_password = "admin"`);
  - пустые значения в .env дефолт НЕ отключают; режим целиком
    выключается `SQLWEB_ENABLED=false`.
- [x] **4. Все настройки в веб-интерфейсе** (`static/app.js`,
  `static/index.html`, бэкенд-ключи уже были в `SETTING_KEYS`):
  - новый раздел «SQL-режим: сервер Sql-web-client» — SQLWEB_ENABLED,
    SQLWEB_BASE_URL, SQLWEB_LOGIN, SQLWEB_PASSWORD (секрет),
    SQLWEB_ADMIN_PASSWORD (секрет), SQLWEB_SESSION_HOURS,
    SQLWEB_DEFAULT_CONNECTION_ID, SQLWEB_TIMEOUT, SQLWEB_VERIFY_SSL,
    SQLWEB_CA_BUNDLE;
  - новый раздел «SQL-режим: вывод в чате» — SQLWEB_PAGE_SIZE,
    SQLWEB_MAX_ROWS_IN_CHAT, SQLWEB_CELL_LIMIT;
  - новый раздел «SQL-режим: LLM-помощники и PDF» — SQLWEB_LLM_ENABLED,
    SQLWEB_LLM_SQL, SQLWEB_LLM_MAX_TABLES, SQLWEB_LLM_SCHEMA_LIMIT,
    SQLWEB_QUERY_PDF, SQLWEB_PDF_ROWS_MIN;
  - дополнены существующие разделы: БД — 5 имён таблиц (DB_PSIDATA_TABLE,
    DB_PSIDATA_TEMP_TABLE, DB_SPC_MAP_TABLE, DB_PSIDATA_MAP_TABLE,
    DB_PROTOCOL_HEADER_TABLE), LLM — LLM_TIMEOUT / LLM_TEMPERATURE /
    LLM_MAX_TOKENS.
- [x] **5. Кнопка «Проверить SQL-сервер»** (`webapp.py` endpoint
  `POST /api/settings/test-sqlweb`): GET /api/health -> вход сервисной
  учёткой -> список подключений -> мягкий logout; в отчёте версия
  сервера, роль бота, число подключений; значения берутся из формы
  консоли или .env (пароль из формы или сохранённый/дефолт).
- [x] **6. Автотесты** (`tests_sqlweb.py`, секция [5]): page_size->500,
  SELECT с limit=5000 при PDF, UPDATE без limit, SELECT без limit при
  выключенном PDF, кэш лимитов, ENV_DEFAULTS (D-0215/admin/admin),
  вход в консоль (env-режим) и test-sqlweb (успех + недоступный сервер);
  все наборы (tests_sqlweb, tests_sqlweb_llm, tests_multi_msk,
  tests_spec_loadtype) проходят.
- [x] **7. Документация**: README (дефолты + веб-консоль + кнопка),
  docs/technical.md (дефолты, endpoint test-sqlweb, таблица настроек),
  docs/user_guide.md (раздел «Настройки»), .env.example.

## Сверка «клиент -> сервер» (итог)

| Клиент (RoketBot) | Сервер (Sql-web-client feat/table-designer) | Статус |
| --- | --- | --- |
| POST /api/auth/login {login,password} | LoginRequest -> TokenPairResponse (+user) | совпадает |
| POST /api/auth/refresh / logout {refresh_token} | RefreshRequest | совпадает |
| GET /api/auth/me | MeResponse {id,login,role} | совпадает |
| GET /api/health | {status,app,version,app_env,uptime_seconds} | совпадает |
| GET /api/queries/limits | QueryLimitsResponse | совпадает (+кэш 5 мин) |
| GET /api/connections[/{id}] | ConnectionResponse (+latest_status) | совпадает |
| POST /api/connections/{id}/test | TestConnectionResponse | совпадает |
| GET .../databases, .../tables?database= | list[str], TableItemResponse | совпадает |
| GET .../structure?table=&database= | TableStructureResponse (columns/PK/indexes/ddl) | совпадает |
| POST .../rows (TableReadRequest) | page_size le=500 -> зажат в клиенте | исправлено |
| POST .../changes (updates/inserts/deletes) | TableChangeResponse | совпадает |
| POST .../query (limit/timeout_ms/confirm_no_where) | QueryExecuteResponse; limit в 1..max_rows | limit=max_rows при PDF |
| POST .../script (stop_on_error, confirm_no_where) | ScriptExecuteResponse | совпадает |
| POST .../export/{csv,xlsx} (TableExportRequest) | байтовый ответ | совпадает |
