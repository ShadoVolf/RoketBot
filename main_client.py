"""HTTP-клиент портала Main (сервер NPK2) — скриншоты W2200 в чат.

Скриншоты экранов установок хранятся на диске СЕРВЕРА Main (каталог
W2200_SCREENS_DIRECTORY), в БД — только метаданные (w2200_screens).
Отдаёт PNG страница ``w2200Shot.jsp?ID=<строка w2200_screens>`` — как и
весь портал, страница требует входа (сессия ``loginuser``, AccessLevel <= 10).

Вход выполняется САМ бот — пароль в чат вводить не нужно:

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

MAIN_BASE_URL пуст -> get_client() возвращает None: команда «скрин …»
показывает метаданные из БД без картинки (подсказка — задать адрес).
"""
from __future__ import annotations

import logging
import os
import re
from typing import Optional

import requests
from sqlalchemy import text

import db
from config import SETTINGS

log = logging.getLogger(__name__)

# уровень доступа, при котором портал пускает на w2200Shot.jsp (как
# index.jsp / w2200Shot.jsp: AccessLevel <= 10)
_MAX_ACCESS_LEVEL = 10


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
    def get_screenshot(self, screen_id: int, thumb: bool = False) -> bytes:
        """PNG скриншота по ID строки w2200_screens (w2200Shot.jsp).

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


def get_client() -> Optional[MainPortalClient]:
    """Клиент портала Main или None, если MAIN_BASE_URL не задан.

    Учётка: MAIN_LOGIN/MAIN_PASSWORD из .env, иначе — автовход
    (пользователь из таблицы «пользователи», см. _autologin_credentials).
    Ошибки входа не бросаются здесь — проявятся при первом запросе.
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
    """Сбросить клиент (после смены MAIN_* настроек в веб-консоли)."""
    global _client
    _client = None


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
