"""HTTP-клиент портала Main (серверы приложений NPK2) — скриншоты W2200.

Скриншоты экранов установок хранятся на диске СЕРВЕРОВ приложений Main.
ОСНОВНОЕ место (сервер Main, ветка fix/w2200-screens-webapp-root):
папка ``W2200_screens`` в КОРНЕ сервера (корне веб-приложения) — файлы
из неё Tomcat отдаёт по HTTP НАПРЯМУЮ, БЕЗ входа на портал:

    http://<сервер>:<порт>/W2200_screens/<имя>.png

Имя файла бот знает из БД (w2200_screens.FileName). Запасной путь —
страница ``w2200Shot.jsp?ID=<строка w2200_screens>`` (требует входа;
отыскивает и СТАРЫЕ файлы, писавшиеся в
SYNC_FILES_DIRECTORY/W2200_screens из servers_options — локально это
был относительный путь «Server\\W2200_screens»).

Адреса серверов берутся АВТОМАТИЧЕСКИ из таблицы ``serverlist`` MySQL-БД
бота (как ``Servers.listServers("Aplication")`` на портале Main):
серверы типа Application (в таблице пишется 'Aplication') c Active=1 И
Online=1. PNG-файл лежит на диске ТОГО сервера, куда установка прислала
скрин, поэтому картинка ищется на ВСЕХ серверах по очереди
(fetch_screenshot: сначала статикой из корня без пароля, затем через
w2200Shot.jsp) — отдаёт сервер, у которого файл есть; ни один не
ответил PNG -> «Скрин не найден» с перечнем проверенных серверов.
Таблица serverlist недоступна/пуста -> запасной адрес MAIN_BASE_URL
из .env (как раньше, один сервер).

Вход (только для запасного пути w2200Shot.jsp) выполняется САМ бот —
пароль в чат вводить не нужно:

  1. сервисная учётка ``MAIN_LOGIN``/``MAIN_PASSWORD`` из .env — MAIN_LOGIN
     это ID пользователя из таблицы «пользователи» (так же работает форма
     входа портала: select с ID + поле Password -> POST /CheckUser);
  2. если учётка не задана — АВТОВХОД: бот берёт пользователя прямо из
     таблицы «пользователи» MySQL (ID + Password, доступ с
     AccessLevel <= 10, наименьшие права из подходящих) и входит от его
     имени — тот же приём, что «автовход в web-интерфейс установки»
     psiInstallations.jsp (webLogin из psiInstallationsData.jsp: портал сам
     читает Name/Password пользователя из БД, чтобы не вводить их вручную).

Логин: ``POST /CheckUser`` с полями ``user`` (ID), ``password``;
успех проверяется запросом ``w2200Data.jsp`` (не ``{"error":"unauthorized"}``).
При ответе 401 клиент входит заново и повторяет запрос один раз
(сессия могла протухнуть). Пароль нигде не логируется.

Ни serverlist, ни MAIN_BASE_URL не заданы -> get_servers() возвращает
пустой список: команда «скрин …» показывает метаданные из БД без
картинки (fetch_screenshot объяснит, что настроить).
"""
from __future__ import annotations

import logging
import os
import re
from typing import Optional
from urllib.parse import quote

import requests
from sqlalchemy import text

import db
from config import SETTINGS

log = logging.getLogger(__name__)

# уровень доступа, при котором портал пускает на w2200Shot.jsp (как
# index.jsp / w2200Shot.jsp: AccessLevel <= 10)
_MAX_ACCESS_LEVEL = 10

# тип сервера приложений в serverlist: в данных пишется 'Aplication',
# допускаем и правильное 'Application' (выборка то же, что
# Servers.listServers("Aplication") на портале Main)
_SERVER_TYPE_SQL = "(`Type` = 'Aplication' OR `Type` = 'Application')"

# папка скриншотов в КОРНЕ сервера Main (создаётся сервером при приёме
# скрина, ветка fix/w2200-screens-webapp-root): файлы из неё Tomcat отдаёт
# по HTTP напрямую — БЕЗ входа на портал
_SCREENS_FOLDER = "W2200_screens"

# безопасное имя файла для запроса из корня сервера: буквы/цифры/._-
_SAFE_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class MainPortalError(RuntimeError):
    """Ошибка портала Main (текст готов для показа в чат)."""


class MainPortalClient:
    """Минимальный клиент портала Main (requests, cookie-сессия JSESSIONID)."""

    def __init__(self, base_url: str, login: str, password: str,
                 timeout: Optional[float] = None,
                 verify_ssl: Optional[bool] = None,
                 ca_bundle: Optional[str] = None) -> None:
        base = (base_url or "").strip().rstrip("/")
        if not base.lower().startswith(("http://", "https://")):
            raise MainPortalError(
                "MAIN_BASE_URL должен начинаться с http:// или https://")
        self.base_url = base
        self.login = login
        self.password = password
        self.timeout = float(timeout or SETTINGS.main_timeout or 30.0)
        verify = ca_bundle if ca_bundle else (
            SETTINGS.main_verify_ssl if verify_ssl is None else verify_ssl)
        self.session = requests.Session()
        self.session.verify = verify
        self._authorised = False

    # ------------------------------------------------------------------ вход
    def _login(self) -> None:
        """Вход на портал: POST /CheckUser (user=ID, password)."""
        if not self.login or not self.password:
            raise MainPortalError(
                "Не задана учётка для входа на портал Main "
                "(MAIN_LOGIN / MAIN_PASSWORD в .env; либо включите "
                "автовход MAIN_AUTOLOGIN=true)")
        try:
            self.session.post(
                f"{self.base_url}/CheckUser",
                data={"user": self.login, "password": self.password,
                      "login": "1"},
                timeout=self.timeout,
                allow_redirects=True)
        except requests.RequestException as e:
            raise MainPortalError(
                f"Портал Main недоступен ({self.base_url}): {e}") from e
        if not self._check_session():
            raise MainPortalError(
                "Вход на портал Main не прошёл (неверный MAIN_LOGIN/"
                "MAIN_PASSWORD или пользователь без доступа)")
        self._authorised = True
        log.info("Main: вход выполнен (пользователь ID %s)", self.login)

    def _check_session(self) -> bool:
        """Сессия жива? Проверка по w2200Data.jsp (401/unauthorized = нет)."""
        try:
            resp = self.session.get(
                f"{self.base_url}/w2200Data.jsp",
                params={"_check": "1"},
                timeout=self.timeout,
                allow_redirects=False)
        except requests.RequestException:
            return False
        if resp.status_code == 401:
            return False
        body = (resp.text or "")[:200]
        return "unauthorized" not in body.lower()

    def _ensure_auth(self) -> None:
        if not self._authorised:
            self._login()

    # ------------------------------------------------------------ скриншот
    def get_screenshot_static(self, file_name: str) -> bytes:
        """PNG НАПРЯМУЮ из корня сервера: /W2200_screens/<имя>.png.

        Папка W2200_screens в корне веб-приложения создаётся сервером
        Main при приёме скриншота (ветка fix/w2200-screens-webapp-root);
        файлы из неё Tomcat отдаёт как статику — БЕЗ входа на портал,
        пароль не нужен (исходное требование команды «скрин <№>»).

        404 — файла нет на ЭТОМ сервере (обычная ситуация: файл лежит на
        другом); MainPortalError с короткой причиной.
        """
        name = str(file_name or "").strip()
        if not name or not _SAFE_FILE_NAME.match(name):
            raise MainPortalError(
                f"некорректное имя файла скриншота: {name!r}")
        url = f"{self.base_url}/{_SCREENS_FOLDER}/{quote(name)}"
        try:
            resp = self.session.get(url, timeout=self.timeout,
                                    allow_redirects=False)
        except requests.RequestException as e:
            raise MainPortalError(
                f"Портал Main недоступен ({self.base_url}): {e}") from e
        if resp.status_code == 404:
            raise MainPortalError(
                f"файла нет в корне сервера (папка {_SCREENS_FOLDER})")
        if resp.status_code != 200:
            raise MainPortalError(
                f"Портал Main ответил HTTP {resp.status_code} на "
                f"{_SCREENS_FOLDER}/{name}")
        content = resp.content or b""
        if not content.startswith(b"\x89PNG"):
            raise MainPortalError(
                "Портал Main не отдал PNG: "
                + content[:200].decode("utf-8", "replace").strip())
        return content

    def get_screenshot(self, screen_id: int, thumb: bool = False) -> bytes:
        """PNG скриншота по ID строки w2200_screens (w2200Shot.jsp).

        Запасной путь (требует входа): находит и СТАРЫЕ файлы, писавшиеся
        в SYNC_FILES_DIRECTORY/W2200_screens из servers_options.
        thumb=True — уменьшенная копия (width=600, как на psiInstallations).
        401 — повторный вход и одна повторная попытка (сессия протухла).
        404 — записи/файла нет: MainPortalError с текстом страницы.
        """
        params = {"ID": str(int(screen_id))}
        if thumb:
            params["thumb"] = "1"
        self._ensure_auth()
        resp = self._get_shot(params)
        if resp.status_code == 401:
            self._authorised = False
            self._login()
            resp = self._get_shot(params)
        if resp.status_code == 404:
            raise MainPortalError(
                "Скриншот не найден на сервере Main: "
                + (resp.text or "screenshot not found").strip()[:200])
        if resp.status_code != 200:
            raise MainPortalError(
                f"Портал Main ответил HTTP {resp.status_code} "
                "на w2200Shot.jsp")
        content = resp.content or b""
        if not content.startswith(b"\x89PNG"):
            # не картинка — страница с текстом ошибки
            raise MainPortalError(
                "Портал Main не отдал PNG: "
                + content[:200].decode("utf-8", "replace").strip())
        return content

    def get_screenshot_any(self, screen_id: int, file_name: str = "",
                           thumb: bool = False) -> tuple:
        """PNG всеми путями: (байты, способ 'static' | 'jsp').

        1) статика из корня сервера (W2200_screens/<имя>) — БЕЗ пароля,
           основное место хранения на сервере Main;
        2) w2200Shot.jsp?ID=<строка> — с входом; отыщет и старые файлы,
           писавшиеся в Server\\W2200_screens (servers_options), и серверы
           со старой сборкой без папки в корне.
        """
        if file_name and not thumb:
            try:
                return self.get_screenshot_static(file_name), "static"
            except MainPortalError:
                pass                                  # пробуем запасной путь
        return self.get_screenshot(screen_id, thumb=thumb), "jsp"

    def _get_shot(self, params: dict) -> requests.Response:
        try:
            return self.session.get(
                f"{self.base_url}/w2200Shot.jsp", params=params,
                timeout=self.timeout, allow_redirects=False)
        except requests.RequestException as e:
            raise MainPortalError(
                f"Портал Main недоступен ({self.base_url}): {e}") from e


# ------------------------------------------------------------- фабрика
_client: Optional[MainPortalClient] = None
# клиенты серверов из serverlist, по адресу (сессия сохраняется между
# запросами; серверы меняются редко — кэш живёт до reset_client)
_clients_by_url: dict[str, MainPortalClient] = {}


def list_app_servers() -> list[dict]:
    """Серверы приложений из таблицы serverlist БД бота — адреса берутся
    из MySQL АВТОМАТИЧЕСКИ (MAIN_BASE_URL не нужен).

    Отбор как в Servers.listServers("Aplication") / getActiveServer на
    портале Main: тип Application (в таблице пишется 'Aplication'),
    Active=1 И Online=1. Пример выборки (serverlist):

      (1, 'C-0561', '127.0.0.1', 8084, 1, 1, 'Aplication', ...)
      (7, 'D-0215', 'D-0215',  8080, 1, 1, 'Aplication', ...)
      (13, 'MES1',  'MES1',     8080, 1, 1, 'Aplication', ...)
      (37, 'MES2',  'MES2',     8080, 1, 1, 'Aplication', ...)

    Возвращает [{id, name, ip, port, url}], url = схема://IP:Port
    (MAIN_SERVER_SCHEME, по умолчанию http). Таблица недоступна/пуста -> []
    (вызывающий код откатывается на MAIN_BASE_URL).
    """
    table = (SETTINGS.main_serverlist_table or "serverlist").strip()
    # имя таблицы в MySQL зависит от регистра: в БД бота она может быть
    # 'serverlist', в коде Main — 'ServerList'; пробуем оба написания
    variants = [table]
    alt = table[0].swapcase() + table[1:]
    if alt.lower() == table.lower() and alt != table:
        variants.append(alt)
    sql = (f"SELECT `ID`, `Name`, `IP`, `Port` FROM `{{t}}` "
           f"WHERE {_SERVER_TYPE_SQL} AND `Active` = 1 AND `Online` = 1 "
           f"ORDER BY CAST(`ID` AS SIGNED)")
    rows: list[dict] = []
    last_err: Optional[Exception] = None
    for name in variants:
        try:
            rows = db.fetchall(sql.format(t=name))
            break
        except Exception as e:                      # noqa: BLE001
            last_err = e
    else:
        log.warning("serverlist: не прочитана (%s): %s", table, last_err)
        return []
    out = []
    for r in rows:
        ip = str(r.get("IP") or "").strip()
        port = str(r.get("Port") or "").strip()
        if not ip or not port.isdigit():
            continue
        out.append({
            "id": str(r.get("ID") or "").strip(),
            "name": str(r.get("Name") or "").strip(),
            "ip": ip,
            "port": port,
            "url": (f"{SETTINGS.main_server_scheme}://{ip}:{port}"),
        })
    return out


def server_label(server: Optional[dict]) -> str:
    """Сервер для сообщений чата: 'D-0215 (D-0215:8080)' или адрес из .env."""
    if not server:
        return ""
    ip, port = server.get("ip"), server.get("port")
    host = f"{ip}:{port}" if ip and port else server.get("url") or ""
    name = server.get("name") or server.get("id") or ""
    return f"{name} ({host})" if name and host else (name or host)


def _credentials() -> tuple[str, str]:
    """(login, password): MAIN_LOGIN/MAIN_PASSWORD либо автовход из БД."""
    login, password = SETTINGS.main_login, SETTINGS.main_password
    if not login or not password:
        auto = _autologin_credentials()
        if auto is not None:
            login, password = auto
    return login, password


def _client_for(url: str) -> MainPortalClient:
    """Клиент портала конкретного сервера (кэш по адресу).

    Таймаут для серверов из serverlist короче основного
    (MAIN_SERVERS_TIMEOUT): перебор нескольких серверов не должен
    занимать минуты, зависший сервер пропускается быстро.
    """
    c = _clients_by_url.get(url)
    if c is None:
        login, password = _credentials()
        c = MainPortalClient(
            url, login, password,
            timeout=min(SETTINGS.main_servers_timeout, SETTINGS.main_timeout),
            verify_ssl=SETTINGS.main_verify_ssl,
            ca_bundle=SETTINGS.main_ca_bundle or None)
        _clients_by_url[url] = c
    return c


def get_servers() -> list[tuple[dict, MainPortalClient]]:
    """[(сервер, клиент)] для поиска скриншота.

    Адреса — из таблицы serverlist (тип Application, Active=1, Online=1,
    см. list_app_servers); если таблица недоступна или пуста — запасной
    вариант MAIN_BASE_URL из .env (один сервер, как раньше).
    """
    servers = list_app_servers()
    if not servers:
        base = (SETTINGS.main_base_url or "").strip()
        if not base:
            return []
        servers = [{"id": "", "name": "", "ip": "", "port": "", "url": base}]
    out: list[tuple[dict, MainPortalClient]] = []
    for s in servers:
        try:
            out.append((s, _client_for(s["url"])))
        except MainPortalError as e:
            log.warning("Main: сервер %s пропущен: %s", s.get("url"), e)
    return out


def fetch_screenshot(screen_id: int, file_name: str = "",
                     thumb: bool = False) -> tuple:
    """PNG скриншота со ВСЕХ серверов приложений: (байты, сервер-источник).

    PNG-файл лежит на диске ТОГО сервера, куда установка прислала скрин
    (UploadScreenShot — в папку W2200_screens КОРНЯ сервера), метаданные
    в БД общие. На каждом сервере из serverlist (Active=1, Online=1)
    пробуем по порядку (main_client.get_screenshot_any):
      1) ``/W2200_screens/<имя>.png`` — статика из корня сервера, БЕЗ
         пароля (file_name из строки w2200_screens);
      2) ``w2200Shot.jsp?ID=..`` — с входом; находит и СТАРЫЕ файлы,
         писавшиеся в Server\\W2200_screens (servers_options).
    Сервер, ответивший не-PNG/404/недоступный, пропускается — пробуем
    следующий (как restoreFromServers в ArchiveFileDownload портала Main).

    Ни один сервер не отдал PNG -> MainPortalError «Скрин не найден»
    с перечнем проверенных серверов и краткой причиной по каждому.
    Адресов нет вовсе (serverlist пуст и MAIN_BASE_URL не задан) ->
    MainPortalError с подсказкой, что настроить.
    """
    servers = get_servers()
    if not servers:
        raise MainPortalError(
            "PNG-картинка не получена: нет адресов серверов приложений — "
            "таблица serverlist в БД недоступна/пуста и MAIN_BASE_URL "
            "не задан (добавьте адрес портала в .env либо создайте "
            "таблицу serverlist на сервере Main)")
    tried: list[str] = []
    for server, client in servers:
        label = server_label(server)
        try:
            png, how = client.get_screenshot_any(screen_id, file_name,
                                                 thumb=thumb)
            log.info("Скрин W2200 ID %s: получен с сервера %s (%s)",
                     screen_id, label, how)
            return png, server
        except MainPortalError as e:
            reason = _short_reason(e)
            log.info("Скрин W2200 ID %s: сервер %s — %s", screen_id, label, e)
            tried.append(f"{label} — {reason}" if label else reason)
    raise MainPortalError(
        f"Скрин не найден (строка ID {screen_id}): "
        + ("; ".join(tried) if tried else "серверы не отвечают")
        + ". Проверены серверы: "
        + ", ".join(server_label(s) or s.get("url", "?") for s, _ in servers)
        + (". Файл ищется в корне сервера (папка " + _SCREENS_FOLDER
           + ", без пароля) и через w2200Shot.jsp; сервер пишет новые "
           "скрины в корень — старые лежат в Server\\W2200_screens"
           if file_name else ""))


def _short_reason(e: Exception) -> str:
    """Причина отказа сервера одним-двумя словами (для итогового списка)."""
    s = str(e)
    if "не найден" in s or "файла нет" in s:
        return "файла нет"
    if "недоступен" in s or "Timeout" in s or "timed out" in s.lower():
        return "недоступен"
    if "не отдал PNG" in s:
        return "не PNG"
    if "не прошёл" in s or "Не задана учётка" in s:
        return "вход не прошёл"
    return "ошибка"


def get_client() -> Optional[MainPortalClient]:
    """Клиент портала Main из MAIN_BASE_URL или None (адрес не задан).

    Учётка: MAIN_LOGIN/MAIN_PASSWORD из .env, иначе — автовход
    (пользователь из таблицы «пользователи», см. _autologin_credentials).
    Для поиска скриншотов по всем серверам использовать fetch_screenshot/
    get_servers; этот клиент — запасной одиночный адрес из .env.
    """
    global _client
    if _client is not None:
        return _client
    base = SETTINGS.main_base_url
    if not base:
        return None
    login, password = SETTINGS.main_login, SETTINGS.main_password
    if not login or not password:
        auto = _autologin_credentials()
        if auto is None:
            if SETTINGS.main_autologin:
                log.warning("Main: автовход не нашёл пользователя в БД — "
                            "задайте MAIN_LOGIN/MAIN_PASSWORD в .env")
            return None
        login, password = auto
    try:
        _client = MainPortalClient(
            base, login, password,
            timeout=SETTINGS.main_timeout,
            verify_ssl=SETTINGS.main_verify_ssl,
            ca_bundle=SETTINGS.main_ca_bundle or None)
    except MainPortalError as e:
        log.warning("Main: клиент не создан: %s", e)
        return None
    return _client


def reset_client() -> None:
    """Сбросить клиентов (после смены MAIN_* настроек в веб-консоли)."""
    global _client
    _client = None
    _clients_by_url.clear()


def _autologin_credentials() -> Optional[tuple[str, str]]:
    """АВТОВХОД: (ID, Password) пользователя из таблицы «пользователи».

    Как psiInstallationsData.jsp читает Name/Password текущего пользователя
    для автовхода в web-интерфейсы установок — бот читает учётку из MySQL
    напрямую. Берётся пользователь с AccessLevel <= 10 (достаточно для
    w2200Shot.jsp) и НЕпустым паролем, с наименьшими правами из подходящих
    (наибольший AccessLevel). Пароль наружу не отдаётся и не логируется.
    """
    if not SETTINGS.main_autologin:
        return None
    table = os.environ.get("DB_AUTH_USERS_TABLE", "пользователи").strip() \
        or "пользователи"
    try:
        engine = db.get_engine()
        if engine is None:
            return None
        with engine.connect() as conn:
            row = conn.execute(text(
                f"SELECT `ID`, `Name`, `Password`, `AccessLevel` "
                f"FROM `{table}` "
                f"WHERE `Password` IS NOT NULL AND `Password` <> '' "
                f"AND CAST(`AccessLevel` AS SIGNED) <= :maxlevel "
                f"ORDER BY CAST(`AccessLevel` AS SIGNED) DESC, "
                f"CAST(`ID` AS SIGNED) ASC LIMIT 1"),
                {"maxlevel": _MAX_ACCESS_LEVEL}).mappings().first()
    except Exception as e:                      # noqa: BLE001
        log.info("Main: автовход — таблица пользователей недоступна: %s", e)
        return None
    if not row:
        return None
    log.info("Main: автовход под пользователем ID %s (%s)",
             row.get("ID"), row.get("Name"))
    return str(row.get("ID")), str(row.get("Password") or "")


def screenshot_file_name(serial: str, screen_row_id: str) -> str:
    """Имя PNG-файла для отправки в чат: w2200_<серийный>_<ID строки>.png."""
    clean = re.sub(r"[^0-9A-Za-z_-]", "", str(serial or "")) or "inst"
    return f"w2200_{clean}_{screen_row_id}.png"
