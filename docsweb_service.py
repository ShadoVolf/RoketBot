"""Сервис режима документации в чате: права, сессии, форматирование.

Образец — sqlweb_service.py (режим SQL-сервера), адаптирован под REST API
сервера Documentation_Editor (https://github.com/ShadoVolf/Documentation_Editor).

Обязанности:
  * вход в режим по паролю — ТОЛЬКО роль «Администратор»
    (auth_service.authenticate_admin; без БД — DOCSWEB_ADMIN_PASSWORD
    из .env), ограничение неудачных попыток входа (не более 5 в минуту
    на логин);
  * сессии чата: user_id -> {username, role, expires} с TTL
    DOCSWEB_SESSION_HOURS;
  * один общий клиент Documentation_Editor (docsweb_client.get_client,
    ленивый);
  * форматирование ответов для чата (моноширинные таблицы, обрезка ячеек);
  * маскирование пароля в командах «док вход …» — для логов и телеметрии.

Сервер документации запрашивается сервисной учёткой бота
(DOCSWEB_LOGIN/DOCSWEB_PASSWORD); вход оператора в режим через
`док вход` лишь открывает доступ к командам бота от имени этой учётки.

Опасные операции (изменение/удаление статей, восстановление ревизии,
добавление записи истории) возвращают {'ok': False, 'confirm': {...}} —
handlers показывает диалог «да»/«отмена» (как в SQL-режиме). Операции
возвращают {'ok': bool, 'msg': str} и при необходимости ключи 'confirm'
и 'file' (путь файла для отправки в чат).
"""
from __future__ import annotations

import logging
import re
import tempfile
import time
from typing import Any, Optional

import docsweb_client
from docsweb_client import DocsWebClient, DocsWebError
import pdf_render
import docsweb_commands
from config import SETTINGS

log = logging.getLogger(__name__)

# не более стольких неудачных входов в минуту на один логин
_LOGIN_MAX_PER_MINUTE = 5
# максимум строк в моноширинных списках чата
_LIST_LIMIT_DEFAULT = 30
_KINDS = {"user": "пользовательская", "tech": "техническая"}
_KIND_WORDS = {
    "user": ("пользовательск", "user"),
    "tech": ("техническ", "tech"),
}


class NotAuthorized(Exception):
    """Пользователь не вошёл в режим документации (просто проверка)."""


# ============================================================== сессии
_sessions: dict[int, dict] = {}
_failed_logins: dict[str, list[float]] = {}


def _session_ttl() -> float:
    try:
        hours = float(SETTINGS.docsweb_session_hours or 4)
    except ValueError:
        hours = 4.0
    return max(0.5, hours) * 3600.0


def _prune_sessions() -> None:
    now = time.time()
    for uid, sess in list(_sessions.items()):
        if sess["expires"] < now:
            _sessions.pop(uid, None)


def session_info(user_id: Optional[int]) -> Optional[dict]:
    """Живая сессия режима документации или None (сессия истекла)."""
    if not user_id:
        return None
    _prune_sessions()
    sess = _sessions.get(user_id)
    if sess is None:
        return None
    if sess["expires"] < time.time():
        _sessions.pop(user_id, None)
        return None
    return sess


def _login_throttled(login: str) -> bool:
    """Не более _LOGIN_MAX_PER_MINUTE неудачных входов в минуту на логин."""
    now = time.time()
    recent = [t for t in _failed_logins.get(login, []) if now - t < 60.0]
    _failed_logins[login] = recent
    return len(recent) >= _LOGIN_MAX_PER_MINUTE


def _register_failed_login(login: str) -> None:
    _failed_logins.setdefault(login, []).append(time.time())


def mode_enabled() -> bool:
    """Режим сконфигурирован (DOCSWEB_ENABLED и DOCSWEB_BASE_URL заданы)."""
    return bool(SETTINGS.docsweb_enabled and SETTINGS.docsweb_base_url)


# ================================================================ клиент
_client: Optional[DocsWebClient] = None


def client() -> DocsWebClient:
    """Общий клиент Documentation_Editor (ленивый, cookie-сеанс)."""
    global _client
    if _client is None:
        _client = docsweb_client.get_client()
    return _client


def drop_client() -> None:
    """Сбросить клиент (после изменения настроек .env в веб-консоли)."""
    global _client
    _client = None


# ========================================================= вход/выход режима
def op_login(user_id: int, rc_username: str, login: str, password: str) -> dict:
    """Вход в режим: пароль и роль «Администратор» (как в SQL-режиме)."""
    if not mode_enabled():
        return {"ok": False, "msg": _config_hint()}
    login = (login or "").strip()
    if not login or not password:
        return {"ok": False, "msg": "Укажите логин и пароль: "
                "`док вход <логин> <пароль>`. Логин с пробелами — "
                "в кавычках: `док вход \"Ghjrjamtd Д.В.\" <пароль>`"}
    if _login_throttled(login):
        log.warning("Режим документации: слишком много попыток входа (%s)",
                    login)
        return {"ok": False, "msg": "Слишком много неудачных попыток входа — "
                "подождите минуту."}
    import auth_service
    res = auth_service.authenticate_admin(login, password,
                                          env_key="DOCSWEB_ADMIN_PASSWORD")
    if not res.get("ok"):
        _register_failed_login(login)
        log.info("Режим документации: отказ входа для %s (запрос от @%s)",
                 login, rc_username)
        msg = res.get("error") or "Вход не прошёл"
        if " " in password:
            # вероятный ввод логина с пробелами без кавычек: первый токен
            # ушёл в логин, остальное — в пароль
            msg += ("\nПодсказка: если логин содержит пробелы, возьмите его "
                    "в кавычки: `док вход \"Ghjrjamtd Д.В.\" <пароль>`.")
        return {"ok": False, "msg": msg}
    _sessions[user_id] = {
        "username": res["username"],
        "role": res.get("role") or "Администратор",
        "mode": res.get("mode") or "db",
        "expires": time.time() + _session_ttl(),
    }
    log.info("Режим документации: вход %s (роль %s, режим %s) — "
             "пользователь @%s", res["username"], res.get("role"),
             res.get("mode"), rc_username)
    ttl_h = SETTINGS.docsweb_session_hours
    return {"ok": True, "msg": f"Режим документации открыт ({res.get('role')})."
            f" Сессия: {ttl_h:g} ч. Сервер: `док сервер`, программы: "
            "`док программы`, справка: `док help`."}


def op_logout(user_id: int) -> dict:
    """Выход из режима (сессия забывается)."""
    if session_info(user_id) is None:
        return {"ok": True, "msg": "Сессия документации не была открыта."}
    _sessions.pop(user_id, None)
    return {"ok": True, "msg": "Режим документации закрыт."}


def op_whoami(user_id: int) -> dict:
    sess = session_info(user_id)
    if sess is None:
        return {"ok": True, "msg": "Режим документации закрыт. Вход: "
                "`док вход <логин> <пароль>` (только роль «Администратор»)."}
    left_h = max(0.0, (sess["expires"] - time.time()) / 3600.0)
    return {"ok": True, "msg": f"Режим документации: {sess['username']} "
            f"(роль: {sess['role']}, сессия ещё {left_h:.1f} ч)."}


def require_session(user_id: Optional[int]) -> dict:
    """Сессия или NotAuthorized (обработчик отвечает подсказкой о входе)."""
    sess = session_info(user_id)
    if sess is None:
        raise NotAuthorized()
    return sess


def _config_hint() -> str:
    return ("Режим документации не настроен. Задайте в .env:\n"
            "`DOCSWEB_ENABLED=true`,\n"
            "`DOCSWEB_BASE_URL` — адрес сервера Documentation_Editor"
            " (например http://127.0.0.1:8097),\n"
            "`DOCSWEB_LOGIN` / `DOCSWEB_PASSWORD` — сервисная учётка,\n"
            "и перезапустите бота.")


# ============================================================ форматирование
def _cell(value: Any, width: int) -> str:
    """Значение ячейки для таблицы чата: строка заданной ширины."""
    if value is None:
        s = "—"
    elif isinstance(value, bool):
        s = "да" if value else "нет"
    else:
        s = str(value)
    s = s.replace("`", "'").replace("\r", " ").replace("\n", " ")
    if len(s) > width:
        s = s[: max(1, width - 1)] + "…"
    return s


def _kind_label(kind: str) -> str:
    return _KINDS.get(str(kind or ""), str(kind or "?"))


def _norm_kind(kind: str) -> Optional[str]:
    """«техническая»/«пользовательская»/tech/user -> 'tech'/'user'/None."""
    k = (kind or "").strip().lower()
    if not k:
        return None
    if any(w in k for w in _KIND_WORDS["tech"]):
        return "tech"
    if any(w in k for w in _KIND_WORDS["user"]):
        return "user"
    if k in ("both", "все", "всё", "оба"):
        return None
    return None


def _program_label(p: dict) -> str:
    return str(p.get("Name") or f"Программа №{p.get('ID')}")


def format_programs(programs: list[dict], search: str = "") -> str:
    """Компактный список программ (ID, имя, статьи, история)."""
    total = len(programs)
    limit = max(1, SETTINGS.docsweb_list_limit or _LIST_LIMIT_DEFAULT)
    shown = programs[:limit]
    rows = [[str(p.get("ID")), _program_label(p)[:44],
             str(int(p.get("DocCount") or 0)),
             str(int(p.get("ChangeCount") or 0))]
            for p in shown]
    lines = [" | ".join(r) for r in rows]
    head = f"Программы{f' по «{search}»' if search else ''}: {total}"
    out = (head + "\n```\nID | программа | статьи | история\n"
           + "-" * 60 + "\n" + "\n".join(lines) + "\n```")
    if total > limit:
        out += (f"\n(показаны первые {limit} из {total} — уточните: "
                "`док программы <часть имени>`)")
    return out


def format_program_card(p: dict) -> str:
    lines = [f"Программа *{_program_label(p)}* (ID {p.get('ID')})"]
    if p.get("File"):
        lines.append(f"  файл: `{p['File']}`")
    if p.get("Note"):
        lines.append(f"  примечание: {str(p['Note'])[:200]}")
    lines.append(f"  статей: {int(p.get('DocCount') or 0)}"
                 f" (пользовательских и технических),"
                 f" записей истории: {int(p.get('ChangeCount') or 0)}")
    if p.get("History"):
        hist = " ".join(str(p["History"]).split())[:300]
        lines.append(f"  история (только чтение): {hist}")
    lines.append("Статьи: `док статьи [ID]`, поиск: `док поиск <текст>`, "
                 "история: `док история [ID]`.")
    return "\n".join(lines)


def format_docs(docs: list[dict], program: Optional[dict] = None,
                kind: Optional[str] = None) -> str:
    """Список статей программы (ID, вид, раздел, заголовок)."""
    limit = max(1, SETTINGS.docsweb_list_limit or _LIST_LIMIT_DEFAULT)
    total = len(docs)
    shown = docs[:limit]
    rows = [[str(d.get("ID")), _kind_label(str(d.get("Kind"))),
             _cell(d.get("Section"), 24), _cell(d.get("Title"), 44)]
            for d in shown]
    widths = [3, 16, 24, 44]
    lines = [" | ".join(_cell(c, widths[i]).ljust(widths[i])
                       for i, c in enumerate(r)) for r in rows]
    head = "Статьи"
    if program:
        head += f" программы *{_program_label(program)}*"
    if kind:
        head += f" ({_kind_label(kind)})"
    out = (f"{head}: {total}\n```\nID  | вид                | раздел"
           "                     | заголовок\n"
           + "-" * 78 + "\n" + "\n".join(lines) + "\n```")
    if total > limit:
        out += (f"\n(показаны первые {limit} из {total} — уточните: "
                "`док статьи <ID> [раздел/поиск]`)")
    out += "\nЧитать: `док статья <ID>`, ревизии: `док ревизии <ID>`."
    return out


def _md_to_plain(content: str, limit: int = 0) -> str:
    """Markdown статьи -> читаемый текст для чата (без разметки).

    Простая замена: заголовки/списки/таблицы оставляем как есть, убираем
    лишь разметку выделения. Полностью текст не рендерим — чат Rocket.Chat
    сам показывает Markdown.
    """
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", content or "")
    text = re.sub(r"\*(.+?)\*", r"\1", text)
    text = re.sub(r"__ ", "", text)
    if limit and len(text) > limit:
        text = text[:limit] + "\n…"
    return text


def format_doc_card(doc: dict, content_chars: int = 0) -> str:
    """Карточка статьи: метаданные + превью текста (PDF — если велик)."""
    rev = doc.get("Revision") or {}
    lines = [f"*{doc.get('Title')}* (ID {doc.get('ID')})"]
    pid = doc.get("ProgramID")
    pid_txt = (f"ID {pid}" if pid else "общая (0)")
    lines.append(f"  вид: {_kind_label(str(doc.get('Kind')))}"
                 f" | раздел: {doc.get('Section') or '—'}"
                 f" | программа: {pid_txt}")
    if doc.get("Slug"):
        lines.append(f"  slug: `{doc['Slug']}`")
    if rev:
        lines.append(f"  ревизия: №{rev.get('RevNo')} (ID {rev.get('ID')}, "
                     f"{rev.get('SavedAt')})")
    images = doc.get("Images") or []
    if images:
        lines.append(f"  изображений: {len(images)}")
    src = doc.get("Source") or None
    if src:
        lines.append(f"  источник GitHub: {src.get('Repo')}"
                     f" ({src.get('Path')})")
    content = str(doc.get("Content") or "")
    preview = _md_to_plain(content, content_chars or 900)
    lines.append("")
    lines.append(preview if preview.strip() else "(текст пуст)")
    return "\n".join(lines)


def format_search(results: list[dict], q: str) -> str:
    if not results:
        return f"По «{q}» статей не найдено."
    out = [f"Поиск «{q}»: найдено {len(results)}"]
    for r in results:
        out.append(f"  • [{_kind_label(str(r.get('Kind')))}] "
                   f"{r.get('Title')} — {r.get('Section') or '—'} "
                   f"(ID {r.get('ID')})")
        snippet = " ".join(str(r.get("Snippet") or "").split())[:140]
        if snippet:
            out.append(f"      {snippet}")
    out.append("Читать: `док статья <ID>`.")
    return "\n".join(out)


def format_revisions(revisions: list[dict], doc: dict) -> str:
    limit = max(1, SETTINGS.docsweb_rev_limit or 20)
    total = len(revisions)
    rows = []
    for r in revisions[:limit]:
        saved = str(r.get("SavedAt") or "")
        rows.append(f"  №{r.get('RevNo')} (ID {r.get('ID')}) — "
                    f"{r.get('SavedBy') or '—'} {saved[:16]}"
                    + (f" [{r.get('Origin')}]" if r.get("Origin")
                       and r["Origin"] != "edit" else ""))
    out = [f"Ревизии статьи *{doc.get('Title')}* (ID {doc.get('ID')}): "
           f"{total}"]
    out.extend(rows)
    if total > limit:
        out.append(f"  … ещё {total - limit}")
    out.append("Текст: `док ревизия <ID>`, вернуть старую: "
               "`док вернуть <ID>`.")
    return "\n".join(out)


def format_history(changes: list[dict], program: dict) -> str:
    limit = max(1, SETTINGS.docsweb_list_limit or _LIST_LIMIT_DEFAULT)
    total = len(changes)
    out = [f"История программы *{_program_label(program)}*: {total}"]
    for c in changes[:limit]:
        date = str(c.get("Date") or "")
        out.append(f"  • {date[:10]} {_cell(c.get('Text'), 120)}")
    if total > limit:
        out.append(f"  … ещё {total - limit}")
    if not changes:
        out.append("  (записей нет)")
    out.append("Добавить: `док история добавить <ID> <текст>`.")
    return "\n".join(out)


def format_server_status(health: dict, me: Optional[dict]) -> str:
    lines = ["Сервер документации (Documentation_Editor): доступен",
             f"  версия: {health.get('version') or '?'}",
             f"  база данных: {health.get('database') or '?'}"]
    if health.get("server_version"):
        lines.append(f"  сервер БД: {health['server_version']}")
    if me is not None:
        user = me.get("user") or {}
        if user:
            lines.append(f"  бот как пользователь: {user.get('Login')} "
                         f"(роль {user.get('Role')})")
        lines.append(f"  вход по паролю: "
                     + ("включён" if me.get("required") else "выключен"))
    return "\n".join(lines)


# =============================================================== операции
def op_server(user_id: int) -> dict:
    require_session(user_id)
    try:
        health = client().health()
        me = {}
        try:
            me = client().me()
        except DocsWebError:
            pass
        return {"ok": True, "msg": format_server_status(health, me)}
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}


def _find_program(search: str) -> tuple[Optional[dict], str]:
    """Программа по ID или имени/части имени: (program, '') или (None, текст)."""
    search = (search or "").strip()
    if not search:
        programs = client().programs()
        return None, format_programs(programs)
    if search.isdigit():
        try:
            return client().program(int(search)), ""
        except DocsWebError as e:
            return None, f"[ERR] {e}"
    programs = client().programs()
    low = search.lower()
    matches = [p for p in programs
               if low in str(p.get("Name") or "").lower()
               or low in str(p.get("File") or "").lower()]
    if not matches:
        return None, f"Программ с «{search}» не найдено. Список: `док программы`."
    if len(matches) > 1:
        return None, format_programs(matches, search)
    return matches[0], ""


def op_programs(user_id: int, search: str) -> dict:
    """`док программы [поиск]` — список программ / карточка по ID."""
    require_session(user_id)
    try:
        program, err = _find_program(search)
        if program is None and err.startswith("[ERR]"):
            return {"ok": False, "msg": err}
        if program is None:
            return {"ok": True, "msg": err}
        return {"ok": True, "msg": format_program_card(program)}
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}


def op_docs(user_id: int, program_ref: str, kind: Optional[str]) -> dict:
    """`док статьи [программа|ID] [вид]` — список статей."""
    require_session(user_id)
    try:
        programs = client().programs()
        pid: Optional[int] = None
        program: Optional[dict] = None
        ref = (program_ref or "").strip()
        if ref:
            if ref.isdigit():
                pid = int(ref)
                program = next((p for p in programs
                                if int(p.get("ID") or 0) == pid), None)
                if program is None:
                    return {"ok": False, "msg": f"Программа с ID {ref} "
                            "не найдена. Список: `док программы`."}
            else:
                low = ref.lower()
                matches = [p for p in programs
                           if low in str(p.get("Name") or "").lower()]
                if not matches:
                    return {"ok": False, "msg": f"Программ с «{ref}» "
                            "не найдено. Список: `док программы`."}
                if len(matches) > 1:
                    return {"ok": True,
                            "msg": format_programs(matches, ref)}
                pid = int(matches[0].get("ID") or 0)
                program = matches[0]
        docs = client().docs(program_id=pid, kind=kind)
        if not docs:
            where = ("общие" if pid is None
                     else f"программы *{_program_label(program or {})}*")
            return {"ok": True, "msg": f"Статей для {where} не найдено."
                    + (f" Поиск: `док поиск <текст>`." if not pid else "")}
        return {"ok": True, "msg": format_docs(docs, program, kind)}
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}


def op_doc_show(user_id: int, doc_id: int) -> dict:
    """`док статья <ID>` — карточка статьи + превью текста (PDF, если велик)."""
    require_session(user_id)
    try:
        doc = client().doc(doc_id)
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    content = str(doc.get("Content") or "")
    out = {"ok": True}
    if len(content) >= max(1, SETTINGS.docsweb_pdf_chars_min or 1200):
        # большой текст — целиком PDF-файлом, в чате превью
        try:
            path = _save_export(client().export_doc(doc_id, "pdf"), "pdf",
                                "doc", str(doc.get("Title") or f"doc-{doc_id}"))
            out["file"] = path
            out["msg"] = (format_doc_card(doc, content_chars=600)
                          + f"\n\nПолный текст ({len(content)} симв.) — "
                          "PDF-файлом; в чате — превью.")
        except DocsWebError as e:
            log.warning("PDF статьи %s не получен: %s", doc_id, e)
            out["msg"] = format_doc_card(doc)
    else:
        out["msg"] = format_doc_card(doc)
    return out


def op_search(user_id: int, q: str, program_ref: str = "",
              kind: Optional[str] = None) -> dict:
    """`док поиск <текст> [программа] [вид]` — полнотекстовый поиск."""
    require_session(user_id)
    if not (q or "").strip():
        return {"ok": False, "msg": "Укажите текст: `док поиск <текст>` "
                "(например `док поиск температурная компенсация`)."}
    pid: Optional[int] = None
    ref = (program_ref or "").strip()
    try:
        if ref:
            if not ref.isdigit():
                program, err = _find_program(ref)
                if program is None:
                    return {"ok": False, "msg": err}
                pid = int(program.get("ID") or 0)
            else:
                pid = int(ref)
        results = client().search(q, program_id=pid, kind=kind,
                                  limit=max(1, SETTINGS.docsweb_list_limit
                                           or _LIST_LIMIT_DEFAULT))
        return {"ok": True, "msg": format_search(results, q)}
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}


def op_revisions(user_id: int, doc_id: int) -> dict:
    """`док ревизии <ID>` — список ревизий статьи."""
    require_session(user_id)
    try:
        doc = client().doc(doc_id)
        revs = client().revisions(doc_id)
        return {"ok": True, "msg": format_revisions(revs, doc)}
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}


def op_revision_show(user_id: int, rev_id: int) -> dict:
    """`док ревизия <ID>` — текст ревизии."""
    require_session(user_id)
    try:
        rev = client().revision(rev_id)
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    title = str(rev.get("Title") or "?")
    head = (f"Ревизия №{rev.get('RevNo')} (ID {rev.get('ID')}) "
            f"статьи «{title}» — {rev.get('SavedBy') or '—'} "
            f"{str(rev.get('SavedAt') or '')[:16]}")
    content = str(rev.get("Content") or "")
    out = {"ok": True}
    if len(content) >= max(1, SETTINGS.docsweb_pdf_chars_min or 1200):
        try:
            text = _md_to_plain(content)
            path = _pdf_from_text(f"Ревизия №{rev.get('RevNo')} — {title}",
                                  text)
            out["file"] = path
            out["msg"] = head + (f"\nТекст ({len(content)} симв.) — "
                                 "PDF-файлом.")
        except Exception as e:                     # noqa: BLE001
            log.warning("PDF ревизии %s не собран: %s", rev_id, e)
            out["msg"] = head + "\n```md\n" + content[:900] + "\n```…"
    else:
        out["msg"] = head + "\n" + _md_to_plain(content)
    return out


def op_export_doc(user_id: int, doc_id: int, fmt: str) -> dict:
    """`док экспорт статья <ID> <docx|pdf|html>` — файл в чат."""
    require_session(user_id)
    return _export_and_reply(
        f"статьи", fmt,
        lambda f: client().export_doc(doc_id, f),
        f"doc-{doc_id}")


def op_export_program(user_id: int, program_ref: str, fmt: str,
                      kind: Optional[str] = None) -> dict:
    """`док экспорт программа <ID|имя> <docx|pdf|html> [вид]` — файл в чат."""
    require_session(user_id)
    try:
        program, err = _find_program(program_ref)
        if program is None:
            return {"ok": False, "msg": err if not err.startswith("[ERR]")
                    else err}
        pid = int(program.get("ID") or 0)
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    label = _program_label(program)
    return _export_and_reply(
        f"программы «{label}»", fmt,
        lambda f: client().export_program(pid, f, kind=kind),
        f"program-{pid}")


def op_history(user_id: int, program_ref: str) -> dict:
    """`док история <ID|имя>` — записи истории программы."""
    require_session(user_id)
    try:
        program, err = _find_program(program_ref)
        if program is None:
            return {"ok": False, "msg": err}
        changes = client().history(int(program.get("ID") or 0))
        return {"ok": True, "msg": format_history(changes, program)}
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}


def op_history_add(user_id: int, program_ref: str, text: str) -> dict:
    """`док история добавить <ID|имя> <текст>` — с подтверждением."""
    require_session(user_id)
    if not text.strip():
        return {"ok": False, "msg": "Укажите текст записи: "
                "`док история добавить <ID> <текст>`."}
    try:
        program, err = _find_program(program_ref)
        if program is None:
            return {"ok": False, "msg": err}
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    pid = int(program.get("ID") or 0)
    return {"ok": False, "confirm": {
        "kind": "history_add",
        "program_id": pid,
        "text": text,
        "preview": (f"Добавить запись в историю программы "
                     f"*{_program_label(program)}* (ID {pid}):\n"
                     f"«{_cell(text, 400)}»")}}


# ----------------------------------------------------------- изменения статей
# русские ключи пар -> канонические (латиница): text/текст -> content,
# программ/программа -> program, заголовок -> title, раздел -> section,
# порядок -> sort_order, вид -> kind
_ARG_ALIASES = {
    "текст": "content", "text": "content", "содержимое": "content",
    "программ": "program", "программа": "program", "program": "program",
    "заголовок": "title", "title": "title",
    "раздел": "section", "section": "section",
    "порядок": "sort_order", "sort_order": "sort_order",
    "вид": "kind", "kind": "kind",
    "slug": "slug", "слаг": "slug",
}


def _norm_args(args: dict) -> dict:
    """Ключи пар команды (рус/англ) -> канонические."""
    out: dict = {}
    for k, v in (args or {}).items():
        out[_ARG_ALIASES.get(str(k).lower(), str(k).lower())] = v
    return out


def op_doc_create(user_id: int, args: dict) -> dict:
    """`док создать <заголовок> slug=<...> вид=... раздел=... текст=...` —
    с подтверждением."""
    require_session(user_id)
    args = _norm_args(args)
    title = str(args.get("title") or "").strip()
    if not title:
        return {"ok": False, "msg": "Укажите заголовок: "
                "`док создать <заголовок> [slug=<имя>] [программа=<ID>] "
                "[вид=техническая|пользовательская] [раздел=<имя>] "
                "[порядок=<n>] [текст=<содержимое>]`."}
    slug = str(args.get("slug") or "").strip() or _slugify(title)
    kind_raw = str(args.get("kind") or "user")
    kind = _norm_kind(kind_raw) or "user"
    pid = int(args.get("program") or 0)
    section = str(args.get("section") or "Общее")
    preview = (f"Создать статью «{title}» (slug `{slug}`, "
               f"{_kind_label(kind)}, раздел «{section}», "
               f"программа ID {pid or 'общая'})")
    content = str(args.get("content") or "")
    if content:
        preview += f" с текстом ({len(content)} симв.)"
    return {"ok": False, "confirm": {
        "kind": "doc_create",
        "program_id": pid, "doc_kind": kind, "section": section,
        "title": title, "slug": slug,
        "sort_order": int(args.get("sort_order") or 0),
        "content": content,
        "preview": preview}}


def op_doc_update(user_id: int, doc_id: int, args: dict) -> dict:
    """`док изменить <ID> [текст=...] [заголовок=...] [раздел=...]` —
    с подтверждением (конфликт ревизии не возникает: BaseRevID текущая)."""
    require_session(user_id)
    args = _norm_args(args)
    try:
        doc = client().doc(doc_id)
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    rev = doc.get("Revision") or {}
    base_rev = rev.get("ID")
    diff = []
    new_title = args.get("title")
    if new_title is not None:
        diff.append(f"  заголовок: {doc.get('Title')} -> {new_title}")
    new_section = args.get("section")
    if new_section is not None:
        diff.append(f"  раздел: {doc.get('Section')} -> {new_section}")
    new_content = args.get("content")
    if new_content is not None:
        old = str(doc.get("Content") or "")
        diff.append(f"  текст: {len(old)} -> {len(str(new_content))} симв.")
    new_pid = args.get("program")
    if new_pid is not None:
        diff.append(f"  программа: {doc.get('ProgramID')} -> {new_pid}")
    if not diff:
        return {"ok": False, "msg": "Нечего менять: укажите "
                "`текст=...`, `заголовок=...`, `раздел=...` или "
                "`программа=<ID>` (например `док изменить 42 текст=Новый "
                "текст`)."}
    return {"ok": False, "confirm": {
        "kind": "doc_update",
        "doc_id": doc_id,
        "program_id": int(new_pid) if new_pid is not None
                      else int(doc.get("ProgramID") or 0),
        "base_rev_id": base_rev,
        "doc_kind": str(doc.get("Kind") or "user"),
        "section": str(new_section if new_section is not None
                       else doc.get("Section") or "Общее"),
        "title": str(new_title if new_title is not None
                     else doc.get("Title") or ""),
        "content": str(new_content if new_content is not None
                       else doc.get("Content") or ""),
        "sort_order": int(doc.get("SortOrder") or 0),
        "preview": (f"Изменить статью «{doc.get('Title')}» (ID {doc_id})"
                    + (f", ревизия №{rev.get('RevNo')}" if rev else "")
                    + ":\n" + "\n".join(diff))}}


def op_doc_delete(user_id: int, doc_id: int) -> dict:
    """`док удалить <ID>` — удалить статью (с подтверждением)."""
    require_session(user_id)
    try:
        doc = client().doc(doc_id)
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    revs = []
    try:
        revs = client().revisions(doc_id)
    except DocsWebError:
        pass
    images = doc.get("Images") or []
    preview = (f"УДАЛИТЬ статью «{doc.get('Title')}» (ID {doc_id}) "
               f"ЦЕЛИКОМ: текст, ревизии ({len(revs)}) и изображения "
               f"({len(images)}) будут потеряны безвозвратно.")
    return {"ok": False, "confirm": {
        "kind": "doc_delete", "doc_id": doc_id, "preview": preview}}


def op_revision_restore(user_id: int, rev_id: int) -> dict:
    """`док вернуть <ID ревизии>` — восстановить старую версию (подтверждение)."""
    require_session(user_id)
    try:
        rev = client().revision(rev_id)
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    doc = None
    try:
        doc = client().doc(int(rev.get("DocID") or 0))
    except DocsWebError:
        pass
    title = str(rev.get("Title") or "?")
    preview = (f"Вернуть статью «{title}» к ревизии №{rev.get('RevNo')} "
               f"(ID {rev_id}, {str(rev.get('SavedAt') or '')[:16]})"
               + (f" статьи ID {rev.get('DocID')}" if doc is None else "")
               + ". Текущий текст станет новой ревизией; старые не "
               "удаляются.")
    return {"ok": False, "confirm": {
        "kind": "rev_restore", "rev_id": rev_id, "preview": preview}}


def op_apply_confirm(user_id: int, payload: dict) -> dict:
    """Выполнить подтверждённое действие (kind из op_* с confirm)."""
    require_session(user_id)
    kind = payload.get("kind")
    try:
        if kind == "history_add":
            res = client().add_history(int(payload.get("program_id") or 0),
                                       str(payload.get("text") or ""))
            return {"ok": True, "msg": f"Запись добавлена в историю "
                    f"(ID {res.get('ChangeID')})."}
        if kind == "doc_create":
            res = client().create_doc(
                program_id=int(payload.get("program_id") or 0),
                kind=str(payload.get("doc_kind") or "user"),
                section=str(payload.get("section") or "Общее"),
                title=str(payload.get("title") or ""),
                slug=str(payload.get("slug") or ""),
                content=str(payload.get("content") or ""),
                sort_order=int(payload.get("sort_order") or 0))
            return {"ok": True, "msg": f"Статья создана: «{res.get('Title')}»"
                    f" (ID {res.get('ID')})."}
        if kind == "doc_update":
            res = client().update_doc(
                int(payload.get("doc_id") or 0),
                kind=str(payload.get("doc_kind") or "user"),
                section=str(payload.get("section") or "Общее"),
                title=str(payload.get("title") or ""),
                content=str(payload.get("content") or ""),
                sort_order=int(payload.get("sort_order") or 0),
                program_id=(int(payload["program_id"])
                            if payload.get("program_id") is not None
                            else None),
                base_rev_id=payload.get("base_rev_id"))
            return {"ok": True, "msg": f"Статья сохранена: «{res.get('Title')}»"
                    f" (ID {res.get('ID')}, ревизия "
                    f"№{(res.get('Revision') or {}).get('RevNo')})."}
        if kind == "doc_delete":
            client().delete_doc(int(payload.get("doc_id") or 0))
            return {"ok": True, "msg": "Статья удалена."}
        if kind == "rev_restore":
            client().restore_revision(int(payload.get("rev_id") or 0))
            return {"ok": True, "msg": "Старая версия восстановлена "
                    "(создана новая ревизия)."}
        return {"ok": False, "msg": "Неизвестная операция подтверждения."}
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}


# ---------------------------------------------------------------- экспорт
def _export_and_reply(what: str, fmt: str, fetch, stem: str) -> dict:
    """Выгрузка: файл сохраняется в reports/ и уходит в чат."""
    import os
    norm = docsweb_client.DocsWebClient._norm_fmt(fmt)
    if norm not in ("docx", "pdf", "html"):
        return {"ok": False, "msg": "Формат экспорта — docx, pdf или html "
                f"(задан «{fmt}»)."}
    try:
        data = fetch(norm)
    except DocsWebError as e:
        return {"ok": False, "msg": f"[ERR] {e}"}
    ext = {"docx": ".docx", "pdf": ".pdf", "html": ".zip"}[norm]
    path = _save_export(data, norm, stem, stem)
    return {"ok": True, "file": path,
            "msg": f"Экспорт {what} ({norm}, {len(data)} байт)."}


def _save_export(data: bytes, fmt: str, prefix: str, key: str) -> str:
    """Сохранить выгрузку в reports/ и вернуть путь."""
    import os
    ext = {"docx": ".docx", "pdf": ".pdf", "html": ".zip"}[fmt]
    os.makedirs(SETTINGS.reports_dir, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_",
                  str(key))[:60].strip("_") or "docs"
    fd, path = tempfile.mkstemp(prefix=f"docsweb_{safe}_", suffix=ext,
                                dir=str(SETTINGS.reports_dir))
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return path


def _pdf_from_text(title: str, text: str) -> str:
    """Простой PDF из текста (reportlab) для больших ревизий."""
    from io import BytesIO
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    path = pdf_render.make_filename("docsweb_rev",
                                    re.sub(r"\s+", "_", title)[:40])
    styles = pdf_render._register_fonts()
    body = ParagraphStyle("body", fontName=styles[0] or "Helvetica",
                          fontSize=10, leading=14)
    story = [Paragraph(f"<b>{title}</b>", body), Spacer(1, 0.4 * cm)]
    for line in text.splitlines():
        line = line.strip()
        story.append(Paragraph(line if line else "&nbsp;", body))
    SimpleDocTemplate(path, pagesize=A4,
                      leftMargin=2 * cm, rightMargin=2 * cm,
                      topMargin=2 * cm, bottomMargin=2 * cm
                      ).build(story)
    return path


def _slugify(title: str) -> str:
    """Заголовок -> slug (латиница в нижнем регистре, -_)."""
    s = (title or "").strip().lower()
    # кириллица -> транслит (валидные символы SLUG_RE: a-z0-9_-/)
    table = str.maketrans("абвгдеёзийклмнопрстуфхцшъыьэюя",
                          "abvgdeeziyklmnoprstufhcss_y_eua")
    s = s.translate(table)
    s = re.sub(r"[^a-z0-9_/-]+", "-", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s[:60] or "doc"


# ============================================================== команды
def _commands_enabled() -> bool:
    return bool(SETTINGS.docsweb_commands_enabled)


def _commands_disabled_msg() -> str:
    return ("Сохранение команд режима документации выключено "
            "(DOCSWEB_COMMANDS_ENABLED=false).")


def op_command_list(user_id: int) -> dict:
    """`док команды` — список сохранённых команд."""
    require_session(user_id)
    if not _commands_enabled():
        return {"ok": False, "msg": _commands_disabled_msg()}
    items = docsweb_commands.list_commands()
    if not items:
        return {"ok": True, "msg": (
            "Сохранённых команд пока нет. Создайте:\n```\n"
            "док команда создать <имя> <команда с $параметрами>\n```\n"
            "Например: `док команда создать журнал история $1` — потом "
            "`док команда журнал 5`.")}
    lines = [f"Сохранённые команды режима ({len(items)}):"]
    for c in items:
        params = ", ".join("$" + p["name"] for p in (c.get("params") or []))
        head = " ".join(str(c.get("command") or "").split())[:80]
        lines.append(f"  • `{c['name']}`"
                     + (f" ({params})" if params else "")
                     + f" — `док {head}`")
        if c.get("description"):
            lines.append(f"      {str(c['description'])[:120]}")
    lines.append("")
    lines.append("Запуск: `док команда <имя> [значения параметров]`.")
    return {"ok": True, "msg": "\n".join(lines)}


def op_command_create(user_id: int, name: str, command: str) -> dict:
    """`док команда создать <имя> <тело команды с $параметрами>`."""
    sess = require_session(user_id)
    if not _commands_enabled():
        return {"ok": False, "msg": _commands_disabled_msg()}
    return docsweb_commands.create(
        name, command, created_by=str(sess.get("username") or ""))


def op_command_show(user_id: int, name: str) -> dict:
    """`док команда показать <имя>` — тело команды и параметры."""
    require_session(user_id)
    if not _commands_enabled():
        return {"ok": False, "msg": _commands_disabled_msg()}
    cmd, cands = docsweb_commands.find(name)
    if cmd is None:
        return {"ok": False, "msg": docsweb_commands._not_found(name, cands)}
    params = ", ".join("$" + p["name"] for p in (cmd.get("params") or []))
    lines = [f"Команда `{cmd['name']}`:"]
    if cmd.get("description"):
        lines.append(f"  Описание: {cmd['description']}")
    if params:
        lines.append(f"  Параметры: {params}")
    lines.append(f"  Запусков: {int(cmd.get('uses') or 0)}; создал "
                 f"{cmd.get('created_by') or '—'} {cmd.get('created_at')}")
    lines.append("```\nдок " + str(cmd.get("command") or "") + "\n```")
    lines.append("Запуск: `док команда " + str(cmd["name"])
                 + (" <" + " ".join("$" + p["name"] for p in cmd["params"])
                    + ">" if params else "") + "`")
    return {"ok": True, "msg": "\n".join(lines)}


def op_command_delete(user_id: int, name: str) -> dict:
    """`док команда удалить <имя>` — убрать команду."""
    require_session(user_id)
    if not _commands_enabled():
        return {"ok": False, "msg": _commands_disabled_msg()}
    return docsweb_commands.delete(name)


def op_command_run(user_id: int, name: str, args: str) -> dict:
    """`док команда <имя> [значения…]` — выполнить сохранённую команду.

    Возвращает 'commands_used' для телеметрии и 'command' для повтора.
    """
    sess = require_session(user_id)
    if not _commands_enabled():
        return {"ok": False, "msg": _commands_disabled_msg()}
    cmd, cands = docsweb_commands.find(name)
    if cmd is None:
        return {"ok": False,
                "msg": docsweb_commands._not_found(name, cands)}
    values, errors = docsweb_commands.parse_args(args or "",
                                                 cmd.get("params") or [])
    if errors:
        params = ", ".join("$" + p["name"] for p in (cmd.get("params") or []))
        return {"ok": False, "msg": "Значения параметров не приняты: "
                + "; ".join(errors) + "."
                + (f" Параметры команды: {params}." if params else "")}
    rendered, errors = docsweb_commands.render_command(
        cmd.get("command") or "", values)
    if errors:
        return {"ok": False, "msg": "; ".join(errors)}
    docsweb_commands.mark_used(cmd["name"])
    log.info("Режим документации: команда «%s» -> «док %s»", cmd["name"],
             rendered)
    return {"ok": True, "run": rendered, "command": cmd["name"]}


# ================================================================ справка
DOCSWEB_HELP = """*Режим документации* — сервер Documentation_Editor из чата.
Доступ: только роль «Администратор», вход `док вход <логин> <пароль>`.
Логин с пробелами — обязательно в кавычках:
`док вход "Ghjrjamtd Д.В." <пароль>`. Пароль может содержать пробелы.

*Сессия и обзор*
  • `док сервер` — статус сервера Documentation_Editor
  • `док программы [ID|часть имени]` — список программ / карточка
  • `док кто` — кто вошёл; `док выход` — закрыть сессию

*Чтение*
  • `док статьи [ID|имя программы] [техническая|пользовательская]` —
    статьи программы или общие (без программы)
  • `док статья <ID>` — карточка статьи + текст (большие — PDF-файлом)
  • `док поиск <текст> [программа] [вид]` — полнотекстовый поиск статей
  • `док ревизии <ID статьи>` — список ревизий; `док ревизия <ID>` — текст
  • `док история <ID|имя программы>` — записи истории обновлений

*Экспорт (файл в чат)*
  • `док экспорт статья <ID> <docx|pdf|html>` — статья
  • `док экспорт программа <ID|имя> <docx|pdf|html> [вид]` — документация
    программы (html — архив статического сайта)

*Изменения (всегда с подтверждением: «да» / «отмена»)*
  • `док история добавить <ID|имя> <текст>` — запись в историю программы
  • `док создать <заголовок> [slug=<имя>] [программа=<ID>] [вид=…]
    [раздел=<имя>] [порядок=<n>] [текст=<содержимое>]`
  • `док изменить <ID> [текст=…] [заголовок=…] [раздел=…] [программа=<ID>]`
  • `док удалить <ID>` — удалить статью целиком
  • `док вернуть <ID ревизии>` — восстановить старую версию статьи

*Сохранённые команды (DOCSWEB_COMMANDS_ENABLED)*
  • `док команда создать <имя> <команда с $параметрами>` — сохранить
    (например: `док команда создать журнал история $1` — потом
    `док команда журнал 5`)
  • `док команды` — список; `док команда показать <имя>` — тело команды
  • `док команда <имя> [значения…]` — запуск: значения по порядку
    (`5`) или по имени (`программа=5`); `$1`/`$2` — позиционные,
    `$имя` — именованные параметры
  • `док команда удалить <имя>` — удалить

Значения `вид`: «техническая»/«пользовательская» или tech/user.
Изменяющие операции бот выполняет только после подтверждения. Текст
статьи/ревизии от DOCSWEB_PDF_CHARS_MIN символов уходит PDF-файлом
(в чате — превью). Пароль в чате нигде не сохраняется и не пишется
в логи — в телеметрию команда попадает в маскированном виде."""


def op_help(user_id: int) -> dict:
    # справку можно читать и без входа — там нет данных, только команды
    return {"ok": True, "msg": DOCSWEB_HELP}
