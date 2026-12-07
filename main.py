"""RocketBot — отдельный сервер бота для Rocket.Chat.

Реализует часть функционала ассистента DashBoard_New (модуль Assistant):
  * таблица спецификации по названию («спецификация РК507-98.415М-220»);
  * список спецификаций;
  * печать протокола измерений в PDF и отправка файла в чат
    (по МСК и/или номерам резонаторов, по ID сохранённого протокола).

Работает автономно: опрашивает REST API Rocket.Chat (polling) и читает
производственную MySQL-БД.

Веб-консоль: при запуске main.py (или собранного через PyInstaller .exe)
автоматически стартует веб-интерфейс на собственном HTTP-сервере
(FastAPI + uvicorn, порт WEB_UI_PORT, по умолчанию 3000), а цикл бота
работает в фоновом потоке того же процесса — консоль может запускать/
останавливать/перезапускать бота, смотреть живые логи, метрики,
журнал ошибок и править .env.

Запуск:
    python main.py                 # бот + веб-консоль (по умолчанию)
    python main.py --no-web-ui     # только бот (консоль не запускается)
    python main.py --check         # проверка окружения и выход
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

import bot_manager
from config import SETTINGS

log = logging.getLogger("rocketbot")


def _setup_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, SETTINGS.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _check() -> int:
    """Проверка окружения: Rocket.Chat + БД. Код 0 — всё в порядке."""
    return bot_manager.MANAGER.run_diagnostics_check()["exitCode"]


def run() -> None:
    """Запуск бота без веб-консоли (режим совместимости)."""
    manager = bot_manager.MANAGER
    manager.start_bot()
    manager.wait()


def main() -> None:
    _setup_logging()
    ap = argparse.ArgumentParser(
        description="RocketBot — бот ассистента для Rocket.Chat")
    ap.add_argument("--check", action="store_true",
                    help="проверить подключение к Rocket.Chat и БД и выйти")
    ap.add_argument("--no-web-ui", action="store_true",
                    help="запуск без веб-консоли (только бот, как раньше)")
    ap.add_argument("--web-host", default=None,
                    help="адрес веб-консоли (переопределяет WEB_UI_HOST)")
    ap.add_argument("--web-port", type=int, default=None,
                    help="порт веб-консоли (переопределяет WEB_UI_PORT)")
    args = ap.parse_args()

    manager = bot_manager.MANAGER

    if args.check:
        sys.exit(_check())

    web_enabled = SETTINGS.web_ui_enabled and not args.no_web_ui
    if not web_enabled:
        log.info("Веб-консоль отключена (WEB_UI_ENABLED=false или --no-web-ui)")
        run()
        return

    # --- веб-консоль: uvicorn в главном потоке, бот в фоновом --------------
    import uvicorn
    import webapp

    host = (args.web_host or SETTINGS.web_ui_host or "0.0.0.0").strip()
    port = int(args.web_port or SETTINGS.web_ui_port or 3000)
    app = webapp.create_app(manager)

    server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=port, log_level="warning"))

    def _on_stop_signal(sig, frame):
        log.info("Сигнал остановки: завершаем работу...")
        server.handle_exit(sig, frame)

    # Обработчики сигналов ставятся ДО старта серверов, чтобы ранний
    # SIGINT/SIGTERM не убил процесс между «порты открыты» и «обработчики
    # установлены» (uvicorn переустановит их внутри run()). Паттерн взят из
    # P_Mail_Server_console/web_Ui_fix (mail_server/main.py).
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _on_stop_signal)
        except ValueError:  # не в главном потоке — поведение по умолчанию
            pass

    manager.start_bot()
    log.info("Веб-консоль RocketBot: http://%s:%s (статика: static/, "
             "API: /api/*, WebSocket: /ws)", host, port)
    print(f"✅ RocketBot Console: http://localhost:{port}")

    try:
        # uvicorn сам обработает сигналы (handle_exit) и корректно завершится
        server.run()
    finally:
        manager.shutdown()
        log.info("RocketBot остановлен")


if __name__ == "__main__":
    main()
