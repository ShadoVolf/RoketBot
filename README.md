# RocketBot — ассистент для Rocket.Chat (отдельный сервер)

Python-бот для [Rocket.Chat](https://rc.morion.com.ru), реализующий часть
функционала ассистента из проекта
[DashBoard_New, модуль Assistant](https://github.com/ShadoVolf/DashBoard_New/tree/Spc_Select_Test/Assistant)
на ветке `Spc_Select_Test`:

* **таблица спецификации по названию** — `спецификация РК507-98.415М-220`
  выводит нормы изделия (параметры, min/max) из БД;
* **список спецификаций** с поиском;
* **температурные интервалы спецификаций** со всеми температурными точками
  (`температурные интервалы РК507-98.415М-220`, `интервал -30...60 step 5`,
  `список интервалов`) — таблицы `temperatureprofile` и `profiledata`;
* **печать протокола в PDF с отправкой в чат** — по МСК и по номерам
  резонаторов (`протокол pdf мск 456 номера JN4450-JN4455`) или по ID
  сохранённого протокола (`протокол pdf ID 42`);
* реквизиты протоколов (`протокол ID 42`, `протоколы мск 456`).

Бот **только читает** БД — мутаций (создание/изменение спецификаций,
отправка в ОТК) нет, в отличие от полного ассистента DashBoard_New.

## Архитектура

```
main.py             — точка входа: цикл опроса Rocket.Chat (polling REST API)
rc_client.py        — клиент Rocket.Chat REST API: login, история чатов,
                      отправка сообщений, upload файлов (без внешних SDK)
chat_parser.py      — детерминированный разбор запросов (без LLM),
                      распознаёт коды спецификаций, МСК, диапазоны номеров
handlers.py         — маршрутизация: запрос -> сервис -> ответ/PDF
spec_resolver.py    — нормализация и разрешение имени спецификации
                      (кириллица/латиница, запятая/точка), как в Assistant
spec_service.py     — таблица норм: `specification` + `spc_map_table`
                      (логика SpecEditor.get_spc_map_for_row)
interval_service.py — температурные интервалы: `temperatureprofile`,
                      `profiledata`, поля Profile/IntervalName спецификации
protocol_service.py — поиск протоколов, сбор измерений из `psidata`
                      (Parameter -> Field через `psidata_map_table`)
pdf_render.py       — PDF (reportlab): таблица спецификации, протокол
db.py / config.py   — SQLAlchemy MySQL + конфигурация из .env
```

Используемые таблицы БД (как в DashBoard_New): `specification`,
`spc_map_table`, `psidata`, `psidata_map_table`,
`psi_measure_protokol_id`, `psi_protokol_archive`,
`temperatureprofile`, `profiledata`.

## Установка

```bash
git clone https://github.com/ShadoVolf/RoketBot.git
cd RoketBot
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env    # затем заполните доступы
```

### 1. Пользователь-бот в Rocket.Chat

1. Администрирование -> Пользователи -> создать пользователя (например,
   `MeasureBot`) с ролью `bot`.
2. Добавьте бота в нужные каналы/группы; в личный чат с ним можно писать сразу.
   В каналах бот отвечает только на сообщения с упоминанием `@MeasureBot`.

### 2. Доступ к БД

Заполните в `.env` значения `DB_*` (или готовую строку `DB_URL`).
Рекомендуется отдельная учётка MySQL с правами только `SELECT`.

### 3. Шрифты для PDF

Положите `DejaVuSans.ttf` и `DejaVuSans-Bold.ttf` в папку `fonts/`
(или задайте `BOT_FONTS_DIR`). Без шрифта с кириллицей PDF будет
собран встроенным Helvetica с «?» вместо русских букв.

### 4. Проверка и запуск

```bash
python main.py --check   # проверка Rocket.Chat + БД + шрифтов
python main.py           # запуск сервера бота
```

systemd (`/etc/systemd/system/rocketbot.service`):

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

Docker:

```bash
docker build -t rocketbot .
docker run -d --name rocketbot --env-file .env -v ./reports:/app/reports rocketbot
```

## Команды бота

При старте бот отправляет сообщение о готовности в канал `RC_STARTUP_CHANNEL`
(по умолчанию `PKRF_Data`). Правила ответа:
* **личный чат с ботом** — отвечаем напрямую на любую команду;
* **канал `RC_STARTUP_CHANNEL`** — отвечаем только на упоминание
  `@MeasureBot <команда>`;
* **прочие каналы и приватные группы** — бот не отвечает (не опрашиваются).

| Запрос | Результат |
| --- | --- |
| `спецификация РК507-98.415М-220` | таблица норм (параметр, описание, min, max) |
| `рк507-98.415м-220` | то же — достаточно кода, регистр/раскладка не важны |
| `спецификация pdf РК507-98.415М-220` | таблица + PDF-файл в чат |
| `список спецификаций [РК507]` | какие спецификации есть |
| `температурные интервалы РК507-98.415М-220` | интервалы спецификации: профиль и все точки |
| `интервал -30...60 step 5` | профиль по имени: все температурные точки и выдержки |
| `список интервалов [текст]` | какие температурные профили есть |
| `протоколы мск 456` | сохранённые протоколы по МСК (ID, дата, тип) |
| `протокол ID 42` | реквизиты протокола |
| `протокол pdf мск 456 номера JN4450-JN4455` | PDF протокола измерений в чат |
| `протокол pdf мск 456` | PDF по всем номерам МСК (до 40) |
| `протокол pdf ID 42` | PDF сохранённого протокола |
| `help` | справка |

Номера резонаторов можно перечислять и диапазонами:
`номера JN4450-JN4455, JN4470`.

## HTTP-сервер оповещений от оборудования (эта ветка)

Ветка `feature/alert-http-server` добавляет отдельный сервис
`alert_server.py`: оборудование/скрипты отправляют HTTP POST, сервер
транслирует сообщение в заданный канал Rocket.Chat.

Уровни: `info`/`информация` -> ℹ️ ИНФО, `warning`/`внимание` -> ⚠️ ВНИМАНИЕ,
`error`/`ошибка` -> ❌ ОШИБКА, `critical`/`авария` -> 🚨 АВАРИЯ.

```bash
python alert_server.py   # отдельный процесс; порт ALERT_HTTP_PORT
```

.env:
```
ALERT_CHANNEL=alerts          # канал трансляции
ALERT_HTTP_HOST=0.0.0.0
ALERT_HTTP_PORT=8085
ALERT_HTTP_TOKEN=секрет       # необязательно; тогда заголовок X-Alert-Token
```

Пример запроса:

```bash
curl -X POST http://localhost:8085/alert \
  -H 'Content-Type: application/json' \
  -H 'X-Alert-Token: секрет' \
  -d '{"level":"авария","source":"Термокамера-3","text":"Превышение температуры"}'
```

Проверка живости: `GET /health` -> `{"ok": true}`.
Бот при этом не нужен: сервер использует ту же учётку бота и читает
только общие модули `rc_client.py` / `config.py`.

## Устранение неполадок

**`SSLCertVerificationError: certificate verify failed` при запуске** —
сервер Rocket.Chat использует внутренний/корпоративный сертификат, которого
нет в хранилище Python. Варианты (в `.env`):

* указать корпоративный корневой сертификат: `RC_CA_BUNDLE=C:/certs/root.crt`;
* либо, только в доверенной сети, отключить проверку: `RC_VERIFY_SSL=false`.

## Отличия от ассистента DashBoard_New

* Без LLM — детерминированный парсер (те же формулировки, что покрывает
  `Assistant/spec_parser.py` и `Assistant/protocol_parser.py`).

* Без LLM — детерминированный парсер (те же формулировки, что покрывает
  `Assistant/spec_parser.py` и `Assistant/protocol_parser.py`).
* Без GUI (DearPyGui): вместо окон ассистента — ответы и файлы в чате.
* Только операции чтения: таблицы спецификаций, поиск протоколов, PDF.
  Создание/изменение спецификаций, интервалы, отправка в ОТК — остаются
  в десктопном DashBoard_New.
