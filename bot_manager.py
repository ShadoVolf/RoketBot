"""Менеджер бота и телеметрии для веб-консоли RocketBot.

Пришёл на смену Node.js botManager (server/botManager.ts): теперь веб-консоль
и бот живут в одном процессе, поэтому «запуск/остановка бота» — это
управление фоновым потоком опроса Rocket.Chat, а не дочерним процессом.

Возможности:
  * кольцевой буфер логов приложения (перехват logging);
  * запуск/остановка/перезапуск цикла бота (start/stop/restart);
  * запуск/остановка HTTP-сервера оповещений (alert_server) в потоке;
  * системные метрики (CPU/RAM/RSS, история 60 точек);
  * подписка на события (WebSocket-рассылка в веб-консоли);
  * диагностика окружения (аналог main.py --check) без дочерних процессов.
"""
from __future__ import annotations

import logging
import os
import platform
import socket
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import error_log_service
from config import SETTINGS
from rc_client import RocketChatClient, RocketChatError

log = logging.getLogger("rocketbot.web.manager")

MAX_LOG_BUFFER = 1000
MAX_METRICS_HISTORY = 60
TELEMETRY_INTERVAL_SEC = 2.0

LogLevels = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL", "SYSTEM")

try:  # psutil — опционально: консоль работает и без него
    import psutil
except Exception:                                        # noqa: BLE001
    psutil = None                                        # type: ignore[assignment]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class RingBufferHandler(logging.Handler):
    """Перехватывает записи logging в кольцевой буфер менеджера."""

    def __init__(self, manager: "BotManager") -> None:
        super().__init__(level=logging.DEBUG)
        self._manager = manager

    def emit(self, record: logging.LogRecord) -> None:   # noqa: A003
        try:
            message = record.getMessage()
            if record.exc_info:
                trace = self.format(record)
                if trace and message in trace:
                    message = trace
            # _silent=False: записи стандартного logging (rc_client, handlers,
            # ...) тоже уходят в WebSocket-событие log:entry — «живые логи»
            # консоли показывают весь журнал, а не только явные append_log.
            self._manager.append_log(
                record.levelname, record.name, message, _silent=False)
        except Exception:                                # noqa: BLE001
            self.handleError(record)


class BotManager:
    """Управляет потоком бота, логами, метриками и подписчиками событий."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._logs: deque[dict] = deque(maxlen=MAX_LOG_BUFFER)
        self._next_log_id = 1
        self._subscribers: list[Callable[[str, Any], None]] = []

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._state = "stopped"          # stopped|starting|running|stopping|error
        self._started_at: Optional[float] = None
        self._restart_count = 0
        self._last_error: Optional[str] = None

        self._alert_thread: Optional[threading.Thread] = None
        self._alert_server: Any = None
        self._alert_state = "stopped"

        self._metrics_history: deque[dict] = deque(maxlen=MAX_METRICS_HISTORY)
        self._boot_time = time.time()
        self._install_log_handler()

    # ------------------------------------------------------------ logging
    def _install_log_handler(self) -> None:
        handler = RingBufferHandler(self)
        handler.setFormatter(logging.Formatter(
            "%(name)s: %(message)s"))
        root = logging.getLogger()
        root.addHandler(handler)
        # буфер должен видеть все уровни; фильтрует корневой handler консоли
        if root.level > logging.DEBUG or root.level == logging.NOTSET:
            root.setLevel(min(root.level or logging.INFO, logging.INFO))

    def append_log(self, level: str, source: str, message: str,
                   *, _silent: bool = False) -> dict:
        entry = {
            "id": 0,
            "ts": _now_iso(),
            "level": level if level in LogLevels else "INFO",
            "source": source,
            "message": str(message)[:4000],
        }
        with self._lock:
            entry["id"] = self._next_log_id
            self._next_log_id += 1
            self._logs.append(entry)
        if not _silent:
            self.broadcast("log:entry", entry)
        return entry

    def get_logs(self, limit: int = 300) -> list[dict]:
        limit = max(1, min(MAX_LOG_BUFFER, int(limit or 300)))
        with self._lock:
            return list(self._logs)[-limit:]

    def clear_logs(self) -> None:
        with self._lock:
            self._logs.clear()
        self.broadcast("logs:cleared", None)

    # --------------------------------------------------------- subscribers
    def subscribe(self, callback: Callable[[str, Any], None]) -> Callable[[], None]:
        """Подписка на события (type, payload); возвращает отписку."""
        with self._lock:
            self._subscribers.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return _unsubscribe

    def broadcast(self, event_type: str, payload: Any) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for cb in subs:
            try:
                cb(event_type, payload)
            except Exception:                            # noqa: BLE001
                pass

    # --------------------------------------------------------------- status
    def status(self) -> dict:
        with self._lock:
            uptime = 0
            if self._state == "running" and self._started_at:
                uptime = max(0, int(time.time() - self._started_at))
            return {
                "state": self._state,
                "pid": os.getpid(),
                "startedAt": (
                    datetime.fromtimestamp(self._started_at)
                    .astimezone().isoformat(timespec="seconds")
                    if self._started_at else None
                ),
                "uptimeSec": uptime,
                "restartCount": self._restart_count,
                "lastError": self._last_error,
                "rcUrl": SETTINGS.rc_url,
                "rcUser": SETTINGS.rc_bot_user or "(не задан)",
                "pollInterval": SETTINGS.poll_interval,
                "inProcess": True,
                "alertServer": {
                    "state": self._alert_state,
                    "port": os.environ.get("ALERT_HTTP_PORT", "8085"),
                },
            }

    def _set_state(self, state: str, error: Optional[str] = None) -> None:
        with self._lock:
            self._state = state
            if error is not None:
                self._last_error = error
        self.broadcast("bot:status", self.status())

    # ------------------------------------------------------------- bot loop
    def start_bot(self) -> dict:
        """Запустить цикл бота в фоновом потоке (если ещё не запущен)."""
        with self._lock:
            if self._thread and self._thread.is_alive():
                return self.status()
            self._stop_event.clear()
            self._last_error = None
            self._thread = threading.Thread(
                target=self._bot_loop, name="rocketbot-loop", daemon=True)
            self._thread.start()
        return self.status()

    def stop_bot(self) -> dict:
        """Остановить цикл бота (поток завершится на следующей итерации)."""
        with self._lock:
            thread = self._thread
        if not thread or not thread.is_alive():
            self._set_state("stopped")
            return self.status()
        self._set_state("stopping")
        self.append_log("SYSTEM", "bot.manager", "Остановка цикла бота...")
        self._stop_event.set()
        thread.join(timeout=max(5.0, SETTINGS.poll_interval * 2 + 5.0))
        if thread.is_alive():
            self._set_state("error", "Поток бота не завершился за отведённое время")
        else:
            self._set_state("stopped")
            self.append_log("SYSTEM", "bot.manager", "Цикл бота остановлен")
        return self.status()

    def restart_bot(self) -> dict:
        self._restart_count += 1
        self.append_log("SYSTEM", "bot.manager", "Перезапуск бота...")
        self.stop_bot()
        return self.start_bot()

    def wait(self) -> None:
        """Блокировать до завершения потока бота (режим без веб-консоли)."""
        with self._lock:
            thread = self._thread
        if thread:
            try:
                while thread.is_alive():
                    thread.join(timeout=0.5)
            except KeyboardInterrupt:
                self.append_log("SYSTEM", "bot.manager",
                                "Остановлено пользователем")
                self.stop_bot()

    def shutdown(self) -> None:
        self.stop_alert_server()
        self.stop_bot()

    def _bot_loop(self) -> None:
        """Тело цикла бота (перенесено из main.run, без изменений логики)."""
        self._set_state("starting")
        self._started_at = time.time()
        error_log_service.ensure_tables()
        try:
            client = RocketChatClient(
                SETTINGS.rc_url, SETTINGS.rc_bot_user, SETTINGS.rc_bot_password)
        except Exception as e:  # noqa: BLE001
            self._set_state("error", f"Ошибка запуска клиента Rocket.Chat: {e}")
            self.append_log("CRITICAL", "bot.main",
                            f"Ошибка запуска клиента Rocket.Chat: {e}")
            error_log_service.log_error(
                f"Ошибка запуска клиента Rocket.Chat: {e}",
                level="critical", source="rocketbot.main", exc=e)
            return

        from handlers import CommandHandler          # лениво: тяжёлые импорты
        handler = CommandHandler(client)
        self._set_state("running")
        log.info("Бот запущен: %s (пользователь %s, polling каждые %s c, "
                 "канал %s)", SETTINGS.rc_url, SETTINGS.rc_bot_user,
                 SETTINGS.poll_interval, SETTINGS.startup_channel or "—")
        self.append_log(
            "SYSTEM", "bot.main",
            f"Бот запущен: {SETTINGS.rc_url} (пользователь "
            f"{SETTINGS.rc_bot_user}, polling каждые {SETTINGS.poll_interval} c)")

        if SETTINGS.startup_channel:
            try:
                client.send_to_channel(
                    SETTINGS.startup_channel,
                    "✅ RocketBot запущен и готов к работе.\n"
                    "Команды принимаю только в личных сообщениях: "
                    "пишите мне в ЛС (help — справка). "
                    "В этот канал пишу только статусы и оповещения.")
                log.info("Сообщение о готовности отправлено в #%s",
                         SETTINGS.startup_channel)
            except RocketChatError as e:
                log.error("Не удалось отправить сообщение о готовности в #%s: %s",
                          SETTINGS.startup_channel, e)
                error_log_service.log_error(
                    f"Не удалось отправить сообщение о готовности "
                    f"в #{SETTINGS.startup_channel}: {e}",
                    level="warning", source="rocketbot.main", exc=e)

        backoff = SETTINGS.poll_interval
        while not self._stop_event.is_set():
            try:
                updates = client.poll()
                for inc in updates:
                    try:
                        handler.handle(inc)
                    except Exception as e:               # noqa: BLE001
                        log.exception("Не удалось обработать сообщение id=%s "
                                      "от @%s", inc.msg_id, inc.username)
                        error_log_service.log_error(
                            f"Не удалось обработать сообщение id={inc.msg_id}: {e}",
                            level="error", source="rocketbot.main", exc=e,
                            username=inc.username, room_id=inc.room_id,
                            command=inc.text)
                backoff = SETTINGS.poll_interval
            except RocketChatError as e:
                log.error("Rocket.Chat: %s — повторный вход через %s c",
                          e, backoff)
                error_log_service.log_error(
                    f"Rocket.Chat polling error: {e}",
                    level="error", source="rocketbot.rc_client", exc=e)
                self._sleep_interruptible(backoff)
                backoff = min(backoff * 2, 120)
                try:
                    client.relogin()
                except RocketChatError as e2:
                    log.error("Повторный вход не удался: %s", e2)
                    error_log_service.log_error(
                        f"Повторный вход в Rocket.Chat не удался: {e2}",
                        level="critical", source="rocketbot.rc_client", exc=e2)
            except Exception as e:                       # noqa: BLE001
                log.exception("Необработанная ошибка цикла")
                error_log_service.log_error(
                    f"Необработанная ошибка цикла: {e}",
                    level="critical", source="rocketbot.main", exc=e)
                self._sleep_interruptible(backoff)
            if self._stop_event.is_set():
                break
            self._sleep_interruptible(SETTINGS.poll_interval)
        log.info("Цикл бота остановлен")

    def _sleep_interruptible(self, seconds: float) -> None:
        """Сон, прерываемый stop_event (для быстрой остановки потока)."""
        self._stop_event.wait(timeout=max(0.0, float(seconds)))

    # ------------------------------------------------------- alert server
    def start_alert_server(self) -> dict:
        """Запустить HTTP-сервер оповещений (alert_server) в потоке."""
        with self._lock:
            if self._alert_thread and self._alert_thread.is_alive():
                return self.status()
            import alert_server as alert_mod
            self._alert_state = "starting"
        self.append_log("SYSTEM", "alert_server",
                        "Запуск HTTP-сервера оповещений...")
        try:
            server = alert_mod.create_server()
        except Exception as e:  # noqa: BLE001
            self._alert_state = "error"
            self.append_log("ERROR", "alert_server",
                            f"Не удалось запустить alert-сервер: {e}")
            self.broadcast("bot:status", self.status())
            return self.status()
        with self._lock:
            self._alert_server = server
            self._alert_thread = threading.Thread(
                target=server.serve_forever, name="rocketbot-alert", daemon=True)
            self._alert_thread.start()
            self._alert_state = "running"
        self.append_log("SYSTEM", "alert_server",
                        "Alert-сервер запущен (порт %s)"
                        % os.environ.get("ALERT_HTTP_PORT", "8085"))
        self.broadcast("bot:status", self.status())
        return self.status()

    def stop_alert_server(self) -> dict:
        with self._lock:
            server, thread = self._alert_server, self._alert_thread
            self._alert_server, self._alert_thread = None, None
        if server is not None:
            try:
                server.shutdown()
            except Exception:                            # noqa: BLE001
                pass
        if thread is not None:
            thread.join(timeout=3.0)
        self._alert_state = "stopped"
        self.broadcast("bot:status", self.status())
        return self.status()

    # ------------------------------------------------------------ metrics
    def collect_system_sample(self) -> dict:
        sample: dict = {"ts": _now_iso()}
        if psutil is not None:
            proc = psutil.Process()
            mem = psutil.virtual_memory()
            sample.update({
                "cpuPercent": psutil.cpu_percent(interval=None),
                "memoryPercent": mem.percent,
                "memoryUsedMb": round(mem.used / (1024 * 1024)),
                "memoryTotalMb": round(mem.total / (1024 * 1024)),
                "processRssMb": round(proc.memory_info().rss / (1024 * 1024)),
            })
        else:
            try:
                load1 = os.getloadavg()[0]
                cores = max(1, os.cpu_count() or 1)
                sample.update({
                    "cpuPercent": round(min(100.0, load1 / cores * 100.0), 1),
                })
            except (AttributeError, OSError):
                sample.update({"cpuPercent": 0.0})
            total = self._fallback_mem()
            sample.update({
                "memoryPercent": total["percent"],
                "memoryUsedMb": total["usedMb"],
                "memoryTotalMb": total["totalMb"],
                "processRssMb": 0,
            })
        with self._lock:
            self._metrics_history.append(sample)
        return sample

    @staticmethod
    def _fallback_mem() -> dict:
        """Оценка памяти без psutil (Linux /proc/meminfo; иначе нули)."""
        try:
            info: dict[str, int] = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    key, _, val = line.partition(":")
                    info[key.strip()] = int(val.strip().split()[0])  # kB
            total_kb = info.get("MemTotal", 0)
            avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
            if total_kb:
                used_kb = max(0, total_kb - avail_kb)
                return {
                    "percent": round(used_kb / total_kb * 100.0, 1),
                    "usedMb": round(used_kb / 1024),
                    "totalMb": round(total_kb / 1024),
                }
        except Exception:                                # noqa: BLE001
            pass
        return {"percent": 0.0, "usedMb": 0, "totalMb": 0}

    def system_snapshot(self) -> dict:
        with self._lock:
            history = list(self._metrics_history)
        current = history[-1] if history else self.collect_system_sample()
        uname = platform.uname()
        return {
            "current": current,
            "history": history,
            "host": {
                "hostname": socket.gethostname(),
                "platform": f"{uname.system} {uname.release}",
                "arch": uname.machine,
                "cpuCores": os.cpu_count() or 0,
                "loadAvg1m": (
                    round(os.getloadavg()[0], 2)
                    if hasattr(os, "getloadavg") else 0.0
                ),
                "pythonVersion": platform.python_version(),
                "serverUptimeSec": int(time.time() - self._boot_time),
                "psutil": psutil is not None,
            },
        }

    # ------------------------------------------------------- diagnostics
    def run_diagnostics_check(self) -> dict:
        """Проверка окружения (аналог main.py --check) без дочерних процессов."""
        lines: list[str] = []
        ok = True

        lines.append(f"Rocket.Chat: {SETTINGS.rc_url}")
        try:
            client = RocketChatClient(
                SETTINGS.rc_url, SETTINGS.rc_bot_user, SETTINGS.rc_bot_password)
            lines.append(f"  OK: вошли как {client.bot_username}")
        except RocketChatError as e:
            ok = False
            lines.append(f"  FAIL: {e}")
            self.append_log("ERROR", "diagnostics", f"Rocket.Chat FAIL: {e}")

        lines.append(f"БД: {SETTINGS.db_url.split('@')[-1]}")
        import db as db_mod
        if db_mod.db_available():
            try:
                specs = __import__("spec_service").load_spec_names()
                lines.append(
                    f"  OK: спецификаций в справочнике: {len(specs)}")
            except Exception as e:  # noqa: BLE001
                ok = False
                lines.append(f"  FAIL: {e}")
        else:
            ok = False
            lines.append(
                "  FAIL: БД недоступна (проверьте DB_URL / DB_HOST, DB_USER, ...)")

        lines.append(f"Папка отчётов PDF: {SETTINGS.reports_dir}")
        try:
            fonts_ok = (
                __import__("pdf_render")._register_fonts()[0]
                not in (None, "Helvetica"))
        except Exception:                                # noqa: BLE001
            fonts_ok = False
        lines.append("Шрифты:" + ("ок" if fonts_ok else
                     "не найден шрифт с кириллицей (см. README)"))

        if SETTINGS.llm_enabled:
            import llm_client
            lines.append(f"LLM (AI-разбор команд): {SETTINGS.llm_base_url} "
                         f"({SETTINGS.llm_model})")
            try:
                ok_llm, info = llm_client.check_available()
            except Exception as e:  # noqa: BLE001
                ok_llm, info = False, f"{type(e).__name__}: {e}"
            lines.append(f"  {'OK' if ok_llm else 'WARN'}: {info}")
        else:
            lines.append("LLM (AI-разбор команд): отключён "
                         "(LLM_ENABLED=false) — только детерминированный парсер")

        if SETTINGS.docsweb_enabled:
            lines.append(f"Режим документации (Documentation_Editor): "
                         f"{SETTINGS.docsweb_base_url}")
            try:
                import docsweb_client
                dwc = docsweb_client.get_client()
                health = dwc.health()
                lines.append(f"  OK: сервер v{health.get('version') or '?'}"
                             f", база: {health.get('database') or '?'}")
            except Exception as e:  # noqa: BLE001
                lines.append(f"  WARN: {e}")
        else:
            lines.append("Режим документации (Documentation_Editor): "
                         "отключён (DOCSWEB_ENABLED=false)")

        level = "INFO" if ok else "WARNING"
        self.append_log(level, "diagnostics",
                        "Проверка окружения завершена ("
                        + ("OK" if ok else "есть проблемы") + ")")
        if not ok:
            error_log_service.log_error(
                "Проверка окружения завершилась с ошибками:\n" + "\n".join(lines),
                level="warning", source="diagnostics.check",
                error_type="CheckFailed")
        return {"exitCode": 0 if ok else 1, "output": lines}


# Синглтон-менеджер (импортируется main.py и webapp.py)
MANAGER = BotManager()
