"""Маршрутизация: разбор запроса -> сервисы -> ответ в чат (текст или PDF)."""
from __future__ import annotations

import logging
import re
from collections import deque

import interval_service
import pdf_render
import protocol_service
import spec_service
from chat_parser import parse
from rc_client import Incoming, RocketChatClient

log = logging.getLogger(__name__)

HELP_TEXT = """*RocketBot* — ассистент по спецификациям и протоколам.

Команды (работают в личном чате с ботом; в каналах — с упоминанием):
  • `спецификация РК507-98.415М-220` — таблица норм спецификации
  • `рк507-98.415м-220` — то же, достаточно кода
  • `спецификация pdf РК507-98.415М-220` — таблица + PDF в чат
  • `список спецификаций [текст]` — какие спецификации есть
  • `температурные интервалы РК507-98.415М-220` — интервалы спецификации
  • `интервал -30...60 step 5` — профиль интервала со всеми точками
  • `список интервалов [текст]` — какие температурные профили есть
  • `протоколы мск 456` — сохранённые протоколы по МСК
  • `протокол ID 42` — реквизиты протокола
  • `протокол pdf мск 456 номера JN4450-JN4455` — протокол измерений PDF
  • `протокол pdf мск 456` — по всем номерам МСК (до 40 шт)
  • `протокол pdf ID 42` — PDF сохранённого протокола
  • `help` — эта справка

Источник данных — производственная БД (DashBoard_New). Бот только читает данные.
"""

ERROR_TEXT = ("Не удалось обработать запрос. Проверьте написание "
              "(например: `спецификация РК507-98.415М-220`) или отправьте `help`.")

# сколько последних сообщений помним как обработанные (дедупликация)
SEEN_MEMORY = 500


class CommandHandler:
    def __init__(self, client: RocketChatClient) -> None:
        self.client = client
        # анти-цикл/дубли: каждое сообщение обрабатываем ровно один раз
        self._seen_order: deque[str] = deque()
        self._seen_ids: set[str] = set()

    def _mark_seen(self, msg_id: str) -> bool:
        """True — сообщение ранее не обрабатывалось (и теперь помечено)."""
        if not msg_id:
            return True
        if msg_id in self._seen_ids:
            return False
        self._seen_ids.add(msg_id)
        self._seen_order.append(msg_id)
        while len(self._seen_order) > SEEN_MEMORY:
            self._seen_ids.discard(self._seen_order.popleft())
        return True

    # ---------------------------------------------------------------- api
    def handle(self, inc: Incoming) -> None:
        """Обработать одно входящее сообщение."""
        if not self._mark_seen(inc.msg_id):
            log.debug("Дубликат сообщения %s пропущен", inc.msg_id)
            return
        text = self._strip_mention(inc.text)
        log.info("Разбор запроса от @%s в %s: %r",
                 inc.username, inc.room_name or inc.room_type, text)
        try:
            parsed = parse(text)
        except Exception:                            # noqa: BLE001
            log.exception("Ошибка разбора сообщения (id=%s)", inc.msg_id)
            parsed = None
        if parsed is None:
            log.info("Разбор: не распознано → %s",
                     "сообщение об ошибке" if inc.room_type == "dm"
                     else "без ответа (канал)")
            if inc.room_type == "dm":
                self.client.send_message(inc.room_id, ERROR_TEXT)
            return
        intent, params = parsed["intent"], parsed["params"]
        log.info("Разбор: intent=%s params=%s", intent, params)
        try:
            getattr(self, f"_do_{intent}")(inc.room_id, params)
        except Exception as e:                       # noqa: BLE001
            log.exception("Ошибка обработки %s", intent)
            self.client.send_message(inc.room_id, f"[ERR] {type(e).__name__}: {e}")

    @staticmethod
    def _strip_mention(text: str) -> str:
        return re.sub(rf"@\S+\s*", "", text or "", count=1).strip()

    # ------------------------------------------------------------ intents
    def _do_help(self, room_id: str, params: dict) -> None:
        self.client.send_message(room_id, HELP_TEXT)

    def _do_spec_list(self, room_id: str, params: dict) -> None:
        res = spec_service.list_specs(params.get("search") or "")
        if res.get("error"):
            self.client.send_message(room_id, f"[ERR] {res['error']}")
            return
        self.client.send_long(room_id, spec_service.format_specs_list(res))

    def _do_spec_show(self, room_id: str, params: dict) -> None:
        spec = spec_service.get_spec(params.get("spc") or "")
        if spec.get("error"):
            self.client.send_long(room_id, self._error_text(spec))
            return
        msg = spec_service.format_spec_message(spec)
        # температурный интервал спецификации — сразу после таблицы норм
        if spec.get("profile") or spec.get("interval_name"):
            try:
                iv = interval_service.get_intervals_for_spec(spec["spc"])
                if not iv.get("error") and iv.get("intervals"):
                    prof = iv["intervals"][0]
                    msg += "\n\n" + interval_service.format_profile(
                        prof, "Температурный интервал")
            except Exception as e:                      # noqa: BLE001
                log.warning("interval для %s: %s", spec["spc"], e)
        self.client.send_long(room_id, msg)
        if params.get("pdf"):
            path = pdf_render.spec_pdf(
                spec, pdf_render.make_filename("spec", spec["spc"]))
            self.client.upload_file(
                room_id, path, message=f"Спецификация {spec['spc']} (PDF)")

    def _do_intervals(self, room_id: str, params: dict) -> None:
        if params.get("spc"):
            res = interval_service.get_intervals_for_spec(params["spc"])
            self.client.send_long(
                room_id, interval_service.format_intervals_for_spec(res))
            return
        prof = interval_service.get_profile(params.get("profile") or "")
        if prof.get("error"):
            self.client.send_long(room_id, self._error_text(prof))
            return
        self.client.send_long(
            room_id, interval_service.format_profile(prof, "Температурный профиль"))

    def _do_interval_list(self, room_id: str, params: dict) -> None:
        res = interval_service.list_profiles(params.get("search") or "")
        if res.get("error"):
            self.client.send_message(room_id, f"[ERR] {res['error']}")
            return
        self.client.send_long(room_id, interval_service.format_profiles_list(res))

    def _do_protocol_search(self, room_id: str, params: dict) -> None:
        if params.get("protokol_id") and not params.get("msk"):
            info = protocol_service.get_protocol_info(int(params["protokol_id"]))
            self.client.send_long(room_id, protocol_service.format_protocol_info(info))
            return
        res = protocol_service.search_protocols(
            msk=params.get("msk"),
            numbers=params.get("numbers"),
            psi_type=params.get("psi_type"))
        self.client.send_long(room_id, protocol_service.format_search_result(res))

    def _do_protocol_info(self, room_id: str, params: dict) -> None:
        info = protocol_service.get_protocol_info(int(params["protokol_id"]))
        self.client.send_long(room_id, protocol_service.format_protocol_info(info))

    def _do_protocol_pdf(self, room_id: str, params: dict) -> None:
        msk = params.get("msk")
        numbers = params.get("numbers")
        pid = params.get("protokol_id")

        # «протокол pdf ID 42» -> берём МСК и номера сохранённого протокола
        if not msk and not numbers and pid:
            info = protocol_service.get_protocol_info(int(pid))
            if info.get("error"):
                self.client.send_long(room_id, self._error_text(info))
                return
            msk = info.get("msk")
            numbers = info.get("numbers") or None

        data = protocol_service.collect_measurements(msk=msk, numbers=numbers)
        if data.get("error"):
            self.client.send_long(room_id, self._error_text(data))
            return
        path = pdf_render.protocol_pdf(
            data, pdf_render.make_filename("protocol", data.get("msk") or "x"))
        nums = data.get("numbers") or []
        caption = (f"Протокол: МСК {data.get('msk') or '—'},"
                   f" спецификация {data.get('spc') or '—'},"
                   f" резонаторов {len(nums)}")
        self.client.upload_file(room_id, path, message=caption)

    # ---------------------------------------------------------------- misc
    @staticmethod
    def _error_text(res: dict) -> str:
        msg = f"[ERR] {res.get('error')}"
        if res.get("hint"):
            msg += f"\n  → {res['hint']}"
        candidates = res.get("candidates") or []
        if candidates:
            shown = ", ".join(str(c) for c in candidates[:10])
            msg += f"\n  Варианты: {shown}"
        return msg
