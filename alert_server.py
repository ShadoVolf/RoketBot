#!/usr/bin/env python3
"""HTTP-сервер приёма сообщений от оборудования -> каналы Rocket.Chat.

Отдельный сервис (ветка feature/alert-http-server): оборудование/скрипты
шлют POST на /alert, сервер транслирует сообщение в заданный канал чата.

Уровни (поле level, ru/en алиасы):
  info / информация        -> ℹ️ ИНФО
  warning / внимание       -> ⚠️ ВНИМАНИЕ
  error / ошибка           -> ❌ ОШИБКА
  critical / авария        -> 🚨 АВАРИЯ

Формат запроса (JSON):
  POST /alert
  {
    "level":  "авария",            # необязательно, по умолчанию info
    "source": "Термокамера-3",     # необязательно, кто сообщает
    "text":   "Превышение температуры"
  }
Ответ: {"ok": true} либо {"ok": false, "error": "..."} с кодом 400/401/500.

Канал ПСИ — ОТДЕЛЬНЫЙ канал Rocket.Chat. Сообщения о запуске/остановке
программ ПСИ (StateEvent Start/Stop с портала Main) идут в канал
PSI_CHANNEL, а не в общий ALERT_CHANNEL. Маршрутизация: поле
"type": "psi" в JSON ИЛИ отдельный путь POST /psi. Пример:

  POST /psi
  {
    "level":  "info",
    "source": "ПСИ-3 (серийный 1234)",
    "text":   "Запуск программы ПСИ"
  }

При старте (create_server) сервер отправляет в каналы сообщение
«✅ Alert-сервер запущен …»: в канал ПСИ и в общий канал (в каждый,
если он задан; при совпадении каналов — одно сообщение). Ошибка
отправки не мешает работе сервера — пишется в лог и журнал ошибок.

GET /health -> {"ok": true} (проверка живости, без отправки в чат).

Запуск:
  python alert_server.py                     # отдельный сервис
  либо из веб-консоли (кнопка «Alert-сервер»): create_server() в потоке.

Переменные окружения (.env): RC_URL, RC_BOT_USER, RC_BOT_PASSWORD,
  ALERT_CHANNEL=alerts            # канал трансляции (общий)
  PSI_CHANNEL=PKRF_Notification   # ОТДЕЛЬНЫЙ канал ПСИ (Start/Stop
                                  # установок); по умолчанию
                                  # "PKRF_Notification", меняется
                                  # в веб-консоли (Настройки -> раздел
                                  # «Alert-сервер (оповещения от
                                  # оборудования)»). Смена каналов
                                  # подхватывается РАБОТАЮЩИМ сервером
                                  # сразу после сохранения настроек
                                  # (reload_channels), без перезапуска
  ALERT_HTTP_HOST=0.0.0.0
  ALERT_HTTP_PORT=8085
  ALERT_HTTP_TOKEN=change-me-secret  # если задан, требуется заголовок
                                     # X-Alert-Token; только ASCII
                                     # (латиница/цифры), см. README

Диагностика: GET /health и GET /alert работают без токена (проверка
живости); авторизация — только на POST /alert. Если клиент (например,
P Mail Server) пишет «сервер недоступен», а GET /alert в браузере
отвечает {"ok": true} — смотрите таблицу типовых причин в README.
"""
from __future__ import annotations

import json
import logging
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

import error_log_service
from config import SETTINGS            # подхватывает .env
from rc_client import RocketChatClient, RocketChatError

log = logging.getLogger("rocketbot.alert")

# level -> (эмодзи, метка)
_LEVELS: dict[str, tuple[str, str]] = {
    "info": ("ℹ️", "ИНФО"),
    "warning": ("⚠️", "ВНИМАНИЕ"),
    "error": ("❌", "ОШИБКА"),
    "critical": ("🚨", "АВАРИЯ"),
}
_LEVEL_ALIASES: dict[str, str] = {
    "инфо": "info", "информация": "info", "information": "info",
    "info": "info",
    "внимание": "warning", "предупреждение": "warning", "warn": "warning",
    "warning": "warning",
    "ошибка": "error", "error": "error", "err": "error",
    "авария": "critical", "аварийный": "critical", "критично": "critical",
    "critical": "critical", "crit": "critical", "alarm": "critical",
    "fatal": "critical",
}

_client: Optional[RocketChatClient] = None
_alert_channel = os.environ.get("ALERT_CHANNEL", "").strip().lstrip("#")
# ОТДЕЛЬНЫЙ канал ПСИ: события Start/Stop установок ПСИ (Main, StateEvent)
# дублируются сюда и НЕ попадают в общий канал ALERT_CHANNEL.
_psi_channel = os.environ.get(
    "PSI_CHANNEL", "PKRF_Notification").strip().lstrip("#")


def _startup_message() -> str:
    """Сообщение о запуске alert-сервера (общее для всех каналов)."""
    stamp = time.strftime("%d.%m.%Y %H:%M:%S")
    return (
        "✅ Alert-сервер запущен и принимает оповещения.\n"
        f"POST /alert -> #{_alert_channel or '?'} (общие оповещения), "
        f"POST /psi -> #{_psi_channel or '?'} (события ПСИ Start/Stop).\n"
        f"_{stamp}_"
    )


def reload_channels() -> dict:
    """Перечитать каналы из переменных окружения (после сохранения
    настроек в веб-консоли; см. webapp.put_settings -> save_settings,
    которая обновляет os.environ).

    Возвращает текущие значения — веб-консоль показывает их в логе
    сохранения настроек.
    """
    global _alert_channel, _psi_channel
    _alert_channel = os.environ.get("ALERT_CHANNEL", "").strip().lstrip("#")
    _psi_channel = os.environ.get(
        "PSI_CHANNEL", "PKRF_Notification").strip().lstrip("#")
    return {"alertChannel": _alert_channel, "psiChannel": _psi_channel}


def _notify_started() -> None:
    """Сообщение о запуске в каналы (канал ПСИ и общий канал).

    Ошибка отправки не прерывает запуск сервера: она логируется и
    попадает в журнал ошибок (error_log_service), а сервер продолжает
    принимать запросы — канал может стать доступным позже.
    """
    if not _psi_channel and not _alert_channel:
        log.warning("Каналы не заданы — стартовое сообщение не отправлено "
                    "(ALERT_CHANNEL/PSI_CHANNEL пустые)")
        return
    targets: list[str] = []
    if _psi_channel:
        targets.append(_psi_channel)
    # если общий канал совпадает с каналом ПСИ — не дублируем сообщение
    if _alert_channel and _alert_channel != _psi_channel:
        targets.append(_alert_channel)
    for channel in targets:
        try:
            send_to_channel(channel, _startup_message())
            log.info("Стартовое сообщение отправлено в #%s", channel)
        except Exception as e:                       # noqa: BLE001
            log.error("Не удалось отправить стартовое сообщение в #%s: %s",
                      channel, e)
            error_log_service.log_error(
                f"Alert server: стартовое сообщение в #{channel} не "
                f"отправлено: {e}",
                level="warning", source="rocketbot.alert_server", exc=e,
            )


def normalize_level(raw) -> tuple[str, str, str]:
    """(level_key, emoji, label); неизвестный уровень трактуется как info."""
    key = _LEVEL_ALIASES.get(str(raw or "").strip().lower(), "info")
    emoji, label = _LEVELS[key]
    return key, emoji, label


def format_alert(level_raw, source, text) -> str:
    _, emoji, label = normalize_level(level_raw)
    stamp = time.strftime("%d.%m.%Y %H:%M:%S")
    src = str(source or "").strip()
    body = str(text or "").strip() or "(пустое сообщение)"
    head = f"{emoji} {label}"
    if src:
        head += f" | {src}"
    return f"{head}\n{body}\n_{stamp}_"


def send_to_channel(channel: str, text: str) -> None:
    """Отправка в канал по имени (chat.postMessage принимает 'channel')."""
    if not channel:
        raise RocketChatError("ALERT_CHANNEL не задан (.env)")
    resp = _client.session.post(
        f"{_client.base_url}/api/v1/chat.postMessage",
        json={"channel": f"#{channel}", "text": text},
        timeout=15)
    data = resp.json()
    if not data.get("success"):
        raise RocketChatError(
            f"chat.postMessage: {data.get('error') or data}")


class AlertHandler(BaseHTTPRequestHandler):
    server_version = "RocketBotAlert/1.0"

    # ------------------------------------------------------------- helpers
    def _reply(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        token = os.environ.get("ALERT_HTTP_TOKEN", "").strip()
        if not token:
            return True
        return self.headers.get("X-Alert-Token", "") == token

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:
            raise ValueError("пустое или слишком большое тело запроса")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("ожидается JSON-объект")
        return data

    # ------------------------------------------------------------- routes
    def do_GET(self):                                    # noqa: N802
        if self.path.rstrip("/") in ("/health", "/alert", "/psi"):
            self._reply(200, {"ok": True, "service": "rocketbot-alert"})
        else:
            self._reply(404, {"ok": False, "error": "not found"})

    def do_POST(self):                                   # noqa: N802
        path = self.path.rstrip("/")
        if path not in ("/alert", "/message", "/psi"):
            self._reply(404, {"ok": False, "error": "not found"})
            return
        if not self._authorized():
            self._reply(401, {"ok": False, "error": "неверный X-Alert-Token"})
            return
        try:
            data = self._read_json()
        except (ValueError, json.JSONDecodeError) as e:
            self._reply(400, {"ok": False, "error": f"неверный JSON: {e}"})
            return
        # Канал доставки: /psi - всегда канал ПСИ; /alert - по полю
        # type="psi" (клиент может слать всё на один путь); иначе общий канал
        if path == "/psi":
            channel = _psi_channel
        elif str(data.get("type") or "").strip().lower() == "psi":
            channel = _psi_channel
        else:
            channel = _alert_channel
        try:
            message = format_alert(
                data.get("level"), data.get("source"),
                data.get("text") or data.get("message"))
            send_to_channel(channel, message)
        except RocketChatError as e:
            log.error("Отправка не удалась: %s", e)
            error_log_service.log_error(
                f"Alert delivery failed: {e}",
                level="error", source="rocketbot.alert_server", exc=e,
                command=str(data.get("source") or ""),
            )
            self._reply(502, {"ok": False, "error": str(e)})
            return
        except Exception as e:                           # noqa: BLE001
            log.exception("Ошибка обработки запроса")
            error_log_service.log_error(
                f"Alert server unhandled error: {e}",
                level="critical", source="rocketbot.alert_server", exc=e,
            )
            self._reply(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
            return
        log.info("Отправлено в #%s: %s", channel, message.splitlines()[0])
        self._reply(200, {"ok": True})

    def log_message(self, fmt, *args):                   # noqa: A003
        log.debug("%s - %s", self.address_string(), fmt % args)


def create_server(host: Optional[str] = None,
                  port: Optional[int] = None) -> ThreadingHTTPServer:
    """Создать HTTP-сервер оповещений.

    Может вызываться из веб-консоли (bot_manager запускает его в потоке) —
    в этом случае клиент Rocket.Chat создаётся лениво при первом вызове.
    """
    global _client
    if _client is None:
        _client = RocketChatClient(
            SETTINGS.rc_url, SETTINGS.rc_bot_user, SETTINGS.rc_bot_password)
    resolved_host = (host or os.environ.get("ALERT_HTTP_HOST", "0.0.0.0")
                     or "0.0.0.0").strip()
    try:
        resolved_port = int(port or os.environ.get("ALERT_HTTP_PORT", "8085"))
    except ValueError:
        resolved_port = 8085
    token = os.environ.get("ALERT_HTTP_TOKEN", "").strip()
    if token and not token.isascii():
        # Токен передаётся в HTTP-заголовке, а заголовки кодируются ASCII:
        # клиенты (httpx/requests) с кириллическим токеном упадут с
        # UnicodeEncodeError ещё до отправки запроса.
        log.error(
            "ALERT_HTTP_TOKEN содержит не-ASCII символы (%d шт.) — клиенты не "
            "смогут передать его в заголовке X-Alert-Token; задайте токен "
            "латиницей/цифрами и укажите тот же токен у клиентов",
            sum(not c.isascii() for c in token),
        )
    if not _alert_channel:
        log.warning("ALERT_CHANNEL не задан — сообщения будут отклоняться")
    if not _psi_channel:
        log.warning("PSI_CHANNEL пустой — события ПСИ (Start/Stop) будут "
                    "отклоняться; задайте PSI_CHANNEL в .env")
    log.info("HTTP-сервер оповещений: http://%s:%s -> каналы #%s (общий), "
             "#%s (ПСИ Start/Stop)",
             resolved_host, resolved_port, _alert_channel or "?",
             _psi_channel or "?")
    server = ThreadingHTTPServer((resolved_host, resolved_port), AlertHandler)
    # сообщение о запуске в каналы (ПСИ + общий) — после привязки порта,
    # чтобы отправка (таймаут до 15 с) не задерживала открытие сервера;
    # ошибка отправки не мешает работе
    _notify_started()
    return server


def main() -> None:
    logging.basicConfig(
        level=getattr(logging, SETTINGS.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    server = create_server()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Остановлено пользователем")


if __name__ == "__main__":
    main()
