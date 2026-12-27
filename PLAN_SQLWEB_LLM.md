# План: LLM-помощники SQL-режима и большие выборки в PDF

Задача: добавить в SQL-режим RocketBot (ветка `feat/sqlweb-integration`)
три функции, каждая отключаемая своей переменной .env:

1. **LLM-разбор естественных фраз** для SQL-режима — вошедший администратор
   пишет фразу («покажи таблицы базы resonator»), бот переводит её в
   команду режима;
2. **LLM сама пишет SQL** по команде пользователя (`sql ai <описание>`);
3. **вывод результатов больших запросов в PDF-файле** в чат.

Все изменения — в новой ветке `feat/sqlweb-llm` (от `feat/sqlweb-integration`,
стековым PR поверх него).

Архитектура: новый модуль `sqlweb_llm.py` (разбор фраз + генерация SQL,
транспорт — существующий `llm_client.py`), PDF — `pdf_render.query_pdf`
(landscape A4, reportlab), выполнение сгенерированного SQL — через обычный
конвейер `op_query` (права, подтверждения, PDF — без исключений). Данные БД
и пароли в запросах к LLM не передаются — только имена таблиц/колонок.

## Статус: выполнено полностью

## Шаги

- [x] **1. Новая ветка** `feat/sqlweb-llm` от `feat/sqlweb-integration` —
  все изменения только здесь.
- [x] **2. Настройки `SQLWEB_*`** (config.py, .env.example, webapp.py)
  - `SQLWEB_LLM_ENABLED` — LLM-разбор естественных фраз (по умолчанию true);
  - `SQLWEB_LLM_SQL` — LLM пишет SQL по `sql ai` (по умолчанию true);
  - `SQLWEB_LLM_MAX_TABLES` / `SQLWEB_LLM_SCHEMA_LIMIT` — контекст схемы;
  - `SQLWEB_QUERY_PDF` + `SQLWEB_PDF_ROWS_MIN` (порог 50 строк) — PDF;
  - ключи добавлены в SETTING_KEYS / ENV_DEFAULTS веб-консоли.
- [x] **3. Модуль `sqlweb_llm.py`**
  - `parse_command(text) -> {'intent': 'sqlweb', 'params': ...}` — тот же
    контракт, что chat_parser.parse_sqlweb; строгий JSON от модели,
    белый список команд (login/logout/help исключены), белые списки
    параметров, приведение чисел, `sort_column/sort_direction` -> `sort`;
    query/script через фразу запрещены при `SQLWEB_LLM_SQL=false`;
  - `generate_sql(phrase, conn, schema)` — SQL по описанию: один оператор,
    только таблицы из схемы, LIMIT по умолчанию 200; markdown/второй
    оператор срезаются, «голый» SQL-ответ без JSON тоже принимается
    (если начинается с SELECT/INSERT/...);
  - обращение к LLM через llm_client.chat (temperature 0.1).
- [x] **4. Грамматика** (chat_parser.py)
  - `sql ai|ии|llm|нл|напиши <фраза>` -> intent sqlweb cmd `nl_sql`
    (разбирается до номера подключения — фраза может начинаться с числа).
- [x] **5. Сервис** (sqlweb_service.py)
  - `op_ai_sql()`: сессия -> подключение -> контекст схемы (имена таблиц
    до SQLWEB_LLM_MAX_TABLES; колонки/PK упомянутых, добор первых таблиц
    до SQLWEB_LLM_SCHEMA_LIMIT) -> LLM -> показ SQL в чате -> выполнение;
    SELECT сразу (с PDF), изменяющие — через confirm с пометкой
    «SQL сгенерирован LLM»;
  - `_maybe_query_pdf()`: SELECT от SQLWEB_PDF_ROWS_MIN строк -> полный
    результат PDF-файлом, в чате превью первых SQLWEB_MAX_ROWS_IN_CHAT
    строк; выключатель SQLWEB_QUERY_PDF; ошибки PDF не ломают ответ;
  - справка `sql help` дополнена разделом «LLM-помощники».
- [x] **6. Обработчик** (handlers.py)
  - `_sqlweb_nl_parse()`: фолбэк между детерминированным парсером и общим
    ai_parser — только при активной сессии SQL-режима и включённом
    SQLWEB_LLM_ENABLED; телеметрия помечает used_llm;
  - диспетчер: `nl_sql` -> op_ai_sql; в `sql строки` передаётся page_size
    (для фраз «первые 20 строк …»);
  - HELP_TEXT дополнен `sql ai`.
- [x] **7. PDF** (pdf_render.py)
  - `query_pdf()`: landscape A4, реквизиты (SQL, подключение, строки,
    длительность), таблица со всеми строками/колонками, шрифт мельче при
    большом числе колонок, repeatRows=1, экранирование значений, обрезка
    ячейки до 400 символов.
- [x] **8. Автотесты** (`tests_sqlweb_llm.py`, запуск
  `python tests_sqlweb_llm.py`)
  - заглушки: REST API Sql-web-client + OpenAI-совместимый LLM-сервер;
  - ~70 проверок: парсер `sql ai`, выключатели, белые списки, сортировка,
    генерация SQL (markdown/второй оператор/голый SQL/пустой с notes),
    op_ai_sql (SELECT/UPDATE-подтверждение/ошибки), PDF (порог, превью,
    выключатель), NL-фолбэк handlers (с сессией/без), ключи веб-консоли;
  - старые наборы tests_sqlweb / tests_multi_msk / tests_spec_loadtype
    проходят без изменений.
- [x] **9. Документация** (README.md, .env.example) — раздел «LLM-помощники
  и большие выборки (отключаемые)», строка команды в таблице, ключи в
  примере .env; этот файл — план с отметками.
- [x] **10. Коммиты по шагам, push, PR** `feat/sqlweb-llm` ->
  `feat/sqlweb-integration`.

## Безопасность

* права не меняются: все пути — через сессию «Администратор» и confirm
  изменяющих операций;
* в LLM уходят только фраза пользователя и схема (имена таблиц/колонок,
  диалект) — данные БД и пароли не передаются;
* сгенерированный SQL всегда показывается в чате; один оператор;
* parse_command не может открыть/закрыть сессию и не может вызвать
  login/logout/help.

## Настройка после слияния (что сделать вручную)

1. Убедиться, что LLM-сервер доступен (`LLM_BASE_URL`, `LLM_MODEL`).
2. По необходимости выключить ненужное: `SQLWEB_LLM_ENABLED=false`
   (разбор фраз), `SQLWEB_LLM_SQL=false` (генерация SQL),
   `SQLWEB_QUERY_PDF=false` (PDF больших выборок).
3. Порог PDF: `SQLWEB_PDF_ROWS_MIN` (по умолчанию 50).
