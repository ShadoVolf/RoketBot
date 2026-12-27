# RocketBot — техническая документация

> Версия документа: 1.1 (декабрь 2026). Ветка: `feat/w2200-status-screens`.
> Руководство для конечных пользователей вынесено в отдельный файл:
> [Руководство пользователя](user_guide.md).

## Содержание

1. [Общие сведения](#1-общие-сведения)
2. [Архитектура системы](#2-архитектура-системы)
3. [Модули проекта](#3-модули-проекта)
4. [Поток обработки сообщения](#4-поток-обработки-сообщения)
5. [Работа с данными](#5-работа-с-данными)
6. [LLM-интеграция](#6-llm-интеграция)
7. [Режим SQL (Sql-web-client)](#7-режим-sql-sql-web-client)
8. [Режим документации (Documentation_Editor)](#8-режим-документации-documentation_editor)
9. [Веб-консоль](#9-веб-консоль)
10. [HTTP-сервер оповещений (alert_server)](#10-http-сервер-оповещений-alert_server)
11. [Установки W2200: состояние и скриншоты](#11-установки-w2200-состояние-и-скриншоты)
12. [Конфигурация (.env)](#12-конфигурация-env)
13. [Модель безопасности](#13-модель-безопасности)
14. [Развёртывание](#14-развёртывание)
15. [Тестирование](#15-тестирование)
16. [Логирование и диагностика](#16-логирование-и-диагностика)
17. [Типовые сценарии сопровождения](#17-типовые-сценарии-сопровождения)

---

## 1. Общие сведения

### 1.1. Назначение

RocketBot — автономный сервер-ассистент для [Rocket.Chat](https://rocket.chat),
реализующий часть функционала ассистента проекта DashBoard_New (модуль
Assistant). Бот принимает запросы в личных чатах, читает производственную
MySQL-БД и возвращает ответ в чат: таблицы спецификаций, температурные
интервалы, протоколы измерений в PDF, статистику с графиками, а также
управляет сервером [Sql-web-client](https://github.com/ShadoVolf/Sql-web-client)
в режиме SQL. Вместе с ботом запускается веб-консоль администратора и
HTTP-сервер оповещений от оборудования.

Бот **только читает** производственную БД (specification/psidata и связанные
таблицы). Изменение данных возможно исключительно через режим SQL
(Sql-web-client) — по явной команде администратора с подтверждением.

### 1.2. Состав поставки

| Компонент | Файл(ы) | Назначение |
| --- | --- | --- |
| Сервер бота | `main.py`, `bot_manager.py` | Точка входа, жизненный цикл |
| Веб-консоль | `webapp.py`, `static/`, `auth_service.py` | REST API + WebSocket + HTML/JS/CSS |
| Клиент Rocket.Chat | `rc_client.py` | REST API, polling, upload файлов |
| Разбор команд | `chat_parser.py`, `ai_parser.py`, `llm_client.py` | Детерминированный + AI-разбор |
| Режим SQL | `sqlweb_client.py`, `sqlweb_service.py`, `sqlweb_llm.py` | Интеграция с Sql-web-client |
| Сценарии/графики SQL | `sqlweb_scenarios.py`, `sqlweb_charts.py`, `sqlweb_stats.py` | SQL-шаблоны с параметрами, графики, статистика |
| Сервисы данных | `spec_service.py`, `interval_service.py`, `protocol_service.py`, `stats_service.py`, `spec_resolver.py`, `graph_service.py` | Выборки и расчёты |
| PDF и графики | `pdf_render.py` | reportlab + matplotlib |
| Телеметрия | `error_log_service.py` | Ошибки и метрики активности |
| Alert-сервер | `alert_server.py` | HTTP → канал Rocket.Chat |
| Конфигурация | `config.py`, `.env.example` | Настройки из окружения |

### 1.3. Требования

* Python **3.10+** (Docker-образ собирается на 3.12-slim);
* зависимости из `requirements.txt`: `requests`, `SQLAlchemy`, `PyMySQL`,
  `cryptography`, `reportlab`, `PyMuPDF` (запасная отправка PDF
  страницами-картинками), `qrcode`, `matplotlib`, `fastapi`,
  `uvicorn[standard]`, `psutil`;
* доступ к серверу Rocket.Chat (REST API `/api/v1/*`);
* доступ к MySQL с производственной БД (права `SELECT`);
* для режима SQL — работающий сервер Sql-web-client (ветка
  `feat/table-designer`) и сервисная учётка в нём;
* для LLM-функций — OpenAI-совместимый сервер (LM Studio), заданный в
  `LLM_BASE_URL`;
* шрифты DejaVu (поставляются в `fonts/`) — без них в PDF появятся «?»
  вместо кириллицы.

Внешние SDK не используются: клиент Rocket.Chat и клиент Sql-web-client
написаны на `requests` напрямую.

---

## 2. Архитектура системы

### 2.1. Компонентная схема

```
                         ┌──────────────────────────────────────────────┐
                         │                 main.py                      │
                         │   (uvicorn в главном потоке, SIGINT/SIGTERM) │
                         └───────────────┬──────────────────────────────┘
                                         │
        ┌────────────────────────────────┼──────────────────────────────┐
        │                                │                              │
┌───────▼────────┐              ┌────────▼─────────┐           ┌────────▼─────────┐
│  Бот (поток)   │              │  Веб-консоль     │           │  Alert-сервер    │
│ bot_manager.py │              │ webapp.py        │           │ alert_server.py  │
│ rc_client.py   │              │ FastAPI+uvicorn  │           │ (процесс/поток)  │
│ handlers.py    │              │ static/          │           │ POST /alert      │
└───────┬────────┘              └────────┬─────────┘           └────────┬─────────┘
        │                                │                              │
        │                     REST API /api/*, WebSocket /ws            │
        │                                │                              │
        ▼                                ▼                              ▼
┌──────────────┐   ┌───────────────┐   ┌──────────────┐        ┌──────────────┐
│ Rocket.Chat  │   │  MySQL (БД    │   │ Sql-web-     │        │ Rocket.Chat  │
│ REST API     │   │  DashBoard_   │   │ client REST  │        │ (канал)      │
│ polling 2 c  │   │  New) + SQLite│   │ API + JWT    │        │              │
└──────────────┘   └───────────────┘   └──────┬───────┘        └──────────────┘
                                              │
                                      ┌───────▼───────┐
                                      │ СУБД сервера  │
                                      │ (MySQL и др.) │
                                      └───────────────┘

  LLM (LLM_BASE_URL, OpenAI-совместимый /v1/chat/completions) подключается
  по требованию: ai_parser (фолбэк-разбор), sqlweb_llm (фразы + sql ai).
```

### 2.2. Слои

1. **Транспорт** (`rc_client.py`) — polling REST API Rocket.Chat с интервалом
   `RC_POLL_INTERVAL` (по умолчанию 2 с). Входящие читаются только из
   личных чатов (`im.list` + `im.history`); каналы не опрашиваются, бот их
   только пишет (`chat.postMessage`). Файлы загружаются двухшагово
   (`rooms.media` → `rooms.mediaConfirm`). Есть защита от циклов: бот помнит
   500 последних своих сообщений и не реагирует на них.
2. **Маршрутизация** (`handlers.py`, класс `CommandHandler`) — дедупликация
   входящих по `_id` (память 500 сообщений), диалоги выбора из списка и
   подтверждений (`_pending` по room_id), вызов сервисов, отправка ответов
   (`send_long` режет длинные тексты на части по 3500 символов), телеметрия.
3. **Разбор** (`chat_parser.py`) — детерминированная грамматика. Команды
   SQL-режима (`parse_sqlweb`) проверяются первыми и никогда не попадают в
   LLM-фолбэк. Затем общие команды (спецификации, интервалы, протоколы,
   статистика, ТЧХ, help). Нераспознанное уходит в `ai_parser` (LLM), а для
   вошедших в SQL-режим — сначала в `sqlweb_llm.parse_command` (фразы
   SQL-режима).
4. **Сервисы** — бизнес-логика без состояния чата: выборки из БД, расчёт
   статистики, сборка таблиц и PDF. Каждый возвращает словарь
   `{'ok': bool, 'msg': str, ...}` и никогда не бросает исключений наружу
   при недоступной БД.
5. **Представление** (`pdf_render.py`) — таблицы чата выводятся
   моноширинным блоком в код-блоке (Rocket.Chat не схлопывает пробелы),
   большие таблицы — PDF-файлом в чат.
6. **Конфигурация** (`config.py`) — frozen-dataclass `SETTINGS`; приоритет:
   переменные окружения > `.env` (мини-загрузчик, не переопределяет уже
   заданные) > значения по умолчанию. `.env` ищется рядом с `main.py` или
   с бинарником PyInstaller (`BASE_DIR`).

### 2.3. Многопоточность и процессы

* `main.py` запускает uvicorn в главном потоке (сигналы SIGINT/SIGTERM
  обрабатываются до старта серверов), бот — в фоновом потоке
  `BotManager._bot_loop`.
* `--no-web-ui` / `WEB_UI_ENABLED=false` — режим совместимости: только
  поток бота.
* Alert-сервер может работать отдельным процессом (`python alert_server.py`)
  или потоком внутри приложения (кнопка «Alert-сервер» в веб-консоли,
  `POST /api/alert-server/start`).
* Обработчики сигналов ставятся до открытия портов, чтобы ранний SIGINT не
  убил процесс между «порты открыты» и «обработчики установлены».

---

## 3. Модули проекта

### 3.1. `main.py`

Точка входа. Аргументы:

| Аргумент | Действие |
| --- | --- |
| `--check` | Диагностика окружения (Rocket.Chat + БД + шрифты) и выход; код 0 — всё в порядке (`bot_manager.run_diagnostics_check`) |
| `--no-web-ui` | Запуск без веб-консоли |
| `--web-host HOST` | Переопределяет `WEB_UI_HOST` |
| `--web-port PORT` | Переопределяет `WEB_UI_PORT` |

### 3.2. `bot_manager.py`

Менеджер жизненного цикла (синглтон `MANAGER`):

* `start_bot / stop_bot / restart_bot` — управление потоком цикла бота;
* `RingBufferHandler` — кольцевой буфер логов (доступен консоли через
  `GET /api/logs`);
* `subscribe / broadcast` — pub/sub событий для WebSocket `/ws` (логи,
  статус, телеметрия; интервал телеметрии 2 с — `TELEMETRY_INTERVAL_SEC`);
* `collect_system_sample / system_snapshot` — системные метрики через
  `psutil` (CPU/RAM) с fallback-оценкой памяти без psutil;
* `run_diagnostics_check` — проверка Rocket.Chat, БД, шрифтов (используется
  `--check` и `POST /api/bot/check`).

### 3.3. `rc_client.py`

Клиент REST API Rocket.Chat без внешних SDK:

* вход `POST /api/v1/login`, при истечении токена — `relogin`;
* `poll()` — личные чаты: `im.list` + `im.history` (страница 50 сообщений),
  курсор по времени сообщений; свои сообщения пропускаются по памяти
  `OWN_MEMORY = 500`;
* `send_message` / `send_to_channel` — `chat.postMessage`;
* `send_long` — отправка длинного текста частями по 3500 символов
  (разрыв по строкам);
* `upload_file` — двухшаговая загрузка: `POST /api/v1/rooms.media/<room_id>`
  + `POST /api/v1/rooms.mediaConfirm/<room_id>/<file_id>`;
* `Incoming` — dataclass входящего сообщения (room_id, room_type
  'dm'/'channel'/'group', username, text, msg_id и др.);
* SSL: `RC_VERIFY_SSL` / `RC_CA_BUNDLE` (корпоративный корневой сертификат).

### 3.4. `chat_parser.py`

Детерминированный парсер. `parse(text)` возвращает `{'intent': ..., 'params': {...}}`
или `None`. Порядок разбора:

1. `parse_sqlweb(text)` — префикс `sql`/`скл`; проверяется первым,
   чтобы SQL-команды не попали в LLM-фолбэк;
1a. `parse_docsweb(text)` — префикс `док`/`docs`/`документация`; тот же
   принцип — сразу за SQL-режимом, в LLM-фолбэк не попадает;
2. `help`;
3. статистика (`stat`), интервалы (`intervals`, `interval_list`),
   спецификации (`spec_show`, `spec_list`), протоколы (`protocol_pdf`,
   `protocol_info`, `protocol_search`), ТЧХ (`tchx`).

Ключевые функции: `extract_msk_list` (несколько МСК, до 10), `parse_numbers_input`
(номера резонаторов, диапазоны `JN4450-JN4455`), `_extract_period` (периоды:
`за 2024`, `за 01.2024-06.2024`, `за январь 2025`, `за последние 30 дней`),
`mask_password` (`sql вход admin ***`) и `mask_docsweb_password`
(`док вход admin ***`) — маскирование паролей для логов и телеметрии. Неопознанная команда SQL-режима (`sql <мусор>`)
возвращает справку, а не ошибку.

### 3.5. `ai_parser.py` и `llm_client.py`

Фолбэк-разбор свободных формулировок (аналог `nl_query` в Assistant):

* `llm_client.chat(messages, temperature, max_tokens)` — POST
  `/v1/chat/completions` (OpenAI-совместимый, LM Studio). При HTTP 400 с
  упоминанием `response_format`/ролей запрос повторяется без поля `model`.
  `_clean` срезает служебные теги reasoning-моделей (`<think>`, `<|...|>`).
  `check_available` — GET `/v1/models` (используется веб-консолью);
* `ai_parser.parse(text)` — системный промпт требует строгий JSON
  `{"intent", "params"}`; `_extract_json` вырезает JSON из ответа,
  `_coerce_params` приводит типы и фильтрует параметры по интенту.
  При недоступности LLM бот продолжает работать на точных командах.

### 3.6. Сервисы данных

| Модуль | Ответственность |
| --- | --- |
| `spec_resolver.py` | Нормализация кода спецификации (кириллица/латиница, запятая/точка), разрешение по имени/части имени, regex `SPEC_MODEL_RE` |
| `spec_service.py` | Таблица норм: `specification` + `spc_map_table` (Use/Min/Max), тип измерения (LoadType), нагрузочная ёмкость (Loadvalue), нормы нежелательных резонансов (Spur_F_i/Rsp_i) и фазовых шумов (Shum*) |
| `interval_service.py` | Температурные интервалы: `temperatureprofile` + `profiledata`, поля Profile/IntervalName спецификации |
| `protocol_service.py` | Поиск протоколов (`psi_measure_protokol_id`, `psi_protokol_archive`), сбор измерений из `psidata` (Parameter → Field через `psidata_map_table`), `search_msk_fuzzy` — устойчивый к написанию поиск МСК (тире/пробелы/точки, хвостовые `*`) |
| `stats_service.py` | Статистика измерений: N, годные/брак по Min/Max, мин/макс, среднее, медиана, СтОткл, выбросы IQR (1.5×); несколько МСК (общая/раздельная сводка), по номерам, по типу за период; `compute_stats` + `format_stats_message` |
| `graph_service.py` | Графики ТЧХ (F со сдвигом к T_ref=Tnastr) и R по `psidatatemp`; аппроксимация — полином степени `polinom` из спецификации; аналог ResonatorGraph |
| `docsweb_client.py` | HTTP-клиент REST API сервера документации Documentation_Editor: cookie-сеансы `de_session`, повторный вход после 401, программы/статьи/ревизии/история/экспорт |
| `docsweb_service.py` | Режим документации в чате: права (роль «Администратор»), сессии, форматирование, confirm-поток опасных операций (аналог `sqlweb_service`) |
| `docsweb_commands.py` | Сохранённые команды режима документации: именованные шаблоны команд с параметрами `$1`/`$имя`, JSON-хранилище |
| `w2200_service.py` | Состояние установок ПСИ W2200: `w2200_status`/`w2200_screens`/`Program_Options_ID`/`machines` (только чтение, как w2200Data.jsp сервера Main): последняя запись каждой камеры, свежесть, разрешение установки (серийный/ID/IP), форматирование |
| `main_client.py` | HTTP-клиент серверов приложений Main: адреса из таблицы `serverlist` БД (тип Application, Active=1, Online=1; запасной `MAIN_BASE_URL`), вход POST /CheckUser, поиск PNG `w2200Shot.jsp?ID=..` на ВСЕХ серверах по очереди, повторный вход после 401 |

### 3.7. `pdf_render.py`

Единая точка генерации PDF (reportlab) и графиков (matplotlib):

| Функция | Документ |
| --- | --- |
| `spec_pdf` | Таблица норм спецификации |
| `protocol_pdf` | Протокол измерений: шапка с QR-кодом замера, таблица, подсветка брака |
| `tchx_pdf` / `tchx_chart_png` | Отчёт ТЧХ + PNG-график для чата |
| `stats_pdf` / `density_chart_png` | PDF-отчёт статистики: шапка, таблица по разделам, графики плотности (гистограмма + KDE, пунктиром нормы Min/Max) |
| `query_pdf` | Результат SQL-SELECT: ландшафт A4, реквизиты (SQL, подключение, строки, длительность), `repeatRows=1` (повтор заголовка на страницах), экранирование значений, обрезка ячейки до 400 символов, шрифт мельче при большом числе колонок |
| `pdf_pages_png` | Запасная отправка: PDF → PNG-страницы (PyMuPDF), если upload файла в Rocket.Chat не прошёл |

Шрифты регистрируются из `BOT_FONTS_DIR` (по умолчанию `fonts/` рядом с
`main.py`) и системных каталогов DejaVu.

### 3.8. `error_log_service.py`

Журнал ошибок и метрики активности. Два хранилища с автоматическим выбором:

* **MySQL** — таблицы `bot_error_logs` и `bot_engagement_events` в основной БД;
* **SQLite** (фолбэк, `data/rocketbot_telemetry.db`) — когда MySQL
  недоступна; движок выбирается в `_active_engine()`, приложение работает
  в любых условиях.

События: `log_error` (ошибки с уровнем, source, контекстом), `log_engagement`
(каждая команда бота: пользователь, intent, время отклика, success,
used_llm — источник раздела «Метрики» веб-консоли). Метрики
`get_engagement_metrics` — команды по интентам, средний отклик, доля LLM,
топ пользователей, почасовая динамика за 24 ч.

### 3.9. `config.py`

Все ключи `.env` собраны в frozen-dataclass `SETTINGS`. Особенности:

* `_get_table` — пустое значение имени таблицы (строка `DB_..._TABLE=` из
  веб-консоли) не перекрывает default, иначе MySQL вернула бы ошибку 1103
  «Incorrect table name ''»;
* `db_url` строится из `DB_*`-переменных, если `DB_URL` не задан (пустая
  `DB_URL=` из веб-консоли не ломает сборку);
* `BASE_DIR` — каталог с `main.py` или с бинарником PyInstaller
  (`sys.frozen`);
* `reports_dir` — пустое значение откатывается к `BASE_DIR/reports`,
  а не к cwd процесса.

---

## 4. Поток обработки сообщения

```
Rocket.Chat (im.history, polling 2 c)
   │  Incoming (только личные чаты)
   ▼
CommandHandler.handle
   │  1. дедупликация по msg_id (_seen_ids, память 500)
   │  2. срез @упоминания, лог запроса с mask_password
   ▼
_handle_inner
   │  3. _consume_pending — активный диалог комнаты:
   │       • выбор номера из списка (1..N, «отмена»)
   │       • подтверждение SQL-операции («да» / «нет» / «отмена»)
   │       • не-цифра → новая команда, диалог продолжает ждать
   │  4. chat_parser.parse (детерминированный; SQL-режим — первым)
   │  5. если None и есть сессия SQL-режима → sqlweb_llm.parse_command
   │       (фразы SQL-режима, SQLWEB_LLM_ENABLED)
   │  6. если None → ai_parser.parse (общий LLM-фолбэк, LLM_ENABLED)
   │  7. если None → ERROR_TEXT в чат
   ▼
диспетчер по intent
   │  • sqlweb → _do_sqlweb (гейт сессии → _sqlweb_dispatch → op_*)
   │  • прочие → _do_<intent> (spec_show, stat, protocol_pdf, tchx, ...)
   ▼
сервис → {'ok', 'msg', 'confirm'?, 'file'?}
   │  • confirm → _pending[room_id]=sql_confirm, превью + «да/отмена»
   │  • file → upload_file (не прошёл → pdf_pages_png постранично)
   │  • msg → send_long
   ▼
Rocket.Chat + телеметрия bot_engagement_events (intent, отклик, LLM-доля)
```

Особенности:

* **Телеметрия** пишется в блоке `finally` и никогда не бросает; пароль из
  `sql вход` маскируется до записи;
* **Диалоги** привязаны к room_id: выбор из списка и подтверждение живут до
  ответа или отмены; новая команда в момент активного выбора обрабатывается
  как обычная;
* **Ошибки** сервисов возвращаются текстом `[ERR] ...` в чат, исключения
  логируются с трейсбеком.

---

## 5. Работа с данными

### 5.1. Подключение (`db.py`)

* SQLAlchemy Engine создаётся лениво (`get_engine`); после сбоя повторная
  попытка не чаще раза в 60 с (`_ENGINE_RETRY_AFTER`) — бот восстанавливается
  сам без перезапуска;
* параметры пула: `pool_pre_ping=True`, `pool_recycle=3600`, `pool_timeout=15`;
  таймауты MySQL: connect 10 c, read/write 120 c — зависший запрос не
  блокирует цикл бота навсегда;
* `fetchall/fetchone` принимают SQL и параметры, возвращают списки словарей;
  `db_error(e)` — стандартный ответ `{'error': 'Ошибка БД: ...'}`;
  `to_num` — приведение значений БД к float ('', 'no', мусор → None).

### 5.2. Схема производственной БД (DashBoard_New)

| Таблица | Назначение |
| --- | --- |
| `specification` | Карточка спецификации: код, тип резонатора (`NameR`), Tnastr, polinom, поля интервалов (Profile/IntervalName) |
| `spc_map_table` | Нормы параметров: Use/Min/Max, тип измерения (LoadType), нагрузочная ёмкость (Loadvalue), нормы нежелательных резонансов (Spur_F_i/Rsp_i), фазовые шумы (Shum*) |
| `psidata` | Измерения ПСИ: МСК, номера резонаторов, параметры (Fr/Fs/FL/C1/L1/…), Measure_ID, дата |
| `psidata_map_table` | Сопоставление полей psidata → параметры спецификации (Fr→F, C1→Cq, L1→L) |
| `psi_measure_protokol_id` | Реквизиты протоколов измерений |
| `psi_protokol_archive` | Архив протоколов |
| `psidatatemp` | Температурные измерения для ТЧХ (Temp по X) |
| `temperatureprofile`, `profiledata` | Температурные профили и точки |

Имена таблиц переопределяются `DB_*_TABLE` в `.env`.

Таблицы сервера Main (ветка w2200-status-screens, только чтение):
`w2200_status` (состояние камер RUN/STOP, Set/Actual, SetTemp/ActualTemp,
Alarm OK/WARNING/ERROR), `w2200_screens` (метаданные скриншотов: FileName,
Size, HasWarning/HasError), `Program_Options_ID` (справочник установок:
ID/Serial/IP/Machine_Type), `machines` (имена машин), `serverlist`
(адреса серверов приложений: ID/Name/IP/Port/Active/Online/Type).
PNG-файлы скриншотов лежат на дисках серверов приложений и ищутся
на каждом из них (`main_client.py`).
Создание таблиц — миграция `sql/2026-12-21_w2200_status_screens.sql`
сервера Main.

### 5.3. Таблицы авторизации и телеметрии

* **Авторизация** (веб-консоль + вход в SQL-режим): таблица пользователей
  `пользователи` (если нет — `users`), роли `users_roles_id`,
  права `users_roles_data`. Доступ: роль `Администратор` (`DB_AUTH_ADMIN_ROLE`)
  или право `Rocket_Chat_Bot` со `Status = 1` (`DB_AUTH_BOT_FEATURE`);
  для SQL-режима право `Rocket_Chat_Bot` **не** считается — только роль
  «Администратор». Колонки логина/пароля/роли подбираются автоматически
  (login/логин/username, password/пароль, Role/роль/role_id) либо задаются
  явно `DB_AUTH_COL_*`. Пароли: открытый текст или hex-хеш MD5/SHA-1/SHA-256.
* **Телеметрия**: `bot_error_logs`, `bot_engagement_events` (MySQL) с
  фолбэком в SQLite `data/rocketbot_telemetry.db` (`TELEMETRY_DB_PATH`).

---

## 6. LLM-интеграция

Единый транспорт — `llm_client.py` (OpenAI-совместимый API, LM Studio).
Потребители:

| Потребитель | Выключатель | Что делает |
| --- | --- | --- |
| `ai_parser.parse` | `LLM_ENABLED` | Переводит любую фразу в команду бота (JSON `{"intent","params"}`) |
| `sqlweb_llm.parse_command` | `LLM_ENABLED` + `SQLWEB_LLM_ENABLED` | Переводит фразу вошедшего администратора в команду SQL-режима |
| `sqlweb_llm.generate_sql` | `LLM_ENABLED` + `SQLWEB_LLM_SQL` | Пишет SQL по описанию (`sql ai <фраза>`) |

### 6.1. Разбор фраз SQL-режима (`sqlweb_llm.parse_command`)

Вызывается только при активной сессии SQL-режима и когда детерминированный
парсер не распознал сообщение (см. `handlers._sqlweb_nl_parse`).

* Промпт `_COMMAND_PROMPT` (system): модель обязана вернуть строгий JSON
  `{"cmd": "<имя>", ...параметры...}` или `{"cmd": "unknown"}`; SQL в поле
  `sql` заполняется **только дословным текстом пользователя** (модель не
  сочиняет SQL при разборе фраз);
* параметры: `temperature=0.1`, `max_tokens=400`, фраза обрезается до
  600 символов (`_PHRASE_MAX` — защита от промпт-инъекции длинным текстом);
* **белый список команд** `_ALLOWED_CMDS` — 16 команд (server, connections,
  databases, tables, structure, rows, next, prev, search, query, script,
  insert, update, delete, truncate, drop, export). `login`/`logout`/`help`
  исключены: сессией управляет только человек;
* **белый список параметров** `_PARAM_ALLOW` на каждую команду; лишние
  параметры отбрасываются, обязательные проверяются (`_REQUIRED_PARAM`);
  числа приводятся к int (`num`, `page`, `page_size`), `fmt` — только
  xlsx/csv, `sort_column/sort_direction` собираются в список `sort`
  для `op_rows`, переносы в `pairs` заменяются на `; `;
* `query`/`script` через фразу разрешены только при включённой
  генерации SQL (`SQLWEB_LLM_SQL`);
* при `unknown`, команде вне списка или не-JSON ответе возвращается `None`
  — сообщение идёт дальше в общий фолбэк.

### 6.2. Генерация SQL (`sqlweb_llm.generate_sql`)

* Промпт `_SQL_PROMPT` получает диалект (`conn['kind']`) и текст схемы,
  собранный `sqlweb_service._schema_context` (см. 7.6); данные БД и пароли
  в запросе **отсутствуют**;
* ответ — строгий JSON `{"sql": "...", "notes": "..."}`; правила модели:
  один оператор, без точки с запятой в конце, только таблицы из схемы,
  `LIMIT` по умолчанию 200, изменяющие операторы — только по явной просьбе;
* `_extract_json` вырезает JSON из ответа; если модель вернула не JSON,
  а «голый» SQL (начинается с SELECT/WITH/INSERT/… — `_LOOKS_LIKE_SQL_RE`),
  он принимается целиком;
* `_clean_sql`: срез markdown-блоков и префиксов `SQL:`, обрезка до
  4000 символов, **отказ при `;` внутри** (второй оператор не выполняется);
* параметры вызова: `temperature=0.1`, `max_tokens=900`.

### 6.3. Ограничения и безопасность LLM-контура

* в LLM уходят только фраза пользователя и схема (имена таблиц/колонок/ключей,
  диалект); строки данных никогда не передаются;
* сгенерированный SQL всегда показывается в чате перед выполнением;
* выполнение идёт через обычный конвейер `op_query`: SELECT — сразу
  (с PDF больших выборок), изменяющие операторы — после подтверждения
  «да»/«отмена» с пометкой «SQL сгенерирован LLM»;
* каждая функция отключается независимо (`SQLWEB_LLM_ENABLED`,
  `SQLWEB_LLM_SQL`); при недоступности LLM-сервера режим продолжает работать
  на детерминированных командах.

---

## 7. Режим SQL (Sql-web-client)

### 7.1. Клиент (`sqlweb_client.py`)

`SqlWebClient` — минимальный REST-клиент сервера Sql-web-client
(ветка `feat/table-designer`, FastAPI + JWT):

| Метод | Endpoint сервера | Назначение |
| --- | --- | --- |
| `_login` | `POST /api/auth/login` | Вход сервисной учёткой (`SQLWEB_LOGIN`/`SQLWEB_PASSWORD`), хранение пары токенов |
| `_refresh_tokens` | `POST /api/auth/refresh` | Обновление токенов; при неудаче — тихий повторный вход |
| `health` | `GET /api/health` | Статус сервера (без авторизации) |
| `me` / `query_limits` | `GET /api/auth/me`, `GET /api/queries/limits` | Роль бота, лимиты SQL |
| `connections` / `connection` / `test_connection` | `GET/POST /api/connections...` | Подключения |
| `databases` | `GET /api/connections/{id}/databases` | Базы |
| `tables` | `GET /api/connections/{id}/tables` | Список таблиц |
| `structure` | `GET /api/connections/{id}/structure` | Колонки, PK, индексы, DDL |
| `rows` | `POST /api/connections/{id}/rows` | Страница данных (TableReadRequest: page, page_size, search, sort, filters) |
| `changes` | `POST /api/connections/{id}/changes` | Изменения строк (updates/inserts/deletes) |
| `query` | `POST /api/connections/{id}/query` | Один SQL-оператор (`confirm_no_where` для UPDATE/DELETE без WHERE) |
| `script` | `POST /api/connections/{id}/script` | Пакет операторов (`stop_on_error`) |
| `export` | `POST /api/connections/{id}/export/{xlsx\|csv}` | Выгрузка до 50 000 строк (бинарный ответ) |
| `logout` | `POST /api/auth/logout` | Отзыв refresh-сессии (ошибки игнорируются) |

Механика `_request`: Bearer-токен → при 401 один цикл «refresh → повтор» →
при неудаче refresh тихий повторный вход → повтор запроса. Ошибки сервера
`{"error": {"code", "message", "details"}}` превращаются в `SqlWebError`
с текстом, готовым для чата. Таймауты: обычные запросы `SQLWEB_TIMEOUT`
(30 с), SQL-запросы не короче `QUERY_MIN_TIMEOUT = 180` с, экспорт —
не короче 120 с. `get_client()` строит клиент из настроек; дефолты
(задание 4): `SQLWEB_BASE_URL=http://D-0215:8000`, учётка
`admin`/`admin` — начальный администратор, который сервер Sql-web-client
создаёт сам при первом старте (`bootstrap_admin`); отключается режим
целиком через `SQLWEB_ENABLED=false`.

### 7.2. Сервис (`sqlweb_service.py`)

**Сессии и доступ**

* `_sessions: user_id → {username, role, mode, expires, conn_cache,
  conn_id, rows_ctx}`; TTL — `SQLWEB_SESSION_HOURS` (по умолчанию 4 ч,
  минимум 0.5 ч); сессия продлевается при каждой операции (`_touch_session`
  на выбор: продление реализовано в TTL-проверке при чтении сессии);
* вход `op_login`: throttling неудачных попыток — не более 5 в минуту на
  логин (`_LOGIN_MAX_PER_MINUTE`); проверка —
  `auth_service.authenticate_admin` (роль «Администратор» в таблице
  пользователей MySQL), без БД — `SQLWEB_ADMIN_PASSWORD` из .env (роль
  «Администратор (локальный доступ)»);
* сессии ведутся по `user_id`; без user_id — по комнате (`room:<id>`),
  поэтому в ЛС с ботом работает и для клиентов без user_id;
* `op_logout`, `op_whoami` — выход и текущий статус с остатком TTL.

**Выбор подключения** (`resolve_connection`) — приоритет: явный номер из
`sql подключения` (1..N, кэш `conn_cache`) → выбранное ранее в сессии
(`conn_id`) → `SQLWEB_DEFAULT_CONNECTION_ID` → единственное подключение;
при неоднозначности бот выводит нумерованный список и подсказку.

**Форматирование для чата**: моноширинные таблицы в код-блоке
(`_table_block`: ширина колонки = max(заголовок, данные), ограничение
ячейки `SQLWEB_CELL_LIMIT`, не более 10 колонок — остальное в `sql экспорт`,
общая ширина 190 символов); нумерованные подключения со статусом и
латентностью; структура с DDL (обрезка 1200 символов); страницы данных с
подсказкой `sql далее`/`sql назад` и ключом строки по PK; результаты
SELECT/скриптов (до 15 операторов в превью); диф «старое → новое» перед
правкой строки.

**Разбор значений** (`parse_pairs`): `колонка=значение` через `;` или `,`
перед следующим `имя=`; кавычки снимаются; `NULL/none/пусто` → None,
`true/false` (в т.ч. истина/ложь, да/нет) → bool, числа → int/float,
остальное — строка.

**Подтверждения**: изменяющие операции возвращают
`{'ok': False, 'confirm': {kind, connection_id, database, table, sql/
updates/inserts/deletes, preview}}`; обработчик кладёт диалог в
`_pending[room_id]` (kind `sql_confirm`); подтверждение — `да`, отмена —
`нет`/`отмена`; `op_apply_confirm` выполняет подтверждённое действие
(для query/script — `confirm_no_where=True`). Опасные слова определяются
`_WRITE_SQL_RE` (insert/update/delete/drop/truncate/alter/create/replace/
merge/grant/revoke).

**Операции**: `op_server` (health+me+limits), `op_connections`,
`op_databases`, `op_tables` (+поиск подстрокой), `op_structure`,
`op_rows`/`op_rows_nav` (контекст пагинации в `rows_ctx`), `op_query`,
`op_script`, `op_insert`, `op_update` (показ текущей строки и дифа,
поиск строки по PK через фильтр `rows(eq)`), `op_delete` (превью строки),
`op_truncate`, `op_drop_table`, `op_export` (файл во временный
`reports_dir`, после отправки удаляется), `op_ai_sql`, `op_help`.

### 7.3. Обработчик (`handlers._do_sqlweb`)

* команды `help` и `login` доступны **без сессии**; остальные — только
  после входа (иначе подсказка о входе);
* `user_id = inc.user_id or f"room:{room_id}"`;
* `SqlWebError` перехватывается и выводится как `[ERR] <текст>`;
* `confirm`-ответы превращаются в диалог; `file` — отправка файла
  (`upload_file`, при неудаче — страницами-картинками через
  `pdf_pages_png`); файл после отправки удаляется;
* диспетчер `_sqlweb_dispatch` — прямое сопоставление `cmd` → `op_*`;
  команда `nl_sql` (из `sql ai`) вызывает `op_ai_sql`;
* телеметрия: `intent=sqlweb.<команда>`, текст команды маскируется
  `mask_password`.

### 7.4. Большие выборки → PDF (`_maybe_query_pdf`)

Применяется к результатам `sql запрос` и `sql ai`:

* условие: `kind == "select"` и строк ≥ `SQLWEB_PDF_ROWS_MIN` (50) и
  включён `SQLWEB_QUERY_PDF`;
* полный результат рендерится `pdf_render.query_pdf` (ландшафт A4) в файл
  `reports/sql_query_<sql>_<hash>.pdf` и уходит в чат файлом;
* в чате остаётся превью первых `SQLWEB_MAX_ROWS_IN_CHAT` (25) строк
  с пометкой о полном файле;
* ошибка рендера PDF не ломает ответ: бот вернёт обычное сообщение
  (возможно обрезанное серверным лимитом строк).

### 7.5. Аудит

Всё, что делает режим, журналируется сервером Sql-web-client
(operation_log / error_log / query_history) — аудит на уровне веб-интерфейса
сервера. Со стороны бота: логи запросов (с маской пароля), телеметрия
engagement, лог-буфер веб-консоли.

### 7.6. Контекст схемы для LLM (`_schema_context`)

1. Имена таблиц подключения (до `SQLWEB_LLM_MAX_TABLES`, по умолчанию 40);
2. таблицы, упомянутые во фразе (совпадение подстрокой без учёта регистра),
   для них запрашивается структура (колонки до 40 шт + PK) — не более
   `SQLWEB_LLM_SCHEMA_LIMIT` (3) структур;
3. если точных имён во фразе нет — структуры первых таблиц добираются до
   лимита, чтобы модель видела колонки;
4. каждая структура — отдельный запрос к серверу; ошибки структуры
   игнорируются (таблица уходит в контекст без колонок).

### 7.7. Сценарии SQL (`sqlweb_scenarios.py`)

Именованные SQL-шаблоны с параметрами, выключатель
`SQLWEB_SCENARIOS_ENABLED` (проверяет sqlweb_service, по умолчанию true).

* **Хранение** — JSON-файл `data/sqlweb_scenarios.json` рядом с main.py /
  .exe (`SQLWEB_SCENARIOS_FILE` переопределяет); формат
  `{"version": 1, "scenarios": {имя: {name, sql, params, description,
  database, created_by, created_at, updated_at, uses}}}`; запись атомарная
  (tmp + `os.replace`), повреждённый файл не ломает режим — начинается
  с пустого хранилища;
* **Плейсхолдеры** — `:имя` (именованный; повтор имени считается один раз)
  и `?` (позиционный, получает имя p1, p2, …). Сканирование SQL не заходит
  в строковые литералы `'…'`, `"…"`, `` `…` `` и учитывает `\\`-экранирование
  внутри одинарных кавычек;
* **Подстановка значений** (`render_sql`) — на стороне бота, потому что
  REST API сервера принимает только готовый SQL. Числа проходят только по
  строгой числовой маске (целое/дробное/экспонента), `NULL/ПУСТО` — в
  NULL, `true/false/да/нет` — в 1/0, всё остальное — строка в одинарных
  кавычках с удвоением кавычек и экранированием обратных слэшей
  (SQL-инъекция через значение невозможна); значение, взятое в команде в
  кавычки, всегда строка;
* **Разбор команды** (`parse_args`) — токены `имя=значение` и позиционные
  значения по порядку параметров; кавычки `"`/`'` выделяют значение с
  пробелами; пропуск параметра — ошибка с перечнем незаданных;
* **Валидация** — имя: буквы/цифры/`._-`, до 64 символов; SQL: один
  оператор (без `;`), до 4000 символов; поиск `find()` — точное имя,
  уникальный префикс или список кандидатов;
* **Выполнение** (`op_scenario_run`) — через обычный конвейер `op_query`:
  SELECT сразу (PDF больших выборок работает), изменяющие операторы —
  через confirm «да»/«отмена»; счётчик запусков `uses` инкрементируется;
* **Сохранение после `sql ai`** — `op_ai_sql` возвращает `save_scenario`
  для успешного SELECT (при включённых сценариях); handlers показывает
  pending-диалог «Сохранить этот SQL как сценарий?»: ответ именем —
  сохраняет (sqlweb_service.op_scenario_create, фраза-источник — в
  описание), «нет» — отказ; новая команда `sql …` отменяет диалог и
  выполняется как обычно; некорректное имя — переспрос.

### 7.8. Графики и статистика по данным (`sqlweb_charts.py`, `sqlweb_stats.py`)

Источник данных — `_chart_source`: SQL из команды или сценарий (значения
параметров те же, что у запуска сценария); выполняется через
`client().query` с `limit = max_rows` сервера (до 5000 строк); принимаются
только SELECT/WITH. Колонка считается числовой при ≥ 80% непустых
числовых значений.

* **`sql график`** (line) — X = первая числовая колонка (или `x=…`),
  Y = остальные числовые (до 6 серий, или `y=…`); одна числовая колонка —
  рисуется по номеру строки; matplotlib Agg, PNG 10×6 @150dpi во
  временном файле, отправка файлом, удаление после отправки;
* **`sql гистограмма`** (hist) — одна числовая колонка (`по <имя>` или
  `y=`), корзины `√N` по умолчанию (10..40), `корзин <n>` — явно;
* **`sql плотность`** (density) — гистограмма (density=True) + гауссово
  KDE с шириной окна по правилу Сильвермана (1.06·σ·N^(−1/5)), как
  `pdf_render.density_chart_png` у статистики измерений; минимум 5
  значений;
* **`sql статистика`** — `sqlweb_stats.compute`: N, сумма, мин/макс,
  среднее, медиана, Q1/Q3 (линейная интерполяция, как numpy), IQR, СКО
  (n−1), дисперсия, CV%, выбросы за 1.5×IQR (Тьюки); до 12 числовых
  колонок в сводке, `по <колонке>` — подробный отчёт по одной;
* файлы не «оседают»: handlers удаляет PNG после отправки (как PDF).

---

## 8. Режим документации (Documentation_Editor)

Работа с сервером документации [Documentation_Editor](https://github.com/ShadoVolf/Documentation_Editor) из чата — по образцу
SQL-режима (`sqlweb_*`): те же сессии/права/подтверждения, но вместо
Sql-web-client — REST API сервера документации (FastAPI + MySQL +
cookie-сеансы `de_session`). Команды — префикс `док …`
(грамматика в `chat_parser.parse_docsweb`, проверяется сразу после
`parse_sqlweb`).

### 8.1. Клиент (`docsweb_client.py`)

`requests.Session` + cookie `de_session`; вход сервисной учёткой
`DOCSWEB_LOGIN/DOCSWEB_PASSWORD` (POST `/api/auth/login`), при 401 —
тихий повторный вход и повтор запроса. Все запросы идут с заголовком
`X-Requested-With: XMLHttpRequest` (middleware сервера требует его для
POST/PUT/DELETE). Ошибки FastAPI (`{"detail": ...}`) переводятся в
`DocsWebError` с текстом для чата. Методы: `health`, `me`, `programs`,
`program`, `docs`, `doc`, `search`, `create_doc`, `update_doc`
(BaseRevID — защита от перезаписи чужих правок), `delete_doc`,
`revisions`, `revision`, `restore_revision`, `history`, `add_history`,
`export_doc`, `export_program` (docx/pdf/html; html — ZIP статического
сайта; таймаут экспорта — минимум 120 с).

### 8.2. Сервис (`docsweb_service.py`)

* **Права и сессии** — как у SQL-режима: вход `док вход <логин> <пароль>`
  только для роли «Администратор» (`auth_service.authenticate_admin` с
  `env_key=DOCSWEB_ADMIN_PASSWORD` для фолбэка без БД), троттлинг
  неудачных попыток (5/мин на логин), TTL `DOCSWEB_SESSION_HOURS`;
  один общий клиент (`get_client`, ленивый; `drop_client` при смене
  настроек в веб-консоли). Логин с пробелами — в кавычках
  (`"…"`/`«…»`, пример `док вход "Ghjrjamtd Д.В." <пароль>`;
  парсер `parse_docsweb` снимает кавычки, `mask_docsweb_password`
  оставляет логин в логах/телеметрии и маскирует пароль; при пробеле
  в пароле — подсказка про кавычки).
* **Операции** — `op_*`: сервер, программы (поиск по ID/имени), статьи,
  карточка статьи (текст ≥ `DOCSWEB_PDF_CHARS_MIN` символов — PDF-файлом,
  превью в чате), полнотекстовый поиск, ревизии, история программы,
  экспорт статьи/программы (файл в `reports/`, расширение по формату:
  docx/pdf/zip).
* **Подтверждения** — создание/изменение/удаление статьи, восстановление
  ревизии, запись в историю возвращают `{'ok': False, 'confirm': {...}}`;
  handlers показывает превью и ждёт «да»/«отмена» (`docsweb_confirm`);
  `op_apply_confirm` выполняет операцию (kind в payload: `doc_create`,
  `doc_update`, `doc_delete`, `rev_restore`, `history_add`; вид статьи
  передаётся отдельно — `doc_kind`).
* **Форматирование** — списки программ/статей моноширинными блоками,
  обрезка ячеек, лимиты `DOCSWEB_LIST_LIMIT`/`DOCSWEB_REV_LIMIT`.

### 8.3. Обработчик (`handlers._do_docsweb`)

Диспетчер `_docsweb_dispatch` (cmd -> op_*) — как `_sqlweb_dispatch`;
подтверждение — `docsweb_confirm` в `_consume_pending`. Запуск
сохранённой команды (`док команда <имя> [значения]`) разворачивает тело
(`docsweb_commands.parse_args`/`render_command`, параметры `$1`/`$имя`)
и рекурсивно выполняет его как обычную команду режима (один уровень).

### 8.4. Сохранённые команды (`docsweb_commands.py`)

Анаалог `sqlweb_scenarios`, но хранится команда, а не SQL: именованные
шаблоны команд режима с параметрами `$1`, `$2`… (позиционные) и `$имя`
(именованные). Хранение — JSON `data/docsweb_commands.json`
(`DOCSWEB_COMMANDS_FILE`), атомарная запись (tmp + os.replace),
выключатель `DOCSWEB_COMMANDS_ENABLED`. Пароль входа маскируется в
логах/телеметрии (`chat_parser.mask_docsweb_password`).

---

## 9. Веб-консоль

### 9.1. Компоненты

* `webapp.py` — FastAPI-приложение (`create_app(manager)`), uvicorn в
  главном потоке, статика `static/` (plain HTML/CSS/JS, без Node-сборки),
  версии приложения `APP_VERSION = "1.0.0"`;
* `auth_service.py` — сессии, проверка паролей, throttling входа;
* `static/` — интерфейс: Обзор, Логи, Метрики, Ошибки, Настройки.

### 9.2. Авторизация

Режим выбирается автоматически (`auth_service.preferred_mode`):

1. **MySQL подключена** — вход по таблице пользователей (роль
   «Администратор» или право `Rocket_Chat_Bot` со `Status = 1`);
2. **БД недоступна** — вход по общему паролю `WEB_UI_PASSWORD`
   (логин не запрашивается); без заданного пароля вход невозможен.

Сессия: случайный токен в HttpOnly-cookie `rb_session`, живёт
`WEB_UI_SESSION_HOURS` часов (12), перезапуск приложения сбрасывает сессии
(сессии в памяти). Throttling: не более 8 попыток входа в минуту с одного IP.
Все события входа пишутся в журнал консоли (source `web.auth`).
Пароли в БД: открытый текст или hex-хеш MD5/SHA-1/SHA-256 (`_verify_password`).

### 9.3. REST API

| Метод и путь | Доступ | Назначение |
| --- | --- | --- |
| `GET /` | все | Статика консоли |
| `GET /api/auth/me` | без сессии | Текущая сессия и режим авторизации |
| `POST /api/auth/login` | без сессии | Вход (логин+пароль или только пароль) |
| `POST /api/auth/logout` | без сессии | Выход, сброс cookie |
| `GET /api/health` | публично | Живость: бот + БД + LLM |
| `GET /api/bot/status` | публично | Состояние цикла бота |
| `GET /api/metrics` | публично | Системные метрики + БД + метрики активности + ошибки |
| `POST /api/bot/start` / `stop` / `restart` | сессия | Управление циклом бота |
| `POST /api/bot/check` | сессия | Диагностика окружения (аналог `--check`) |
| `POST /api/alert-server/start` / `stop` | сессия | Запуск/останов alert-сервера в потоке |
| `POST /api/bot/parse-test` | сессия | Тест парсера команд (`chat_parser.parse`) |
| `GET /api/logs` | сессия | Журнал приложения (кольцевой буфер) |
| `DELETE /api/logs` | сессия | Очистить журнал |
| `GET /api/errors` | сессия | Журнал ошибок (`bot_error_logs`) с фильтрами |
| `POST /api/errors` | сессия | Создать запись (201) |
| `PATCH /api/errors/{id}/resolve` | сессия | Отметить решённой |
| `DELETE /api/errors/{id}` | сессия | Удалить запись |
| `DELETE /api/errors` | сессия | Очистить решённые |
| `GET /api/settings` | сессия | `.env` с маскированием секретов |
| `PUT /api/settings` | сессия | Сохранить `.env` (`save_settings`, перезапуск не требуется для новых запусков бота) |
| `POST /api/settings/test-db` / `test-rc` / `test-llm` / `test-sqlweb` | сессия | Проверки подключений (SQL-сервер: health + вход + число подключений) |
| `WS /ws` | сессия | Живые события: логи, статус, телеметрия (подключение без валидной cookie закрывается кодом 1008) |

Без сессии все защищённые `/api/*` отвечают HTTP 401. Ключи, редактируемые
через консоль, перечислены в `SETTING_KEYS` (секреты — в `SECRET_KEYS`,
маскируются на чтение). После сохранения настроек клиент Sql-web-client
сбрасывается (`sqlweb_service.drop_client`) — новая учётка подхватывается
без перезапуска.

### 9.4. Настройки через консоль

* веб-консоль сохраняет **все** ключи в `.env`, включая пустые значения —
  поэтому `config.py` использует `_get_table` и особую обработку пустых
  `DB_URL` / `BOT_REPORTS_DIR` / `BOT_FONTS_DIR` (см. 3.9);
* секреты (`RC_BOT_PASSWORD`, `DB_PASSWORD`, `SQLWEB_PASSWORD`,
  `SQLWEB_ADMIN_PASSWORD`, `WEB_UI_PASSWORD`, `LLM_API_KEY`,
  `ALERT_HTTP_TOKEN`) при чтении маскируются, при сохранении значения
  «без изменений» не перезаписываются.

---

## 10. HTTP-сервер оповещений (alert_server)

Отдельный сервис (`python alert_server.py` или поток через веб-консоль),
`http.server.BaseHTTPRequestHandler`:

* `POST /alert` (или `/message`) — JSON
  `{"level": "...", "source": "...", "text": "..."}` → сообщение в канал
  `ALERT_CHANNEL` через учётку бота;
* уровни (`normalize_level`): `info/информация` → ℹ️ ИНФО,
  `warning/внимание` → ⚠️ ВНИМАНИЕ, `error/ошибка` → ❌ ОШИБКА,
  `critical/авария` → 🚨 АВАРИЯ;
* `GET /health`, `GET /alert` — живость без авторизации
  (`{"ok": true, "service": "rocketbot-alert"}`);
* авторизация: только при `POST /alert`, заголовок `X-Alert-Token` —
  обязателен, если задан `ALERT_HTTP_TOKEN`. Токен должен быть ASCII
  (латиница/цифры): кириллический токен вызовет `UnicodeEncodeError` на
  стороне клиента до отправки запроса; сервер проверяет это при старте и
  предупреждает в логе;
* коды ответов: 200 — отправлено; 401 — неверный токен; 400 — не JSON;
  404 — неверный путь; 502 — не задан `ALERT_CHANNEL` или Rocket.Chat
  отклонил отправку;
* alert-сервер переиспользует `rc_client.py` / `config.py` и не зависит от
  цикла бота.

Пример:

```bash
curl -X POST http://localhost:8085/alert \
  -H 'Content-Type: application/json' \
  -H 'X-Alert-Token: change-me-secret' \
  -d '{"level":"авария","source":"Термокамера-3","text":"Превышение температуры"}'
```

---

## 11. Установки W2200: состояние и скриншоты

Референс — модуль «Состояние установки W2200» сервера
[Main](https://github.com/ShadoVolf/Main) (ветка w2200-status-screens:
`W2200Status.java`, w2200.jsp / w2200Data.jsp / w2200Shot.jsp,
psiInstallations.jsp). Данные пишет клиент JavaSync_New (цикл
ScreenShotSync): состояние камер — в `w2200_status` (по строке на камеру),
скриншоты экрана — PNG на диск сервера-получателя + метаданные в
`w2200_screens`. Адреса серверов приложений — в `serverlist`.

### 11.1. Сервис (`w2200_service.py`)

* `status_all()` — как `chamberStatus` в w2200Data.jsp: последние
  `W2200_STATUS_LIMIT` строк по `ID DESC`, для пары (Program_ID, Camera)
  берётся первая встреченная (последняя). Свежесть — `ServerTime`
  (приоритет) / `DateTime` не старше `W2200_FRESH_MINUTES` мин;
  в выводе — русские статусы («Работаем/Стоим»), Δ = |SetTemp-ActualTemp|,
  сигнал Alarm, пометка «(устарело)»;
* разрешение установки (`status_for` / `screen_for`): точное совпадение
  серийного номера, Program_ID или IP из `Program_Options_ID` (Serial='User'
  отфильтровываются); несколько попаданий — ошибка с вариантами,
  ноль — ошибка со списком установок с данными W2200;
* `screens_last()` — как `screens` в w2200Data.jsp: последний скриншот
  каждой установки (`W2200_SCREENS_LIMIT` строк по ID DESC);
* таблиц нет → ответ с подсказкой выполнить на сервере Main миграцию
  `sql/2026-12-21_w2200_status_screens.sql` (как подсказка w2200Data.jsp).

### 11.2. Клиент серверов приложений (`main_client.py`)

PNG лежит на диске ТОГО сервера приложений, который принял скрин
(`UploadScreenShot` пишет файл локально, метаданные — в общую БД), и
отдаётся порталом (`w2200Shot.jsp?ID=<строка w2200_screens>`,
авторизация `loginuser` AccessLevel <= 10). Поэтому адреса серверов
берутся из БД АВТОМАТИЧЕСКИ:

* `list_app_servers()` — таблица `serverlist` MySQL-БД бота (как
  `Servers.listServers("Aplication")` / `getActiveServer` портала Main):
  тип Application (в таблице пишется 'Aplication'), `Active=1` И
  `Online=1`; при ошибке читается и написание `ServerList` (регистр
  имён таблиц в MySQL). URL = `MAIN_SERVER_SCHEME://IP:Port`;
* `fetch_screenshot(ID)` — перебор ВСЕХ серверов по очереди (как
  `restoreFromServers` в ArchiveFileDownload портала Main): сервер без
  файла/недоступный пропускается, отдаёт тот, у которого файл есть
  (его имя — в подписи картинки); нет нигде — `MainPortalError`
  «Скрин не найден» с перечнем серверов и причиной по каждому;
* `serverlist` недоступна/пуста — откат на одиночный `MAIN_BASE_URL`
  из .env (`get_servers()`); ни того, ни другого — понятная ошибка
  с подсказкой. Клиенты кэшируются по адресу (`_clients_by_url`),
  `reset_client()` чистит кэш (смена MAIN_* в веб-консоли).

Вход бот выполняет сам на каждом сервере — в чат пароль не вводится:

1. `MAIN_LOGIN`/`MAIN_PASSWORD` из `.env` — сервисная учётка (Login —
   ID пользователя из «пользователи», как `user` в форме входа);
2. пусто — автовход: учётка читается из «пользователи» MySQL напрямую
   (ID+Password, AccessLevel <= 10, наименьшие права из подходящих) —
   тот же приём, что автовход web-интерфейсов psiInstallations.jsp
   (`webLogin` из psiInstallationsData.jsp). `MAIN_AUTOLOGIN=false`
   отключает.

Логин: `POST /CheckUser` (user/password); успех проверяется по
`w2200Data.jsp` (не 401/`unauthorized`). При 401 на `w2200Shot.jsp`
клиент входит заново и повторяет запрос один раз. 404 — понятная ошибка
(«Скриншот не найден…»), не-PNG — ошибка «не отдал PNG». Таймаут одного
сервера при переборе — `MAIN_SERVERS_TIMEOUT` (зависший сервер не
задерживает проверку остальных). Пароль не логируется.

### 11.3. Команды и обработчик (`handlers._do_w2200`)

| Команда | Действие |
| --- | --- |
| `w2200` / `состояние установок` / `статус камер` | таблица состояния всех установок (`status_all`) |
| `w2200 <№>` | `status_for` — серийный/ID/IP одной установки |
| `скрин <№>` / `w2200 скрин <№>` | `screen_for` + `fetch_screenshot(ID)` → PNG в чат через `upload_file` с подписью (файл, размер, время, флаги, сервер-источник) |
| `скрины` / `w2200 скрины` | `screens_last` — список последних скриншотов |

Разбор — `parse_w2200` в `chat_parser.py` (перед остальными интентами:
ключевые слова `w2200` / `скрин…` / `состояние установок`; номер —
IP / `id` / серийный, «2200» из w2200 номером не становится). Пароль
не нужен — в отличие от `sql`/`док` входа нет. PNG сохраняется во
временный файл в `reports_dir` и удаляется после отправки. Интент есть
и в LLM-списке `ai_parser.INTENTS` (естественные фразы).

---

## 12. Конфигурация (.env)

Полный пример — `.env.example`. Порядок приоритетов: переменные окружения
> `.env` > значения по умолчанию.

### 12.1. Rocket.Chat

| Ключ | По умолчанию | Описание |
| --- | --- | --- |
| `RC_URL` | `https://rc.morion.com.ru` | Адрес сервера Rocket.Chat |
| `RC_BOT_USER` / `RC_BOT_PASSWORD` | — | Учётка бота (роль `bot`) |
| `RC_POLL_INTERVAL` | `2` | Интервал опроса, сек |
| `RC_STARTUP_CHANNEL` | `PKRF_Data` | Канал статуса при старте (пусто = не писать) |
| `RC_VERIFY_SSL` | `true` | Проверка сертификата сервера |
| `RC_CA_BUNDLE` | — | Путь к корпоративному корневому CA |

### 12.2. БД

| Ключ | По умолчанию | Описание |
| --- | --- | --- |
| `DB_URL` | собирается из `DB_*` | Готовая строка SQLAlchemy |
| `DB_HOST` / `DB_PORT` / `DB_NAME` / `DB_USER` / `DB_PASSWORD` | `127.0.0.1` / `3306` / `resonator` | Параметры MySQL |
| `DB_PSIDATA_TABLE` и др. `DB_*_TABLE` | см. 5.2 | Имена таблиц, если отличаются |

### 12.3. Веб-консоль

| Ключ | По умолчанию | Описание |
| --- | --- | --- |
| `WEB_UI_ENABLED` | `true` | Запускать консоль вместе с ботом |
| `WEB_UI_HOST` / `WEB_UI_PORT` | `0.0.0.0` / `3000` | Адрес консоли |
| `WEB_UI_PASSWORD` | — | Пароль входа без БД |
| `WEB_UI_SESSION_HOURS` | `12` | Жизнь сессии консоли, ч |
| `TELEMETRY_DB_PATH` | `data/rocketbot_telemetry.db` | SQLite-фолбэк телеметрии |
| `DB_AUTH_*` | см. 5.3 | Таблицы/колонки/роли авторизации |

### 12.4. LLM

| Ключ | По умолчанию | Описание |
| --- | --- | --- |
| `LLM_ENABLED` | `true` | Общий выключатель LLM |
| `LLM_BASE_URL` | `http://172.16.36.76:1234` | OpenAI-совместимый сервер (LM Studio) |
| `LLM_MODEL` | `google/gemma-4-e4b-it` | Имя модели |
| `LLM_API_KEY` | — | Bearer-токен, если требуется |
| `LLM_TIMEOUT` | `60` | Таймаут ответа, сек |
| `LLM_TEMPERATURE` | `0.2` | Температура по умолчанию (SQL-режим форсирует 0.1) |
| `LLM_MAX_TOKENS` | `512` | Лимит токенов ответа |

### 12.5. Режим SQL

| Ключ | По умолчанию | Описание |
| --- | --- | --- |
| `SQLWEB_ENABLED` | `true` | Включить режим | 
| `SQLWEB_BASE_URL` | `http://D-0215:8000` | Адрес REST API Sql-web-client (дефолт задания: сервер D-0215, стандартный порт 8000) |
| `SQLWEB_LOGIN` / `SQLWEB_PASSWORD` | `admin` / `admin` | Сервисная учётка бота на сервере (начальный администратор `bootstrap_admin`) |
| `SQLWEB_ADMIN_PASSWORD` | — | Запасной вход без БД (пусто = вход невозможен) |
| `SQLWEB_SESSION_HOURS` | `4` | Жизнь сессии SQL-режима, ч |
| `SQLWEB_DEFAULT_CONNECTION_ID` | `0` | Подключение по умолчанию (0 = авто) |
| `SQLWEB_TIMEOUT` | `30` | Таймаут HTTP, сек (SQL — до 180) |
| `SQLWEB_VERIFY_SSL` / `SQLWEB_CA_BUNDLE` | `true` / — | SSL к серверу |
| `SQLWEB_PAGE_SIZE` | `10` | Строк на страницу просмотра |
| `SQLWEB_MAX_ROWS_IN_CHAT` | `25` | Максимум строк SQL-результата в чате |
| `SQLWEB_CELL_LIMIT` | `24` | Ширина ячейки таблицы в чате |

### 12.6. LLM-помощники и PDF SQL-режима (эта ветка)

| Ключ | По умолчанию | Описание |
| --- | --- | --- |
| `SQLWEB_LLM_ENABLED` | `true` | Разбор естественных фраз SQL-режима |
| `SQLWEB_LLM_SQL` | `true` | Генерация SQL по `sql ai` |
| `SQLWEB_LLM_MAX_TABLES` | `40` | Имён таблиц в контексте схемы |
| `SQLWEB_LLM_SCHEMA_LIMIT` | `3` | Для скольких таблиц брать колонки |
| `SQLWEB_QUERY_PDF` | `true` | Большие выборки полным PDF |
| `SQLWEB_PDF_ROWS_MIN` | `50` | Порог строк для PDF-выгрузки |
| `SQLWEB_SCENARIOS_ENABLED` | `true` | Сценарии/графики/статистика SQL-режима |
| `SQLWEB_SCENARIOS_FILE` | `data/sqlweb_scenarios.json` | Хранилище сценариев (JSON) |

### 12.7. Режим документации (эта ветка)

| Ключ | По умолчанию | Описание |
| --- | --- | --- |
| `DOCSWEB_ENABLED` | `false` | Режим документации включён |
| `DOCSWEB_BASE_URL` | `http://127.0.0.1:8097` | Адрес сервера Documentation_Editor |
| `DOCSWEB_LOGIN` / `DOCSWEB_PASSWORD` | `admin` / `admin` | Сервисная учётка бота |
| `DOCSWEB_ADMIN_PASSWORD` | — | Запасной пароль входа в режим без БД |
| `DOCSWEB_SESSION_HOURS` | `4` | TTL сессии режима, ч |
| `DOCSWEB_TIMEOUT` | `30` | Таймаут HTTP-запросов, сек |
| `DOCSWEB_VERIFY_SSL` / `DOCSWEB_CA_BUNDLE` | `true` / — | SSL сервера документации |
| `DOCSWEB_COMMANDS_ENABLED` | `true` | Сохранённые команды режима |
| `DOCSWEB_COMMANDS_FILE` | `data/docsweb_commands.json` | Хранилище команд (JSON) |
| `DOCSWEB_LIST_LIMIT` / `DOCSWEB_REV_LIMIT` | `30` / `20` | Лимиты списков в чате |
| `DOCSWEB_PDF_CHARS_MIN` | `1200` | Порог символов текста для PDF |

### 12.8. Прочее и alert-сервер

| Ключ | По умолчанию | Описание |
| --- | --- | --- |
| `BOT_REPORTS_DIR` | `./reports` | Куда складывать PDF/экспорты |
| `BOT_LOG_LEVEL` | `INFO` | Уровень логов |
| `BOT_MAX_ROWS_IN_CHAT` | `60` | Максимум строк таблицы бота в чате |
| `BOT_FONTS_DIR` | `./fonts` | Папка шрифтов DejaVu |
| `ALERT_CHANNEL` | `alerts` | Канал трансляции оповещений |
| `ALERT_HTTP_HOST` / `ALERT_HTTP_PORT` | `0.0.0.0` / `8085` | Адрес alert-сервера |
| `ALERT_HTTP_TOKEN` | — | Секрет `X-Alert-Token` (только ASCII) |

### 12.9. Установки W2200 (эта ветка)

| Ключ | По умолчанию | Описание |
| --- | --- | --- |
| `MAIN_BASE_URL` | — | Адрес портала Main для PNG-скриншотов; пусто = команды работают, картинка не запрашивается |
| `MAIN_LOGIN` / `MAIN_PASSWORD` | — | Сервисная учётка портала (Login — ID из «пользователи»); пусто = автовход из БД |
| `MAIN_AUTOLOGIN` | `true` | Автовход учёткой из таблицы «пользователи» (ID+Password, AccessLevel <= 10) |
| `MAIN_TIMEOUT` | `30` | Таймаут HTTP-запросов к порталу, сек |
| `MAIN_VERIFY_SSL` / `MAIN_CA_BUNDLE` | `true` / — | SSL портала |
| `DB_W2200_STATUS_TABLE` | `w2200_status` | Журнал состояния камер |
| `DB_W2200_SCREENS_TABLE` | `w2200_screens` | Журнал метаданных скриншотов |
| `DB_PROGRAM_OPTIONS_TABLE` | `Program_Options_ID` | Справочник установок |
| `DB_MACHINES_TABLE` | `machines` | Справочник машин |
| `W2200_FRESH_MINUTES` | `30` | Свежесть последней записи камеры, мин |
| `W2200_STATUS_LIMIT` / `W2200_SCREENS_LIMIT` | `600` / `60` | Строк журналов, читаемых за один запрос |

---

## 13. Модель безопасности

1. **Чтение производственной БД** — учётка MySQL с правами только `SELECT`
   (рекомендация по развёртыванию); бот не выполняет мутаций в этой схеме.
2. **Веб-консоль**: публичная только панель «Обзор» (`/api/health`,
   `/api/bot/status`, `/api/metrics`); управление, логи, ошибки, настройки
   и WebSocket — по сессии; вход по ролям БД или паролю `WEB_UI_PASSWORD`;
   throttling 8 входов/мин/IP; cookie HttpOnly; секреты маскируются в API
   настроек.
3. **SQL-режим**:
   * вход — только роль «Администратор» (право `Rocket_Chat_Bot`
     недостаточно), либо `SQLWEB_ADMIN_PASSWORD` при недоступной БД;
   * throttling 5 неудачных входов/мин на логин;
   * бот ходит в сервер под сервисной учёткой `SQLWEB_LOGIN` с парой JWT
     и авто-refresh; рекомендуется роль `admin` в Sql-web-client;
   * все изменяющие операции (insert/update/delete/truncate/drop,
     изменяющие SQL/скрипты) требуют подтверждения «да» в диалоге;
     UPDATE/DELETE без WHERE сервер требует подтвердить явно
     (`confirm_no_where`);
   * пароль не сохраняется и не логируется: `mask_password` превращает
     `sql вход admin secret` в `sql вход admin ***` в логах, телеметрии и
     превью входящих;
   * LLM-помощники отключаемы; в LLM уходят только фраза и схема;
     сгенерированный SQL показывается в чате, один оператор, `;` запрещён,
     `parse_command` не может открыть/закрыть сессию и вызвать
     login/logout/help;
   * аудит — на стороне сервера Sql-web-client (operation_log, error_log,
     query_history).
4. **Alert-сервер**: опциональный токен `X-Alert-Token`; `GET /health`
   без авторизации (только факт живости).
5. **Установки W2200 (скриншоты)**: команды `w2200` / `скрин <№>` доступны
   в личном чате без ввода пароля — данные читаются из MySQL учёткой бота
   (права `SELECT`). Для PNG бот сам входит на портал Main: либо сервисной
   учёткой `MAIN_LOGIN`/`MAIN_PASSWORD`, либо автовходом учёткой из таблицы
   «пользователи» (ID+Password, AccessLevel <= 10) — тот же механизм, что
   «автовход» psiInstallations.jsp (webLogin читает Name/Password из этой
   же таблицы); автовход отключается `MAIN_AUTOLOGIN=false`. Пароль
   портала не логируется, в чат не попадает; все запросы — только чтение
   (`GET w2200Shot.jsp`, `w2200Data.jsp`).

---

## 14. Развёртывание

### 14.1. Из исходников

```bash
git clone https://github.com/ShadoVolf/RoketBot.git
cd RoketBot
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env    # затем заполнить доступы
python main.py --check  # проверка окружения
python main.py          # бот + веб-консоль
```

### 14.2. systemd

`/etc/systemd/system/rocketbot.service`:

```ini
[Unit]
Description=RocketBot assistant for Rocket.Chat
After=network.target

[Service]
WorkingDirectory=/opt/RoketBot
ExecStart=/opt/RoketBot/.venv/bin/python main.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

### 14.3. Docker

```bash
docker build -t rocketbot .
docker run -d --name rocketbot --env-file .env -v ./reports:/app/reports rocketbot
```

Образ `python:3.12-slim`; копируются `*.py`, `static/`, `fonts/`;
порты 3000 (консоль) и 8085 (alert); отчёты — volume `/app/reports`.

### 14.4. PyInstaller

* `RocketBot.spec` — полная сборка: папка `static/` как data + hiddenimports
  для uvicorn/fastapi (консоль попадает в бинарник);
* `main.spec` — минимальная сборка только бота;
* `.env` и `fonts/` кладутся рядом с `.exe` (`BASE_DIR` это учитывает);
* веб-консоль запускается как обычно: `http://localhost:3000`.

### 14.5. Чек-лист после развёртывания

1. `.env`: `RC_*`, `DB_*`, при необходимости `LLM_*`, `SQLWEB_*`,
   `DOCSWEB_*` (режим документации), `MAIN_*` (скриншоты W2200),
   `WEB_UI_PASSWORD`, `ALERT_*`.
2. В Sql-web-client создать сервисную учётку бота (рекомендуется роль
   `admin`) и указать её в `SQLWEB_LOGIN`/`SQLWEB_PASSWORD`.
3. `python main.py --check` — код 0.
4. В чате: `help`, `спецификация <код>`, `sql help` → `sql вход ...`,
   при включённом режиме документации — `док help` → `док вход ...`.
5. Веб-консоль: проверки подключений в «Настройках» (БД / Rocket.Chat / LLM).

---

## 15. Тестирование

Автотесты запускаются напрямую (без pytest) и не требуют реальных серверов:

| Файл | Покрытие |
| --- | --- |
| `tests_sqlweb.py` | ~100 проверок режима SQL: заглушка REST API Sql-web-client на localhost (http.server); клиент (вход, refresh после 401, операции, ошибки), парсер (все команды, маска пароля, несовпадение со старыми командами), сервис (сессии, лимит попыток, пары значений, форматирование, confirm-поток, фолбэк-вход без БД), обработчик |
| `tests_sqlweb_llm.py` | ~70 проверок LLM-помощников: заглушки REST API + OpenAI-совместимого LLM-сервера; парсер `sql ai`, выключатели, белые списки, сортировка; генерация SQL (markdown/второй оператор/голый SQL/пустой с notes); `op_ai_sql` (SELECT / UPDATE-подтверждение / ошибки); PDF (порог, превью, выключатель); NL-фолбэк handlers; ключи веб-консоли |
| `tests_sqlweb_scenarios.py` | ~90 проверок сценариев/графиков/статистики: заглушки REST API + LLM; парсер `sql сценарий …` и `sql график/гистограмма/плотность/статистика …`; параметры `:имя`/`?`, экранирование (SQL-инъекция), числа/NULL/кавычки, пропуски значений, префиксный поиск; op_scenario_* (создание/запуск/удаление/выключатель), op_chart (line/hist/density, PNG не пуст), op_stats (сводка/по колонке), SELECT-ограничение; handlers (диспетчер, диалог сохранения после `sql ai`: имя/нет/новая команда); ключи SQLWEB_SCENARIOS_* |
| `tests_multi_msk.py` | Статистика по нескольким МСК: режимы общая/раздельная, выбор замеров, разрешение МСК |
| `tests_docsweb.py` | ~90 проверок режима документации: заглушка REST API Documentation_Editor на localhost (http.server, cookie-сеансы de_session); клиент (вход, повторный вход после 401, программы, статьи, поиск, ревизии, история, экспорт bytes, ошибки detail), парсер (все команды `док …`, пары `текст=`, маска пароля, несовпадение со старыми командами), docsweb_commands (параметры `$1`/`$имя`, подстановка, хранение JSON, префиксный поиск), сервис (сессии, лимит попыток, форматирование, confirm-поток doc_create/doc_update/doc_delete/rev_restore/history_add, фолбэк-вход DOCSWEB_ADMIN_PASSWORD), handlers (закрытый режим, вход, диалог подтверждения, сохранённые команды), веб-консоль (дефолты DOCSWEB_*, POST /api/settings/test-docsweb) |
| `tests_spec_loadtype.py` | Тип измерения (LoadType), нагрузочная ёмкость, нормы резонансов/шумов в таблице спецификации |
| `tests_w2200.py` | ~90 проверок W2200: парсер (`w2200`, `w2200 <№>`, `состояние установок`, `скрин <№>`, `скрины`, IP, несовпадение со старыми командами), сервис (последняя запись камеры ID DESC, свежесть, разрешение установки серийный/ID/IP, скриншоты, форматирование, ошибка «таблицы нет» с подсказкой миграции), клиент портала (вход POST /CheckUser, повторный вход после 401, PNG, 404, автовход из «пользователи»), handlers (полный цикл `w2200` / `скрин <№>` — PNG в чат без пароля) |

```bash
python tests_sqlweb.py
python tests_sqlweb_llm.py
python tests_sqlweb_scenarios.py
python tests_docsweb.py
python tests_multi_msk.py
python tests_spec_loadtype.py
python tests_w2200.py
```

При внесении изменений запускаются все семь наборов; старые наборы
не должны затрагиваться новыми модулями (SQL-режим проверяется первым
в `parse()`, режим документации — сразу за ним, команды W2200 — сразу
за ними; все три не влияют на старую грамматику).

---

## 16. Логирование и диагностика

* уровень — `BOT_LOG_LEVEL`; формат `%(asctime)s %(levelname)s %(name)s: %(message)s`;
* `RingBufferHandler` в `bot_manager` копирует записи в кольцевой буфер —
  «живые логи» веб-консоли (`GET /api/logs`, WebSocket `/ws`);
* ключевые источники: `rocketbot` (main), `bot_manager`, `handlers`
  (разбор/обработка), `sqlweb_client`, `sqlweb_service`, `sqlweb_llm`,
  `db`, `rc_client`, `web.auth` (события входа консоли);
* каждое сообщение логируется с маской пароля; SQL-команды — с полным
  текстом (без секретов); статистика логирует условия выборки, LIKE-шаблоны
  фолбэка и параметры разделов;
* диагностика: `python main.py --check`, кнопка «Диагностика» консоли
  (`POST /api/bot/check`), тест парсера (`POST /api/bot/parse-test`),
  проверки подключений в «Настройках» (`test-db` / `test-rc` / `test-llm`).

---

## 17. Типовые сценарии сопровождения

| Ситуация | Что делать |
| --- | --- |
| `SSLCertVerificationError` при старте | Задать `RC_CA_BUNDLE=C:/certs/root.crt` или (только в доверенной сети) `RC_VERIFY_SSL=false` |
| БД недоступна | Бот продолжает работать на LLM-фолбэке/ошибках в чате; движок пересоздаётся сам раз в минуту; телеметрия уходит в SQLite |
| LLM-сервер недоступен | Точные команды работают; AI-разбор молча пропускается (warning в логе) |
| Изменилась учётка Sql-web-client | Обновить `SQLWEB_LOGIN/PASSWORD` в «Настройках» консоли — клиент сбрасывается без перезапуска |
| Забыта сессия SQL-режима | Истекает по TTL (`SQLWEB_SESSION_HOURS`); `sql выход` — досрочный выход |
| PDF с «?» вместо кириллицы | Положить DejaVuSans.ttf в `fonts/` или задать `BOT_FONTS_DIR` |
| Upload файла в Rocket.Chat не проходит | Установлен PyMuPDF → бот отправит PDF страницами-картинками автоматически |
| Клиент оборудования видит alert-сервер «недоступен» | См. таблицу симптомов в README (401/UnicodeEncodeError/502/404/Connection refused) |
