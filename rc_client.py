"""Минимальный клиент Rocket.Chat REST API без внешних SDK.

Зачем свой клиент:
  * нужен upload файлов (PDF в чат) — библиотека RocketChatBot этого не умеет;
  * polling вместо DDP-сокета — меньше зависимостей, проще деплой отдельным
    сервером (systemd/docker), устойчивее к разрывам соединения.

Используемые endpoints:
  POST /api/v1/login
  GET  /api/v1/im.list                       — личные чаты бота
  GET  /api/v1/im.history                    — история личных чатов
  GET  /api/v1/channels.list.joined          — публичные каналы бота
  GET  /api/v1/channels.history
  GET  /api/v1/groups.list                   — приватные группы бота
  GET  /api/v1/groups.history
  POST /api/v1/chat.postMessage              — отправка сообщения
  POST /api/v1/rooms.upload/<room_id>        — отправка файла (PDF)
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
from collections import deque
from dataclasses import dataclass
from typing import Any, Iterator, Optional

import requests

log = logging.getLogger(__name__)

HISTORY_PAGE_SIZE = 50
# сколько своих сообщений помним (id + текст) для защиты от циклов
OWN_MEMORY = 500


class RocketChatError(RuntimeError):
    """Ошибка REST API Rocket.Chat."""


@dataclass(frozen=True)
class Incoming:
    """Входящее сообщение из любого чата, где состоит бот."""

    room_id: str
    room_type: str          # 'dm' | 'channel' | 'group'
    room_name: str
    user_id: str
    username: str
    text: str
    ts: str                 # ISO-время сообщения (для курсора poll-а)
    mentioned_bot: bool
    msg_id: str = ""        # _id сообщения (для дедупликации)


def _ts_str(msg: dict) -> str:
    """ts приходит либо строкой ISO, либо {'$date': millis}."""
    ts = msg.get("ts")
    if isinstance(ts, dict):
        ms = ts.get("$date")
        if isinstance(ms, (int, float)):
            from datetime import datetime, timezone
            return (
                datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            )
    return str(ts or "")


class RocketChatClient:
    def __init__(self, url: str, username: str, password: str,
                 timeout: float = 15.0) -> None:
        if not url or not username or not password:
            raise RocketChatError(
                "RC_URL / RC_BOT_USER / RC_BOT_PASSWORD не заданы (см. .env.example)")
        self.base_url = url.rstrip("/")
        self.timeout = timeout
        self.bot_username = username
        self.user_id: Optional[str] = None
        self.session = requests.Session()
        self._apply_ssl_settings()
        self._login(username, password)
        # room_id -> ts последнего обработанного сообщения
        self._cursors: dict[str, str] = {}
        # --- защита от циклов на собственных ответах --------------------
        self._own_ids: set[str] = set()
        self._own_texts: set[str] = set()
        self._own_queue: deque[tuple[str, str]] = deque()
        # удачный способ загрузки файлов (начинаем с него в следующий раз)
        self._upload_ok: Optional[str] = None

    @staticmethod
    def _preview(text: Optional[str], limit: int = 160) -> str:
        """Текст для лога: в одну строку, обрезанный."""
        flat = " ".join((text or "").split())
        return flat if len(flat) <= limit else flat[:limit] + "…"

    def _apply_ssl_settings(self) -> None:
        """Настройка проверки SSL (RC_VERIFY_SSL / RC_CA_BUNDLE из .env)."""
        from config import SETTINGS
        if SETTINGS.rc_ca_bundle:
            self.session.verify = SETTINGS.rc_ca_bundle
            log.info("SSL: CA-бандл %s", SETTINGS.rc_ca_bundle)
        elif not SETTINGS.rc_verify_ssl:
            self.session.verify = False
            try:
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            except Exception:
                pass
            log.warning("SSL: проверка сертификата сервера ОТКЛЮЧЕНА "
                        "(RC_VERIFY_SSL=false) — только для доверенной сети!")

    # ------------------------------------------------------------------ core
    def _login(self, username: str, password: str) -> None:
        try:
            resp = self.session.post(
                f"{self.base_url}/api/v1/login",
                json={"user": username, "password": password},
                timeout=self.timeout,
            )
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            raise RocketChatError(f"Не удалось подключиться к {self.base_url}: {e}") from e
        if data.get("status") != "success":
            raise RocketChatError(f"Логин бота не прошёл: {data.get('error', data)}")
        self.user_id = data["data"]["userId"]
        self.session.headers.update({
            "X-Auth-Token": data["data"]["authToken"],
            "X-User-Id": self.user_id,
        })
        log.info("Rocket.Chat: вошли как %s (uid=%s)", username, self.user_id)

    def relogin(self) -> None:
        """Повторный вход после разрыва сессии."""
        from config import SETTINGS
        self.session = requests.Session()
        self._apply_ssl_settings()
        password = SETTINGS.rc_bot_password or os.environ.get("RC_BOT_PASSWORD", "")
        self._login(self.bot_username, password)
        self._cursors.clear()

    def _get(self, endpoint: str, **params: Any) -> dict:
        clean = {k: v for k, v in params.items() if v is not None}
        try:
            resp = self.session.get(
                f"{self.base_url}/api/v1/{endpoint}", params=clean,
                timeout=self.timeout)
        except requests.RequestException as e:
            raise RocketChatError(f"{endpoint}: сеть: {e}") from e
        try:
            data = resp.json()
        except ValueError as e:
            raise RocketChatError(f"{endpoint}: HTTP {resp.status_code}") from e
        if not data.get("success"):
            raise RocketChatError(f"{endpoint}: {data.get('error') or data}")
        return data

    # ------------------------------------------------------------------ out
    def _remember_own(self, msg_id: Optional[str], text: Optional[str]) -> None:
        """Запомнить своё исходящее сообщение (id + текст), чтобы не
        обработать его самому в следующем опросе (анти-цикл)."""
        norm_text = " ".join((text or "").split())
        mid = msg_id or ""
        self._own_ids.add(mid)
        if norm_text:
            self._own_texts.add(norm_text)
        self._own_queue.append((mid, norm_text))
        while len(self._own_queue) > OWN_MEMORY:
            old_id, old_text = self._own_queue.popleft()
            self._own_ids.discard(old_id)
            if old_text:
                self._own_texts.discard(old_text)

    def send_message(self, room_id: str, text: str) -> None:
        try:
            resp = self.session.post(
                f"{self.base_url}/api/v1/chat.postMessage",
                json={"roomId": room_id, "text": text},
                timeout=self.timeout)
        except requests.RequestException as e:
            raise RocketChatError(f"chat.postMessage: сеть: {e}") from e
        try:
            data = resp.json()
        except ValueError as e:
            raise RocketChatError(
                f"chat.postMessage: HTTP {resp.status_code}") from e
        if not data.get("success"):
            raise RocketChatError(f"chat.postMessage: {data.get('error') or data}")
        self._remember_own((data.get("message") or {}).get("_id"), text)
        log.info("Ответ → %s (%d симв.): %s",
                 room_id, len(text), self._preview(text))

    def send_long(self, room_id: str, text: str, chunk_limit: int = 3500) -> None:
        """Отправка длинного текста кусками (по строкам)."""
        if len(text) <= chunk_limit:
            self.send_message(room_id, text)
            return
        buf: list[str] = []
        size = 0
        for line in text.splitlines() or [text]:
            if buf and size + len(line) + 1 > chunk_limit:
                self.send_message(room_id, "\n".join(buf))
                buf, size = [], 0
            buf.append(line)
            size += len(line) + 1
        if buf:
            self.send_message(room_id, "\n".join(buf))

    # у части серверов/прокси rooms.upload отдаёт 404 для лички — пробуем
    # типовые эндпоинты загрузки по цепочке; в RC 8.x legacy upload-эндпоинты
    # удалены — остаётся двухшаговый rooms.media (+ rooms.mediaConfirm)
    _UPLOAD_ENDPOINTS = ("rooms.upload", "im.upload",
                         "channels.upload", "groups.upload")

    def upload_file(self, room_id: str, file_path: str, message: str = "") -> None:
        """Загрузка файла в чат (PDF и т.п.) с перебором способов при 404."""
        chain = list(self._UPLOAD_ENDPOINTS) + ["rooms.media"]
        if self._upload_ok and self._upload_ok in chain:
            chain = [self._upload_ok] + [e for e in chain if e != self._upload_ok]
        last_err: Optional[RocketChatError] = None
        for ep in chain:
            try:
                if ep == "rooms.media":
                    self._upload_media(room_id, file_path, message)
                else:
                    self._upload_via(ep, room_id, file_path, message)
                self._upload_ok = ep
                return
            except RocketChatError as e:
                last_err = e
                if "HTTP 404" not in str(e):
                    raise
                log.info("%s: 404 для комнаты %s — пробую следующий способ",
                         ep, room_id)
        assert last_err is not None
        raise last_err

    def _upload_media(self, room_id: str, file_path: str, message: str) -> None:
        """Rocket.Chat 6.10+/8.x: rooms.media -> rooms.mediaConfirm.

        Тип и имя передаём явно (Content-Type части + метаданные в `content`,
        финальное имя — `fileName` в mediaConfirm): иначе RC сохраняет файл
        как text/plain и при скачивании добавляет «.txt».
        """
        name = os.path.basename(file_path)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        meta = {"name": name, "type": mime,
                "size": os.path.getsize(file_path)}
        with open(file_path, "rb") as fh:
            resp = self.session.post(
                f"{self.base_url}/api/v1/rooms.media/{room_id}",
                files={"file": (name, fh, mime)},
                data={"content": json.dumps(meta)},
                timeout=120)
        try:
            data = resp.json()
        except ValueError as e:
            raise RocketChatError(
                f"rooms.media: HTTP {resp.status_code}: {resp.text[:120]!r}") from e
        if not data.get("success"):
            raise RocketChatError(f"rooms.media: {data.get('error') or data}")
        file_id = (data.get("file") or {}).get("_id")
        if not file_id:
            raise RocketChatError(f"rooms.media: нет file._id: {data}")
        resp = self.session.post(
            f"{self.base_url}/api/v1/rooms.mediaConfirm/{room_id}/{file_id}",
            json={**({"msg": message} if message else {}),
                  "fileName": name},
            timeout=120)
        try:
            data = resp.json()
        except ValueError as e:
            raise RocketChatError(
                f"rooms.mediaConfirm: HTTP {resp.status_code}: {resp.text[:120]!r}") from e
        if not data.get("success"):
            raise RocketChatError(
                f"rooms.mediaConfirm: {data.get('error') or data}")
        self._remember_own((data.get("message") or {}).get("_id"), message)
        log.info("Ответ → %s: файл %s (%d байт): %s",
                 room_id, os.path.basename(file_path),
                 os.path.getsize(file_path), self._preview(message))

    def _upload_via(self, endpoint: str, room_id: str,
                    file_path: str, message: str) -> None:
        with open(file_path, "rb") as fh:
            resp = self.session.post(
                f"{self.base_url}/api/v1/{endpoint}/{room_id}",
                data={"msg": message} if message else None,
                files={"file": (os.path.basename(file_path), fh)},
                timeout=120)
        try:
            data = resp.json()
        except ValueError as e:
            raise RocketChatError(
                f"{endpoint}: HTTP {resp.status_code}: {resp.text[:120]!r}") from e
        if not data.get("success"):
            raise RocketChatError(f"{endpoint}: {data.get('error') or data}")
        self._remember_own((data.get("message") or {}).get("_id"), message)
        log.info("Ответ → %s: файл %s (%d байт): %s",
                 room_id, os.path.basename(file_path),
                 os.path.getsize(file_path), self._preview(message))

    # ------------------------------------------------------------------ in
    def poll(self) -> list[Incoming]:
        """Собрать новые сообщения: личные чаты + заданный канал.

        Личка — отвечаем напрямую; канал (RC_STARTUP_CHANNEL) — только на
        упоминание @bot; приватные группы и прочие каналы не опрашиваются.
        """
        updates: list[Incoming] = []
        updates += self._poll_dms()
        updates += self._poll_rooms(
            "channel", "channels.list.joined", "channels.history")
        if updates:
            log.info("Опрос: %d новых сообщений", len(updates))
        return updates

    def _poll_dms(self) -> list[Incoming]:
        try:
            data = self._get("im.list")
        except RocketChatError as e:
            log.warning("im.list недоступен: %s", e)
            return []
        out: list[Incoming] = []
        for room in data.get("ims") or []:
            rid = room.get("_id")
            if not rid:
                continue
            try:
                # usernames: список строк либо объектов-участников (версии RC)
                usernames = [
                    u if isinstance(u, str) else (u.get("username") or "")
                    for u in room.get("usernames") or []
                ]
                other = next((u for u in usernames if u != self.bot_username), rid)
                for msg in self._fetch_history("im.history", rid):
                    inc = self._to_incoming(msg, "dm", rid, other)
                    if inc:
                        out.append(inc)
            except Exception as e:                       # noqa: BLE001
                log.warning("im-комната %s пропущена: %s", rid, e)
        return out

    def _poll_rooms(self, room_type: str, list_ep: str, hist_ep: str) -> list[Incoming]:
        from config import SETTINGS
        allowed = (SETTINGS.startup_channel or "").strip().lstrip("#").lower()
        try:
            data = self._get(list_ep)
        except RocketChatError as e:
            log.warning("%s недоступен: %s", list_ep, e)
            return []
        key = {"channel": "channels", "group": "groups"}[room_type]
        out: list[Incoming] = []
        for room in data.get(key) or []:
            rid, name = room.get("_id"), (room.get("name") or "").lower()
            # бот отвечает только в заданном канале; приватные группы — никогда
            if room_type == "group" or not allowed or name != allowed:
                continue
            try:
                for msg in self._fetch_history(hist_ep, rid):
                    inc = self._to_incoming(msg, room_type, rid, name)
                    if inc:
                        out.append(inc)
            except Exception as e:                       # noqa: BLE001
                log.warning("%s %s пропущена: %s", room_type, rid, e)
        return out

    def send_to_channel(self, channel: str, text: str) -> None:
        """Сообщение в канал/группу по имени (например 'PKRF_Data')."""
        name = (channel or "").strip().lstrip("#")
        if not name:
            raise RocketChatError("Канал не задан (RC_STARTUP_CHANNEL / ALERT_CHANNEL)")
        resp = self.session.post(
            f"{self.base_url}/api/v1/chat.postMessage",
            json={"channel": f"#{name}", "text": text},
            timeout=self.timeout)
        try:
            data = resp.json()
        except ValueError as e:
            raise RocketChatError(f"chat.postMessage: HTTP {resp.status_code}") from e
        if not data.get("success"):
            raise RocketChatError(f"chat.postMessage(#{name}): {data.get('error') or data}")
        self._remember_own((data.get("message") or {}).get("_id"), text)

    def _to_incoming(self, msg: dict, room_type: str,
                     room_id: str, room_name: str) -> Optional[Incoming]:
        user = msg.get("u") or {}
        msg_id = str(msg.get("_id") or "")
        text = msg.get("msg") or ""
        norm_text = " ".join(text.split())
        username = str(user.get("username") or "?")
        place = f"[{room_type} {room_name or room_id}]"

        def _skip(reason: str) -> None:
            log.debug("Пропущено %s @%s (id=%s): %s — %s",
                      place, username, msg_id, reason, self._preview(text))

        # --- анти-цикл: свои сообщения не обрабатываем -------------------
        # 1) по автору: uid и имя пользователя
        if user.get("_id") == self.user_id:
            _skip("своё (uid)")
            return None
        if username.lower() == self.bot_username.lower():
            _skip("своё (username)")
            return None
        # 2) точное совпадение id/текста ранее отправленного сообщения
        if msg_id and msg_id in self._own_ids:
            _skip("своё (id)")
            return None
        if norm_text and norm_text in self._own_texts:
            _skip("текст совпадает с отправленным ботом")
            log.info("Пропущено %s @%s (id=%s): текст сообщения совпадает "
                     "с ранее отправленным ботом: %s",
                     place, username, msg_id, self._preview(text))
            return None
        mentioned = any(
            m.get("username") == self.bot_username
            for m in msg.get("mentions") or []
        ) or text.lower().startswith(f"@{self.bot_username.lower()}")
        # в каналах отвечаем только на упоминание @bot
        if room_type != "dm" and not mentioned:
            _skip("канал без упоминания")
            return None
        log.info("Входящее %s @%s (id=%s): %s",
                 place, username, msg_id, self._preview(text))
        return Incoming(
            room_id=room_id,
            room_type=room_type,
            room_name=room_name,
            user_id=user.get("_id", ""),
            username=username,
            text=text,
            ts=_ts_str(msg),
            mentioned_bot=mentioned,
            msg_id=msg_id,
        )

    def _fetch_history(self, endpoint: str, room_id: str) -> Iterator[dict]:
        """Выдать новые сообщения комнаты; при первом опросе — только курсор.

        Нужен именно `oldest=cursor`: `latest` в Rocket.Chat означает «правая
        граница окна» и возвращает сообщения СТАРШЕ курсора — из-за этого
        курсор не двигался вперёд и старая история перечитывалась каждый цикл.
        `oldest` + `inclusive=false` отдаёт сообщения строго новее курсора.
        """
        params: dict[str, Any] = {
            "roomId": room_id, "count": HISTORY_PAGE_SIZE, "inclusive": "false"}
        cursor = self._cursors.get(room_id)
        if cursor:
            params["oldest"] = cursor
        try:
            data = self._get(endpoint, **params)
        except RocketChatError as e:
            log.warning("%s(%s): %s", endpoint, room_id, e)
            return iter(())
        msgs = list(reversed(data.get("messages") or []))  # было: новые сверху
        log.debug("%s(%s): получено %d сообщений", endpoint, room_id, len(msgs))
        if not cursor:
            # первый опрос: запоминаем позицию, старую историю не обрабатываем
            if msgs:
                self._cursors[room_id] = _ts_str(msgs[-1])
                log.info("Комната %s (%s): курсор установлен, старые сообщения (%d шт) "
                         "не обрабатываются", room_id, endpoint, len(msgs))
            return iter(())
        if msgs:
            self._cursors[room_id] = _ts_str(msgs[-1])
        return iter(msgs)


def rid_placeholder(room: dict) -> str:
    return room.get("_id") or "?"
