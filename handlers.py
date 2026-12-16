"""Маршрутизация: разбор запроса -> сервисы -> ответ в чат (текст или PDF)."""
from __future__ import annotations

import logging
import os
import re
import time
from collections import deque
from typing import Optional

import ai_parser
import chat_parser
import command_service
import error_log_service
import graph_service
import interval_service
import pdf_render
import protocol_service
import spec_service
import stats_service
import sqlweb_llm
import sqlweb_service
from sqlweb_client import SqlWebError
from chat_parser import parse as _parse_commands
from chat_parser import mask_password
from config import SETTINGS
from rc_client import Incoming, RocketChatClient, RocketChatError
from spec_resolver import SPEC_MODEL_RE

log = logging.getLogger(__name__)

HELP_TEXT = """*RocketBot* — ассистент по спецификациям и протоколам.

Команды (работают только в личном чате с ботом; в каналах бот не отвечает):
  • `спецификация РК507-98.415М-220` — таблица норм спецификации
  • `рк507-98.415м-220` — то же, достаточно кода
  • `спецификация РК411` / `РК411` — по имени или части имени: если подходящих несколько — бот выведет нумерованный список, ответьте номером
  • `спецификация pdf РК507-98.415М-220` — таблица + PDF в чат
  • `список спецификаций [текст]` — какие спецификации есть
  • `температурные интервалы РК507-98.415М-220` — интервалы спецификации
  • `интервал -30...60 step 5` — профиль интервала со всеми точками
  • `список интервалов [текст]` — какие температурные профили есть
  • `протоколы мск 426-770` — поиск по части номера МСК
  • `протокол ID 42` — реквизиты протокола
  • если МСК, замеров или спецификаций несколько — бот выведет нумерованный список, ответьте номером («отмена» — сброс)
  • `протокол pdf мск 456 номера JN4450-JN4455` — протокол измерений PDF
  • `протокол pdf мск 456` — по всем номерам МСК (до 40 шт)
  • `протокол pdf ID 42` — PDF сохранённого протокола
  • `тчх <номер>` / `график JN4450` — все замеры резонатора: спецификация с измерениями + графики ТЧХ и R прямо в чат
  • `статистика мск 456 [Tmax/Tmin | FL | C0 | Rmax-Rmin | все]` — статистика измерений ПСИ (N, мин/макс, среднее, медиана, СтОткл, выбросы IQR, брак по нормам); без параметра — F/R; + график плотности распределения
  • `статистика мск 26-6537, 26-6597, 26-6601 [по Tmin]` — то же по нескольким МСК через запятую (и/или «и»); бот спросит: одна общая сводка по всем МСК (или «общая» в запросе) либо раздельно по каждому МСК («раздельно»); если у какого-то МСК несколько замеров — бот спросит замер для каждого (замеры без ID различаются датой)
  • `статистика JN4450-JN4460` — то же по номерам резонаторов
  • `статистика тип РК450 за 2024 [F/R]` — статистика по типу резонаторов за период: за 2024, за 01.2024-06.2024, за 01.01.2024-30.06.2024, за январь 2025, за последние 30 дней / квартал / год
  • `статистика pdf мск 456` / `статистика pdf тип РК450 за 2024` — то же + PDF-отчёт (таблица + графики плотности) в чат
  • `sql help` — режим SQL-сервера (Sql-web-client): подключения, таблицы,
    данные, SQL, экспорт. Вход `sql вход <логин> <пароль>` — только роль «Администратор»
  • `sql ai <описание>` — LLM сама напишет SQL по фразе и выполнит его
    (SELECT сразу, изменения — после подтверждения; SQLWEB_LLM_SQL)
  • `sql показать <описание>` — LLM напишет SQL по фразе и выведет его
    в чат без выполнения — проверка запроса перед запуском
  • `Команда <имя> [<данные> …]` — выполнить сохранённую SQL-команду
    (данные — каждое в своих угловых скобках, например `Команда <стат> <456> <FL>`)
  • `список команд [категория <имя>]` — доступные вам сохранённые команды;
    `список категорий` — категории
  • `вход <логин> <пароль>` — вход для команд с доступом по роли
    (логин/пароль как у `sql вход`, роль любая); `выход` — закрыть сессию
  • `help` — эта справка

Источник данных — производственная БД (DashBoard_New). Бот только читает данные.

Нестандартные формулировки (без ключевых слов) бот разбирает через LLM,
если задан LLM_BASE_URL (.env); иначе — только точные команды выше.
"""

ERROR_TEXT = ("Не удалось обработать запрос. Проверьте написание "
              "(например: `спецификация РК507-98.415М-220`) или отправьте `help`.")

# сколько последних сообщений помним как обработанные (дедупликация)
SEEN_MEMORY = 500

# интенты сохранённых команд (command_service) — обрабатываются с inc
# (нужен user_id для сессий/прав), см. _do_user_command
_SAVED_CMD_INTENTS = frozenset({
    "cmd_run", "cmd_save", "cmd_modify", "cmd_delete", "cmd_show",
    "cmd_list", "cmd_categories", "user_login", "user_logout",
})


class CommandHandler:
    def __init__(self, client: RocketChatClient) -> None:
        self.client = client
        # анти-цикл/дубли: каждое сообщение обрабатываем ровно один раз
        self._seen_order: deque[str] = deque()
        self._seen_ids: set[str] = set()
        self._pending: dict[str, dict] = {}
        # телеметрия последнего сообщения (для «Метрик» веб-консоли)
        self._last_engagement: Optional[dict] = None
        self._used_llm = False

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
        """Обработать одно входящее сообщение (с телеметрией для «Метрик»)."""
        if not self._mark_seen(inc.msg_id):
            log.debug("Дубликат сообщения %s пропущен", inc.msg_id)
            return
        text = self._strip_mention(inc.text)
        # пароль из «sql вход …» не попадает в логи (и телеметрию ниже)
        log.info("Разбор запроса от @%s в %s: %r",
                 inc.username, inc.room_name or inc.room_type,
                 mask_password(text))
        started = time.monotonic()
        try:
            self._handle_inner(inc, text)
        finally:
            # телеметрия «Метрик» веб-консоли: каждая команда бота пишется в
            # bot_engagement_events (intent, отклик, LLM-доля) — раньше
            # писались только тесты парсера из веб-консоли, поэтому реальные
            # пользователи и активность в разделе всегда были нулевые.
            # Пароль «sql вход …» маскируется до телеметрии (и в логе выше).
            self._log_engagement_safely(
                inc, mask_password(text), started)

    def _handle_inner(self, inc: Incoming, text: str) -> None:
        try:
            if self._consume_pending(inc.room_id, text):
                return
        except Exception as e:                       # noqa: BLE001
            log.exception("Ошибка обработки выбора (id=%s)", inc.msg_id)
            self.client.send_message(
                inc.room_id, f"[ERR] {type(e).__name__}: {e}")
            return
        try:
            parsed = _parse_commands(text)
        except Exception:                            # noqa: BLE001
            log.exception("Ошибка разбора сообщения (id=%s)", inc.msg_id)
            parsed = None
        used_llm = False
        if parsed is None:
            # вошедший в SQL-режим пишет фразу — пробуем понять её как
            # команду режима (LLM, отключаемо SQLWEB_LLM_ENABLED)
            parsed = self._sqlweb_nl_parse(inc, text)
            used_llm = parsed is not None
        if parsed is None:
            parsed = self._ai_parse(text)
            used_llm = parsed is not None
        if parsed is None:
            log.info("Разбор: не распознано → сообщение об ошибке")
            self.client.send_message(inc.room_id, ERROR_TEXT)
            self._last_engagement = {"intent": "unrecognized", "success": False}
            return
        intent, params = parsed["intent"], parsed["params"]
        log.info("Разбор: intent=%s params=%s", intent, params)
        try:
            if intent == "sqlweb":
                # режим SQL-сервера: нужен user_id для сессий + подтверждения
                self._do_sqlweb(inc, params)
                self._last_engagement = {
                    "intent": f"sqlweb.{(params or {}).get('cmd') or 'help'}",
                    "success": True}
            elif intent in _SAVED_CMD_INTENTS:
                # сохранённые команды: нужен user_id для сессий и прав
                self._do_user_command(inc, intent, params)
                self._last_engagement = {"intent": intent, "success": True}
            else:
                getattr(self, f"_do_{intent}")(inc.room_id, params)
                self._last_engagement = {"intent": intent, "success": True}
        except Exception as e:                       # noqa: BLE001
            log.exception("Ошибка обработки %s", intent)
            self.client.send_message(inc.room_id, f"[ERR] {type(e).__name__}: {e}")
            self._last_engagement = {"intent": intent, "success": False}

    def _log_engagement_safely(self, inc: Incoming, text: str,
                               started: float) -> None:
        """Записать событие активности (никогда не бросает)."""
        try:
            info = getattr(self, "_last_engagement", None) or {}
            intent = str(info.get("intent") or "unknown")
            success = bool(info.get("success", False))
            used_llm = bool(getattr(self, "_used_llm", False))
            self._last_engagement = None
            self._used_llm = False
            error_log_service.log_engagement(
                inc.username or "unknown", intent,
                room_id=inc.room_id,
                command_text=chat_parser.mask_password(text or "")[:1000],
                response_ms=max(1, int((time.monotonic() - started) * 1000)),
                success=success, used_llm=used_llm)
        except Exception:                            # noqa: BLE001
            log.debug("Телеметрия engagement не записана", exc_info=True)

    def _ai_parse(self, text: str) -> Optional[dict]:
        """Фолбэк-разбор через LLM (аналог nl_query в Assistant)."""
        if not SETTINGS.llm_enabled:
            return None
        try:
            parsed = ai_parser.parse(text)
        except Exception:                            # noqa: BLE001
            log.exception("Ошибка AI-разбора")
            return None
        if parsed:
            log.info("Разбор (AI): intent=%s params=%s",
                     parsed["intent"], parsed["params"])
            self._used_llm = True
        return parsed

    def _sqlweb_nl_parse(self, inc: Incoming, text: str) -> Optional[dict]:
        """Естественная фраза -> команда SQL-режима (LLM, отключаемо).

        Работает только для вошедших в SQL-режим: без сессии фразы не
        трогаем, чтобы не мешать обычным командам бота. Включатель —
        SQLWEB_LLM_ENABLED (плюс общий LLM_ENABLED).
        """
        if not SETTINGS.sqlweb_llm_enabled:
            return None
        user_id = inc.user_id or f"room:{inc.room_id}"
        if sqlweb_service.session_info(user_id) is None:
            return None
        try:
            parsed = sqlweb_llm.parse_command(text)
        except Exception:                            # noqa: BLE001
            log.exception("Ошибка LLM-разбора фразы (SQL-режим)")
            return None
        if parsed:
            self._used_llm = True
        return parsed

    @staticmethod
    def _strip_mention(text: str) -> str:
        return re.sub(rf"@\S+\s*", "", text or "", count=1).strip()

    # ------------------------------------------------- выбор из списка
    _CANCEL_RE = re.compile(r"^(?:отмена|cancel|стоп)\s*$", re.I)

    def _consume_pending(self, room_id: str, text: str) -> bool:
        """Обработать ответ-выбор («1», «отмена») для активного списка."""
        pend = self._pending.get(room_id)
        if not pend:
            return False
        low = (text or "").strip().lower()
        if self._CANCEL_RE.match(low):
            del self._pending[room_id]
            log.info("Выбор отменён (комната %s)", room_id)
            self.client.send_message(room_id, "Выбор отменён.")
            self._last_engagement = {"intent": "select.cancel",
                                      "success": True}
            return True
        if pend.get("kind") == "sql_confirm":
            # подтверждение операции SQL-режима: «да» / «нет» / «отмена»
            return self._consume_sql_confirm(room_id, pend, low)
        m = re.fullmatch(r"\d{1,3}", low)
        if not m:
            # не цифра — новая команда в момент активного выбора:
            # обрабатываем её как обычно (выбор продолжает ждать)
            return False
        options = pend["options"]
        idx = int(m.group(0)) - 1
        if not 0 <= idx < len(options):
            self.client.send_message(
                room_id, f"Укажите номер 1–{len(options)} или «отмена».")
            self._last_engagement = {"intent": "select.retry",
                                      "success": False}
            return True
        del self._pending[room_id]
        log.info("Выбор %d из %d (комната %s)", idx + 1, len(options), room_id)
        self._last_engagement = {"intent": f"select.{pend['kind']}",
                                  "success": True}
        if pend["kind"] == "msk":
            self._msk_flow(room_id, options[idx], pend.get("params") or {})
        elif pend["kind"] == "stat_mode":
            # выбрали режим объединения статистики нескольких МСК
            stat_params = dict(pend.get("params") or {})
            stat_params["mode"] = options[idx]
            self._do_stat(room_id, stat_params)
        elif pend["kind"] == "stat_measure":
            stat_params = dict(pend.get("params") or {})
            stat_params["measure_id"] = options[idx]
            self._do_stat(room_id, stat_params)
        elif pend["kind"] == "spec":
            # выбрали спецификацию из нумерованного списка (часть имени,
            # например «РК411»): продолжаем исходный запрос с точным именем
            spec_params = dict(pend.get("params") or {})
            spec_params["spc"] = options[idx]
            if pend.get("next") == "intervals":
                self._do_intervals(room_id, spec_params)
            else:
                self._do_spec_show(room_id, spec_params)
        elif pend["kind"] == "stat_measure_msk":
            # выбрали замер для одного МСК из перечня — фиксируем и спрашиваем
            # следующий МСК, либо считаем статистику по всем выбранным
            stat_params = dict(pend.get("params") or {})
            chosen: dict = dict(stat_params.get("measure_ids") or {})
            chosen[pend.get("msk")] = options[idx]
            stat_params["measure_ids"] = chosen
            by_msk = {k: v for k, v in (pend.get("by_msk") or {}).items()
                      if k != pend.get("msk")}
            if by_msk:
                next_msks = [m for m in (stat_params.get("msks") or [])
                             if m in by_msk]
                next_msk = next_msks[0] if next_msks else next(iter(by_msk))
                stat_params.pop("measure_id", None)
                self._ask_measure_for_msk(
                    room_id, next_msk, by_msk, stat_params,
                    {"msks_resolved": None})
            else:
                stat_params.pop("measure_id", None)
                self._do_stat(room_id, stat_params)
        else:
            self._measure_flow(room_id, pend["msk"], options[idx],
                               pend.get("params") or {})
        return True

    def _resolve_msk(self, room_id: str, params: dict) -> None:
        """Поиск МСК по подстроке в psidata (как search_archive_msk в Archive_View)."""
        msk = params.get("msk") or ""
        variants = protocol_service.search_msk_variants(msk)
        if not variants:
            log.info("МСК %r: подстрочных совпадений в psidata нет", msk)
            res = protocol_service.search_protocols(
                msk=msk, numbers=params.get("numbers"),
                psi_type=params.get("psi_type"))
            self.client.send_long(room_id, protocol_service.format_search_result(res))
            return
        if len(variants) > 1:
            lines = [f"По «{msk}» найдено МСК: {len(variants)}. Укажите номер:"]
            for i, v in enumerate(variants, 1):
                lines.append(f"  {i}. {v}")
            self.client.send_long(room_id, "\n".join(lines))
            self._pending[room_id] = {"kind": "msk", "options": variants,
                                      "params": params}
            log.info("МСК по %r: %d шт → ожидание выбора", msk, len(variants))
            return
        self._msk_flow(room_id, variants[0], params)

    def _msk_flow(self, room_id: str, msk: str, params: dict) -> None:
        """Точный МСК найден: один замер — сразу, несколько — список на выбор."""
        measures = protocol_service.measurements_for_msk(msk)
        if not measures:
            self.client.send_message(
                room_id, f"[ERR] В psidata нет записей для МСК {msk}")
            return
        if len(measures) > 1 and not params.get("numbers"):
            lines = [f"МСК {msk}: замеров {len(measures)}. Укажите номер замера:"]
            for i, mm in enumerate(measures, 1):
                lines.append(
                    f"  {i}. ID {mm['measure_id'] or '—'}"
                    f" | {mm['date'] or '—'} | записей {mm['count']}"
                    f" | Спец {mm['spc'] or '—'}")
            self.client.send_long(room_id, "\n".join(lines))
            self._pending[room_id] = {
                "kind": "measure", "msk": msk,
                "options": [mm["measure_id"] for mm in measures],
                "params": params}
            log.info("МСК %s: %d замеров → ожидание выбора", msk, len(measures))
            return
        self._measure_flow(room_id, msk, measures[0]["measure_id"], params)

    def _measure_flow(self, room_id: str, msk: str, measure_id,
                      params: dict) -> None:
        if params.get("pdf"):
            self._protocol_pdf(room_id, msk=msk, numbers=params.get("numbers"),
                               measure_id=measure_id)
            return
        summary = protocol_service.measure_summary(msk, measure_id)
        if not summary.get("error") and not summary.get("protocol_n"):
            try:
                prot = protocol_service.search_protocols(msk=msk, limit=1)
                if prot.get("protocols"):
                    summary["protocol_n"] = \
                        prot["protocols"][0].get("protokol_n")
            except Exception:                          # noqa: BLE001
                pass
        self.client.send_long(
            room_id, protocol_service.format_measure_summary(summary))
        if not summary.get("error"):
            # сам протокол — тем же вложением, что и таблица спецификации
            self._protocol_pdf(room_id, msk=msk, numbers=params.get("numbers"),
                               measure_id=measure_id)

    # ------------------------------------------------------------ intents
    def _do_help(self, room_id: str, params: dict) -> None:
        msg = HELP_TEXT
        # раздел общих сохранённых команд (уровень «Общая»); при недоступной
        # БД справка остаётся обычной — без списка
        try:
            public = command_service.public_commands()
            if public:
                lines = ["", "Сохранённые общие команды (вызов: "
                         "`Команда <имя> [<данные> …]`):"]
                for c in public[:40]:
                    args = ""
                    ph = sorted({int(n) for n in
                                 command_service.PLACEHOLDER_RE.findall(
                                     c["body"])})
                    if ph:
                        args = " " + " ".join(
                            f"<{i}>" for i in range(1, max(ph) + 1))
                    cat = (f" — категория «{c['category']}»"
                           if c["category"] != command_service.DEFAULT_CATEGORY
                           else "")
                    lines.append(f"  • `Команда <{c['name']}>{args}`{cat}")
                if len(public) > 40:
                    lines.append(f"  … и ещё {len(public) - 40} — "
                                 "`список команд`")
                msg = HELP_TEXT + "\n" + "\n".join(lines)
        except Exception:                              # noqa: BLE001
            log.debug("HELP: список общих команд недоступен", exc_info=True)
        self.client.send_message(room_id, msg)

    # сколько графиков плотности отправляем в чат за один запрос
    _STAT_MAX_PLOTS = 4

    def _do_stat(self, room_id: str, params: dict) -> None:
        log.info("Команда «статистика» (room %s): МСК=%r, МСК-список=%r, "
                 "номера=%s, замер=%r, замеры=%r, спец=%r, тип=%r, "
                 "параметры=%s, период=%s..%s, pdf=%s",
                 room_id, params.get("msk"), params.get("msks"),
                 params.get("numbers"), params.get("measure_id"),
                 params.get("measure_ids"), params.get("spc"),
                 params.get("rtype"), params.get("fields"),
                 params.get("date_from"), params.get("date_to"),
                 bool(params.get("pdf")))
        res = stats_service.compute_stats(
            msk=params.get("msk"),
            msks=params.get("msks"),
            numbers=params.get("numbers"),
            measure_id=params.get("measure_id"),
            measure_ids=params.get("measure_ids"),
            field=params.get("field"),
            fields=params.get("fields"),
            spc=params.get("spc"),
            rtype=params.get("rtype"),
            mode=params.get("mode"),
            date_from=params.get("date_from"),
            date_to=params.get("date_to"))
        if res.get("ask_mode"):
            # несколько МСК без указания режима — спрашиваем: общая или раздельно
            msks = res.get("msks") or []
            self.client.send_long(room_id, (
                f"Запрошено МСК: *{', '.join(msks)}*.\n"
                "Как считать статистику?\n"
                "  1. Общая — одна сводка по всем МСК вместе\n"
                "  2. Раздельно — по каждому МСК своя секция\n"
                "_(можно также писать «общая»/«раздельно» прямо в запросе)_"))
            self._pending[room_id] = {
                "kind": "stat_mode",
                "options": ["combined", "split"],
                "params": {k: v for k, v in params.items()
                           if k not in ("measure_id", "spc")}}
            log.info("Статистика: %d МСК — запрошен режим (общая/раздельно)",
                     len(msks))
            return
        if res.get("choose_measures_msk"):
            # несколько замеров у нескольких МСК — по каждому МСК отдельный
            # выбор: предлагаем выбрать для первого неоднозначного МСК,
            # остальные запоминаем в контексте
            by_msk = res["choose_measures_msk"]
            pending_msks = [m for m in (params.get("msks") or [])
                            if m in by_msk]
            first_msk = pending_msks[0] if pending_msks else next(iter(by_msk))
            self._ask_measure_for_msk(room_id, first_msk, by_msk, params, res)
            return
        if res.get("choose_measures"):
            measures = res["choose_measures"]
            lines = [f"МСК {res.get('msk') or '—'}: замеров "
                     f"{len(measures)}. Укажите номер замера:"]
            for i, mm in enumerate(measures, 1):
                lines.append(f"  {i}. {self._measure_label(mm)} | записей {mm['count']}")
            self.client.send_long(room_id, "\n".join(lines))
            pending_params = {k: v for k, v in params.items()
                              if k not in ("measure_id", "spc")}
            # сохраняем разрешённый вариант МСК (как он записан в psidata,
            # например «26-6538****»): иначе повторная выборка после выбора
            # замера снова промахнётся мимо точного совпадения
            if res.get("msk_resolved"):
                pending_params["msk"] = res["msk_resolved"]
            if res.get("msks_resolved"):
                resolved = res["msks_resolved"]
                if pending_params.get("msks"):
                    pending_params["msks"] = [
                        resolved.get(m, m)
                        for m in pending_params["msks"]]
            self._pending[room_id] = {
                "kind": "stat_measure",
                "options": [self._measure_key(mm) for mm in measures],
                "params": pending_params}
            log.info("Статистика МСК %s (в psidata: %s): %d замеров → "
                     "ожидание выбора", params.get("msk"),
                     res.get("msk_resolved") or params.get("msk"), len(measures))
            return
        if res.get("error"):
            log.warning("Статистика: ошибка для room %s — %s (hint: %s, "
                        "варианты МСК: %s)", room_id, res["error"],
                        res.get("hint"), res.get("msk_variants") or "нет")
            self.client.send_long(room_id, self._error_text(res))
            return
        msg = stats_service.format_stats_message(res)
        log.info("Статистика: ответ для room %s готов — секций %d, записей %d, "
                 "сообщение %d симв.", room_id, len(res.get("sections") or []),
                 res.get("records") or 0, len(msg))
        if params.get("pdf"):
            key = (params.get("rtype") or params.get("spc")
                   or (", ".join(params.get("msks") or [])
                       if params.get("msks") else params.get("msk"))
                   or "stat")
            try:
                path = pdf_render.stats_pdf(
                    res, pdf_render.make_filename("stats", key))
            except Exception as e:                      # noqa: BLE001
                log.exception("PDF статистики")
                self.client.send_long(
                    room_id,
                    f"[ERR] Не удалось сформировать PDF: {e}\n\n{msg}")
                return
            self.client.send_long(room_id, msg)
            self._send_file(room_id, path, message="Статистика измерений (PDF)")
            return
        self.client.send_long(room_id, msg)
        self._send_density(room_id, res)

    def _send_density(self, room_id: str, res: dict) -> None:
        """Графики плотности распределения по рассчитанным параметрам."""
        sent = 0
        for sec in res.get("sections") or []:
            for param in sec.get("order") or []:
                if sent >= self._STAT_MAX_PLOTS:
                    return
                s = sec["stats"][param]
                if len(s.get("values") or []) < 5:
                    continue
                try:
                    png = pdf_render.density_chart_png({
                        "values": s["values"],
                        "title": (f"Плотность распределения — {param}"
                                  + (f", {sec['spc']}" if sec.get("spc") else "")),
                        "xlabel": param,
                        "norm_min": s.get("norm_min"),
                        "norm_max": s.get("norm_max"),
                    })
                except Exception as e:                  # noqa: BLE001
                    log.warning("Плотность %s (%s): %s", param,
                                sec.get("spc"), e)
                    if sent == 0:
                        self.client.send_message(
                            room_id,
                            f"[ERR] Не удалось построить график плотности: {e}\n"
                            "Установите matplotlib и numpy: "
                            "pip install matplotlib numpy")
                    return
                self.client.upload_file(
                    room_id, png,
                    message=(f"Плотность распределения {param}"
                             + (f" — {sec['spc']}" if sec.get("spc") else "")
                             + f", N={s['n']}"))
                sent += 1

    @staticmethod
    def _measure_key(mm: dict):
        """Ключ выбора замера: ID (int) или дата (для замеров без ID).

        Замеры с NULL/одинаковым Measure_ID различаются датой — тогда
        выбор задаётся строкой-датой.
        """
        if mm.get("measure_id") is not None:
            return int(mm["measure_id"])
        return str(mm.get("date") or "").strip()

    @staticmethod
    def _measure_label(mm: dict) -> str:
        mid = mm.get("measure_id")
        date = mm.get("date") or "—"
        return f"ID {mid} | {date}" if mid is not None else f"дата {date}"

    def _ask_measure_for_msk(self, room_id: str, msk: str,
                             by_msk: dict, params: dict, res: dict) -> None:
        """Спросить замер для одного МСК из перечня (много-МСК запрос).

        Выбранные ранее замеры копятся в params['measure_ids']; после выбора
        последнего МСК запускаем расчёт статистики по всем выбранным.
        """
        measures = by_msk[msk]
        remaining = [m for m in by_msk if m != msk]
        head = (f"МСК *{msk}*: замеров {len(measures)}. Укажите номер замера")
        if remaining:
            head += (f" (осталось МСК после этого: "
                     f"{len(remaining)})")
        lines = [head + ":"]
        for i, mm in enumerate(measures, 1):
            lines.append(f"  {i}. {self._measure_label(mm)} | записей {mm['count']}")
        self.client.send_long(room_id, "\n".join(lines))
        pending_params = {k: v for k, v in params.items()
                          if k not in ("measure_id", "spc")}
        # МСК уже разрешены в values psidata — фиксируем, чтобы повторные
        # выборки не промахивались
        if res.get("msks_resolved"):
            resolved = res["msks_resolved"]
            pending_msks = [resolved.get(m, m)
                           for m in (pending_params.get("msks") or [])]
            pending_params["msks"] = pending_msks
            pending_params["msk"] = pending_msks[0] if pending_msks else None
        pending_params.setdefault("measure_ids", {})
        self._pending[room_id] = {
            "kind": "stat_measure_msk",
            "msk": msk,
            "options": [self._measure_key(mm) for mm in measures],
            "by_msk": by_msk,
            "params": pending_params}
        log.info("Статистика: МСК %s из перечня (%d всего, замеров %d) → "
                 "ожидание выбора", msk, len(by_msk), len(measures))

    def _do_spec_list(self, room_id: str, params: dict) -> None:
        res = spec_service.list_specs(params.get("search") or "")
        if res.get("error"):
            self.client.send_message(room_id, f"[ERR] {res['error']}")
            return
        self.client.send_long(room_id, spec_service.format_specs_list(res))

    def _do_spec_show(self, room_id: str, params: dict) -> None:
        spec = spec_service.get_spec(params.get("spc") or "", auto_pick=False)
        if spec.get("error"):
            if spec.get("choose") and spec.get("candidates"):
                # неоднозначный запрос («РК411», часть имени) — нумерованный
                # выбор спецификации оператором
                self._ask_spec_choice(room_id, params, spec)
                return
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
            self._send_file(
                room_id, path, message=f"Спецификация {spec['spc']} (PDF)")

    def _ask_spec_choice(self, room_id: str, params: dict, res: dict,
                         next_action: str = "show") -> None:
        """Нумерованный выбор спецификации при неоднозначном запросе.

        Оператору выводится список «1. | 2. | 3. …»; ответ номером
        обрабатывается в _consume_pending (kind='spec'), «отмена» — сброс.
        """
        candidates = res.get("candidates") or []
        query = params.get("spc") or ""
        total = res.get("total") or len(candidates)
        lines = [f"По запросу «{query}» найдено спецификаций: {total}."
                 " Укажите номер:"]
        for i, name in enumerate(candidates, 1):
            lines.append(f"  {i}. {name}")
        if res.get("truncated"):
            lines.append(f"  … показано {len(candidates)} из {total} —"
                         " уточните запрос (например, добавьте частоту:"
                         " `РК411-98.415М-220`)")
        lines.append("_Напишите номер спецификации или «отмена»._")
        self.client.send_long(room_id, "\n".join(lines))
        self._pending[room_id] = {
            "kind": "spec",
            "options": candidates,
            "params": params,
            "next": next_action,
        }
        log.info("Спецификации по %r: %d (всего %s) → ожидание выбора",
                 query, len(candidates), total)

    def _do_intervals(self, room_id: str, params: dict) -> None:
        if params.get("spc"):
            res = interval_service.get_intervals_for_spec(
                params["spc"], auto_pick=False)
            if res.get("error") and res.get("choose") and res.get("candidates"):
                self._ask_spec_choice(room_id, params, res,
                                      next_action="intervals")
                return
            self.client.send_long(
                room_id, interval_service.format_intervals_for_spec(res))
            return
        prof = interval_service.get_profile(params.get("profile") or "")
        if prof.get("error"):
            # «температурные интервалы РК411» — это имя/часть имени
            # спецификации, а не профиль: предлагаем выбор спецификации
            target = (params.get("profile") or "").strip()
            if target and re.fullmatch(SPEC_MODEL_RE.pattern, target, re.I):
                res = interval_service.get_intervals_for_spec(
                    target, auto_pick=False)
                if res.get("choose") and res.get("candidates"):
                    p2 = dict(params)
                    p2["spc"] = target
                    p2.pop("profile", None)
                    self._ask_spec_choice(room_id, p2, res,
                                          next_action="intervals")
                    return
                if not res.get("error"):
                    self.client.send_long(
                        room_id,
                        interval_service.format_intervals_for_spec(res))
                    return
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
        if (params.get("protokol_id") and not params.get("msk")
                and not params.get("numbers")):
            info = protocol_service.get_protocol_info(int(params["protokol_id"]))
            self.client.send_long(room_id, protocol_service.format_protocol_info(info))
            return
        if params.get("msk") and not params.get("numbers"):
            self._resolve_msk(room_id, params)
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

        if msk and not numbers:
            self._resolve_msk(room_id, {**params, "msk": msk, "pdf": True})
            return
        self._protocol_pdf(room_id, msk=msk, numbers=numbers, measure_id=None)

    def _protocol_pdf(self, room_id: str, msk, numbers, measure_id) -> None:
        data = protocol_service.collect_measurements(
            msk=msk, numbers=numbers, measure_id=measure_id)
        if data.get("error"):
            self.client.send_long(room_id, self._error_text(data))
            return
        path = pdf_render.protocol_pdf(
            data, pdf_render.make_filename("protocol", data.get("msk") or "x"))
        nums = data.get("numbers") or []
        caption = (f"Протокол: МСК {data.get('msk') or '—'},"
                   f" спецификация {data.get('spc') or '—'},"
                   f" резонаторов {len(nums)}")
        self._send_file(room_id, path, message=caption)

    # замеров на один номер может быть несколько — выдаём последовательно,
    # без файла-PDF: спецификация с измерениями + графики ТЧХ и R картинками
    _TCHX_MAX_MEASURES = 10

    def _do_tchx(self, room_id: str, params: dict) -> None:
        measure_id = params.get("measure_id")
        numbers = params.get("numbers")
        if measure_id:
            measures = [{"measure_id": int(measure_id)}]
        elif numbers:
            measures = protocol_service.find_measures_by_numbers(numbers)
        else:
            self.client.send_message(
                room_id,
                "Укажите номер резонатора: `тчх <номер>` "
                "(например: `тчх JN4450`).")
            return
        if not measures:
            self.client.send_message(
                room_id,
                "Замеров с таким номером не найдено. "
                "Проверьте номер (например: `тчх JN4450`).")
            return
        note = ""
        if len(measures) > self._TCHX_MAX_MEASURES:
            note = (f"\n(показаны первые {self._TCHX_MAX_MEASURES} из "
                    f"{len(measures)} замеров)")
            measures = measures[:self._TCHX_MAX_MEASURES]
        if len(measures) > 1:
            self.client.send_message(
                room_id,
                f"Замеров с номером {', '.join(numbers[:3])}"
                + ("…" if len(numbers) > 3 else "")
                + f": {len(measures)} — выдаю последовательно.{note}")
        for mm in measures:
            self._tchx_send(room_id, mm["measure_id"], numbers)

    def _tchx_send(self, room_id: str, measure_id, numbers) -> None:
        data = graph_service.build_tchx(measure_id, numbers)
        if data.get("error"):
            self.client.send_long(room_id, self._error_text(data))
            return
        spec_text = self._tchx_spec_text(data.get("spc"), data.get("measured"))
        if spec_text:
            self.client.send_long(room_id, spec_text)
        self._send_chart(room_id, data, "ТЧХ")
        rdata = graph_service.build_r(measure_id, numbers)
        if rdata.get("error"):
            log.info("График R (замер %s): %s", measure_id, rdata.get("error"))
            self.client.send_message(
                room_id,
                f"График R: нет точек сопротивления для замера {measure_id}.")
            return
        self._send_chart(room_id, rdata, "R")

    def _send_chart(self, room_id: str, data: dict, label: str) -> None:
        try:
            png = pdf_render.tchx_chart_png(data)
        except Exception as e:                      # noqa: BLE001
            log.exception("Не удалось отрисовать график %s", label)
            self.client.send_message(
                room_id,
                f"[ERR] Не удалось отрисовать график {label}: {e}\n"
                "Установите matplotlib: pip install matplotlib")
            return
        self.client.upload_file(
            room_id, png, message=data.get("caption") or label)

    # ------------------------------------------- SQL-режим (Sql-web-client)
    def _consume_sql_confirm(self, room_id: str, pend: dict, low: str) -> bool:
        """Ответ на подтверждение операции SQL-режима («да» / «нет»)."""
        p = pend.get("params") or {}
        if low in ("да", "yes", "y", "ок", "ok", "подтверждаю", "1"):
            del self._pending[room_id]
            payload = p.get("payload") or {}
            log.info("Подтверждение: операция %s (комната %s)",
                     payload.get("kind"), room_id)
            try:
                if payload.get("kind") in ("cmd_save", "cmd_run",
                                            "cmd_delete"):
                    # сохранённые команды: доступ проверен при создании
                    # подтверждения (сессия не обязательна)
                    res = command_service.op_apply_confirm(
                        p.get("user_id"), payload)
                else:
                    res = sqlweb_service.op_apply_confirm(
                        p.get("user_id"), payload)
            except SqlWebError as e:
                res = {"ok": False, "msg": f"[ERR] {e}"}
            except Exception as e:                   # noqa: BLE001
                log.exception("Подтверждённая операция %s", payload.get("kind"))
                res = {"ok": False, "msg": f"[ERR] {type(e).__name__}: {e}"}
            self.client.send_long(room_id, res.get("msg") or "")
            self._last_engagement = {"intent": "sqlweb.confirm",
                                      "success": bool(res.get("ok"))}
            return True
        if low in ("нет", "no", "n", "не", "0"):
            del self._pending[room_id]
            self.client.send_message(room_id, "Отменено — ничего не изменено.")
            self._last_engagement = {"intent": "sqlweb.confirm",
                                      "success": True}
            return True
        # любой другой текст — не ответ: напоминаем, подтверждение ждёт
        self.client.send_message(
            room_id, "Ожидаю подтверждение: `да` — выполнить, "
            "`нет` / `отмена` — отменить.")
        self._last_engagement = {"intent": "sqlweb.confirm", "success": False}
        return True

    def _do_sqlweb(self, inc: Incoming, params: dict) -> None:
        """Режим SQL-сервера: команды с префиксом `sql …`.

        Доступ — только после `sql вход <логин> <пароль>` (роль
        «Администратор», см. sqlweb_service.op_login). Справка (`sql help`),
        вход, списки/выполнение сохранённых команд и вход для команд
        доступны без сессии; пароль нигде не логируется.
        """
        room_id = inc.room_id
        cmd = str((params or {}).get("cmd") or "help")
        # сессии ведём по пользователю; без user_id — по комнате (ЛС)
        user_id = inc.user_id or f"room:{room_id}"
        try:
            if cmd == "help":
                res = sqlweb_service.op_help(user_id)
            elif cmd == "login":
                res = sqlweb_service.op_login(
                    user_id, inc.username,
                    str(params.get("login") or ""),
                    str(params.get("password") or ""))
            elif cmd in ("cmd_list", "cmd_categories", "cmd_run",
                         "cmd_modify", "cmd_delete", "cmd_show"):
                # сохранённые команды: доступ проверяет command_service
                # (уровни SQL/Общая/Скрытая/Доступ), сессия не обязательна
                res = self._command_op(user_id, inc.username, cmd, params)
            elif cmd == "nl_cmd_create":
                # `sql ai команда …` — LLM пишет сценарий и сохраняет
                # команду после подтверждения (только SQL-режим)
                if sqlweb_service.session_info(user_id) is None:
                    self.client.send_message(
                        room_id,
                        "Режим SQL закрыт. Вход: `sql вход <логин> <пароль>` "
                        "(только роль «Администратор»). Справка: `sql help`.")
                    self._last_engagement = {
                        "intent": f"sqlweb.{cmd}", "success": False}
                    return
                res = sqlweb_service.op_ai_command_create(
                    user_id, params.get("num"),
                    str(params.get("name") or ""),
                    str(params.get("phrase") or ""),
                    category=str(params.get("category") or ""),
                    access_spec=str(params.get("access_spec") or ""))
            else:
                if sqlweb_service.session_info(user_id) is None:
                    self.client.send_message(
                        room_id,
                        "Режим SQL закрыт. Вход: `sql вход <логин> <пароль>` "
                        "(только роль «Администратор»). Справка: `sql help`.")
                    self._last_engagement = {
                        "intent": f"sqlweb.{cmd}", "success": False}
                    return
                res = self._sqlweb_dispatch(user_id, cmd, params)
        except SqlWebError as e:
            res = {"ok": False, "msg": f"[ERR] {e}"}
        except Exception as e:                       # noqa: BLE001
            log.exception("SQL-режим: ошибка команды %s", cmd)
            res = {"ok": False, "msg": f"[ERR] {type(e).__name__}: {e}"}

        self._send_op_result(room_id, user_id, res)

    def _send_op_result(self, room_id: str, user_id, res: dict) -> None:
        """Ответ операции SQL-режима/команд: подтверждение, файл или текст."""
        if res.get("confirm"):
            # опасная операция — ждём подтверждения («да» / «отмена»)
            self._pending[room_id] = {
                "kind": "sql_confirm",
                "options": [],
                "params": {"user_id": user_id, "payload": res["confirm"]},
            }
            self.client.send_long(
                room_id,
                str(res["confirm"].get("preview") or "")
                + "\n\nПодтвердите: `да` — выполнить, `отмена` — отменить.")
            return
        file_path = res.get("file")
        if file_path:
            self._send_file(room_id, file_path, message=res.get("msg") or "")
            try:
                os.remove(file_path)
            except OSError:
                pass
            return
        msg = res.get("msg") or ""
        if msg:
            self.client.send_long(room_id, msg)

    # ---------------------------------------- сохранённые команды бота
    def _do_user_command(self, inc: Incoming, intent: str, params: dict) -> None:
        """Сохранённые команды: выполнение, сохранение, списки, вход/выход.

        Грамматика — chat_parser.parse_user_commands; права и уровни
        доступа — command_service (см. докстринг модуля).
        """
        room_id = inc.room_id
        user_id = inc.user_id or f"room:{room_id}"
        try:
            res = self._command_op(user_id, inc.username, intent, params)
        except ConnectionError as e:
            res = {"ok": False, "msg": f"[ERR] {e}"}
        except Exception as e:                       # noqa: BLE001
            log.exception("Сохранённые команды: ошибка %s", intent)
            res = {"ok": False, "msg": f"[ERR] {type(e).__name__}: {e}"}
        self._send_op_result(room_id, user_id, res)

    @staticmethod
    def _command_op(user_id, rc_username: str, intent: str,
                    params: dict) -> dict:
        """Интент сохранённой команды -> операция command_service."""
        p = params or {}
        if intent == "cmd_run":
            if p.get("bad"):
                return {"ok": False, "msg":
                        "Неверный формат данных: каждое данное — в своих "
                        "угловых скобках, например `Команда <имя> <456> <FL>`."}
            name = str(p.get("name") or "").strip()
            if not name:
                return {"ok": False, "msg": "Укажите имя команды: "
                        "`Команда <имя> [<данные> …]`."}
            return command_service.op_run(user_id, rc_username, name,
                                           p.get("data") or [])
        if intent == "cmd_save":
            spec = str(p.get("access_spec") or "").strip()
            if spec:
                access, roles, err = command_service.parse_access_spec(spec)
                if err:
                    return {"ok": False, "msg": err}
            else:
                # доступ не указан — по умолчанию SQL (как в задании)
                access, roles = command_service.ACCESS_SQL, []
            return command_service.op_save_scenario(
                user_id, rc_username,
                body=str(p.get("body") or ""),
                name=str(p.get("name") or ""),
                category=str(p.get("category") or ""),
                access=access, roles=roles or None)
        if intent == "cmd_modify":
            name = str(p.get("name") or "").strip()
            if not name:
                return {"ok": False, "msg": "Укажите имя команды: "
                        "`Команда Изменить <имя> [категория <кат>] "
                        "[доступ <уровень>]`."}
            if str(p.get("access_spec") or "").strip():
                access, roles, err = command_service.parse_access_spec(
                    str(p.get("access_spec")))
                if err:
                    return {"ok": False, "msg": err}
            else:
                access, roles = None, None
            return command_service.op_modify(
                user_id, name,
                category=str(p.get("category") or "").strip() or None,
                access=access, roles=roles or None)
        if intent == "cmd_delete":
            name = str(p.get("name") or "").strip()
            if not name:
                return {"ok": False, "msg": "Укажите имя команды: "
                        "`Команда Удалить <имя>`."}
            return command_service.op_delete_ask(user_id, name)
        if intent == "cmd_show":
            name = str(p.get("name") or "").strip()
            if not name:
                return {"ok": False, "msg": "Укажите имя команды: "
                        "`Команда Показать <имя>`."}
            return command_service.op_show(user_id, name)
        if intent == "cmd_list":
            return command_service.op_list(
                user_id, str(p.get("category") or "").strip(),
                in_sql_mode=True)
        if intent == "cmd_categories":
            return command_service.op_categories()
        if intent == "user_login":
            return command_service.op_login(
                user_id, rc_username,
                str(p.get("login") or ""), str(p.get("password") or ""))
        return command_service.op_logout(user_id)

    @staticmethod
    def _sqlweb_dispatch(user_id, cmd: str, params: dict) -> dict:
        """Команда SQL-режима -> операция sqlweb_service."""
        S = sqlweb_service
        num = params.get("num")
        if cmd == "logout":
            return S.op_logout(user_id)
        if cmd == "who":
            return S.op_whoami(user_id)
        if cmd == "server":
            return S.op_server(user_id)
        if cmd == "connections":
            return S.op_connections(user_id)
        if cmd == "databases":
            return S.op_databases(user_id, num)
        if cmd == "tables":
            return S.op_tables(user_id, num,
                               database=str(params.get("database") or ""),
                               search=str(params.get("search") or ""))
        if cmd == "structure":
            return S.op_structure(user_id, num,
                                  table=str(params.get("table") or ""),
                                  database=str(params.get("database") or ""))
        if cmd == "rows":
            return S.op_rows(user_id, num,
                             table=str(params.get("table") or ""),
                             page=int(params.get("page") or 1),
                             search=str(params.get("search") or ""),
                             sort=params.get("sort"),
                             database=str(params.get("database") or ""),
                             page_size=params.get("page_size"))
        if cmd == "next":
            return S.op_rows_nav(user_id, +1)
        if cmd == "prev":
            return S.op_rows_nav(user_id, -1)
        if cmd == "search":
            return S.op_rows(user_id, num,
                             table=str(params.get("table") or ""),
                             page=1,
                             search=str(params.get("search") or ""))
        if cmd == "query":
            return S.op_query(user_id, num, str(params.get("sql") or ""))
        if cmd == "script":
            return S.op_script(user_id, num, str(params.get("sql") or ""))
        if cmd == "nl_sql":
            return S.op_ai_sql(user_id, num, str(params.get("phrase") or ""))
        if cmd == "nl_sql_show":
            return S.op_ai_sql_show(user_id, num,
                                   str(params.get("phrase") or ""))
        if cmd == "insert":
            return S.op_insert(user_id, num,
                               table=str(params.get("table") or ""),
                               pairs_body=str(params.get("pairs") or ""))
        if cmd == "update":
            return S.op_update(user_id, num,
                               table=str(params.get("table") or ""),
                               key=str(params.get("key") or ""),
                               pairs_body=str(params.get("pairs") or ""))
        if cmd == "delete":
            return S.op_delete(user_id, num,
                               table=str(params.get("table") or ""),
                               key=str(params.get("key") or ""))
        if cmd == "truncate":
            return S.op_truncate(user_id, num,
                                 table=str(params.get("table") or ""))
        if cmd == "drop":
            return S.op_drop_table(user_id, num,
                                   table=str(params.get("table") or ""))
        if cmd == "export":
            return S.op_export(user_id, num,
                               table=str(params.get("table") or ""),
                               fmt=str(params.get("fmt") or "xlsx"),
                               search=str(params.get("search") or ""))
        return S.op_help(user_id)

    @staticmethod
    def _tchx_spec_text(spc, measured=None) -> Optional[str]:
        if not spc:
            return None
        spec = spec_service.get_spec(str(spc))
        if spec.get("error"):
            return None
        return spec_service.format_spec_message(spec, measured=measured)

    # ---------------------------------------------------------------- misc
    def _send_file(self, room_id: str, path: str, message: str = "") -> None:
        """Загрузка файла; если не проходит — страницами-картинками."""
        upload_err = ""
        try:
            self.client.upload_file(room_id, path, message=message)
            return
        except RocketChatError as e:
            upload_err = str(e)
            log.warning("Загрузка %s не удалась: %s — пробую страницами",
                        os.path.basename(path), e)
        pages = pdf_render.pdf_pages_png(path)
        if not pages:
            self.client.send_message(
                room_id,
                f"[ERR] Файл отправить не удалось: {upload_err}\n"
                "Для запасной отправки страницами-картинками установите "
                "PyMuPDF: pip install pymupdf")
            return
        self.client.send_message(
            room_id, f"Файл не прошёл, отправляю страницами ({len(pages)} шт).")
        for i, png in enumerate(pages, 1):
            self.client.upload_file(room_id, png, message=f"{message} — стр. {i}")

    @staticmethod
    def _error_text(res: dict) -> str:
        msg = f"[ERR] {res.get('error')}"
        if res.get("hint"):
            msg += f"\n  → {res['hint']}"
        candidates = res.get("candidates") or []
        if candidates:
            shown = ", ".join(str(c) for c in candidates[:10])
            msg += f"\n  Варианты: {shown}"
        variants = res.get("msk_variants") or []
        if variants:
            shown = ", ".join(str(v) for v in variants[:10])
            msg += f"\n  Варианты МСК: {shown}"
        return msg
