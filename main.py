successfully downloaded text file (SHA: c83ff0690ff15f578c5f741091babc991d5d1c11)#!/usr/bin/env python3
"""RocketBot — отдельный сервер бота для Rocket.Chat.

Реализует часть функционала ассистента DashBoard_New (модуль Assistant):
  * таблица спецификации по названию («спецификация РК507-98.415М-220»);
  * список спецификаций;
  * печать протокола измерений в PDF и отправка файла в чат
    (по МСК и/или номерам резонаторов, по ID сохранённого протокола).

Работает автономно: опрашивает REST API Rocket.Chat (polling) и читает
производственную MySQL-БД. Запуск: python main.py [--check]
"""
from __future__ import annotations

import argparse
import logging
import sys
import time

from config import SETTINGS
from handlers import CommandHandler
from rc_client import RocketChatClient, RocketChatError

log = logging.getLogger("rocketbot")


def _setup_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, SETTINGS.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _check() -> int:
    """Проверка окружения: Rocket.Chat + БД. Код 0 — всё в порядке."""
    ok = True
    print(f"Rocket.Chat: {SETTINGS.rc_url}")
    try:
        client = RocketChatClient(
            SETTINGS.rc_url, SETTINGS.rc_bot_user, SETTINGS.rc_bot_password)
        print(f"  OK: вошли как {client.bot_username}")
    except RocketChatError as e:
        ok = False
        print(f"  FAIL: {e}")

    print(f"БД: {SETTINGS.db_url.split('@')[-1]}")
    import db
    if db.db_available():
        try:
            specs = __import__("spec_service").load_spec_names()
            print(f"  OK: спецификаций в справочнике: {len(specs)}")
        except Exception as e:
            ok = False
            print(f"  FAIL: {e}")
    else:
        ok = False
        print("  FAIL: БД недоступна (проверьте DB_URL / DB_HOST, DB_USER, ...)")

    print(f"Папка отчётов PDF: {SETTINGS.reports_dir}")
    print("Шрифты:", "ок" if __import__("pdf_render")._register_fonts()[0]
          not in (None, "Helvetica") else "не найден шрифт с кириллицей (см. README)")

    if SETTINGS.llm_enabled:
        import llm_client
        print(f"LLM (AI-разбор команд): {SETTINGS.llm_base_url} "
              f"({SETTINGS.llm_model})")
        ok_llm, info = llm_client.check_available()
        # без LLM бот продолжает работать на детерминированном парсере
        print(f"  {'OK' if ok_llm else 'WARN'}: {info}")
    else:
        print("LLM (AI-разбор команд): отключён (LLM_ENABLED=false) — "
              "только детерминированный парсер")
    return 0 if ok else 1


def run() -> None:
    client = RocketChatClient(
        SETTINGS.rc_url, SETTINGS.rc_bot_user, SETTINGS.rc_bot_password)
    handler = CommandHandler(client)
    log.info("Бот запущен: %s (пользователь %s, polling каждые %s c, "
             "канал %s)", SETTINGS.rc_url, SETTINGS.rc_bot_user,
             SETTINGS.poll_interval, SETTINGS.startup_channel or "—")

    # сообщение о готовности в подключённый канал
    if SETTINGS.startup_channel:
        try:
            client.send_to_channel(SETTINGS.startup_channel,
                                   "✅ RocketBot запущен и готов к работе.\n"
                                   "Команды принимаю только в личных сообщениях: "
                                   "пишите мне в ЛС (help — справка). "
                                   "В этот канал пишу только статусы и оповещения.")
            log.info("Сообщение о готовности отправлено в #%s",
                     SETTINGS.startup_channel)
        except RocketChatError as e:
            log.error("Не удалось отправить сообщение о готовности в #%s: %s",
                      SETTINGS.startup_channel, e)

    backoff = SETTINGS.poll_interval
    try:
        while True:
            try:
                updates = client.poll()
                # изоляция сбоев: ошибка одного сообщения не должна ронять
                # всю пачку и останавливать бота до перезапуска
                for inc in updates:
                    try:
                        handler.handle(inc)
                    except Exception:                    # noqa: BLE001
                        log.exception("Не удалось обработать сообщение id=%s "
                                      "от @%s", inc.msg_id, inc.username)
                backoff = SETTINGS.poll_interval
            except RocketChatError as e:
                log.error("Rocket.Chat: %s — повторный вход через %s c",
                          e, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 120)
                try:
                    client.relogin()
                except RocketChatError as e2:
                    log.error("Повторный вход не удался: %s", e2)
            except Exception:                            # noqa: BLE001
                log.exception("Необработанная ошибка цикла")
                time.sleep(backoff)
            time.sleep(SETTINGS.poll_interval)
    except KeyboardInterrupt:
        log.info("Остановлено пользователем")


def main() -> None:
    _setup_logging()
    ap = argparse.ArgumentParser(description="RocketBot — бот ассистента для Rocket.Chat")
    ap.add_argument("--check", action="store_true",
                    help="проверить подключение к Rocket.Chat и БД и выйти")
    args = ap.parse_args()
    if args.check:
        sys.exit(_check())
    run()


if __name__ == "__main__":
    main()
