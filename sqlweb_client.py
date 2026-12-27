"""HTTP-клиент REST API сервера Sql-web-client (режим SQL-сервера в чате).

Сервер: https://github.com/ShadoVolf/Sql-web-client (ветка feat/table-designer).
FastAPI + JWT-сессии:
  POST /api/auth/login  {login, password} -> {access_token, refresh_token, user};
  access-токен короткоживущий, при 401 выполняется /api/auth/refresh и запрос
  повторяется; если refresh-сессия отозвана — тихий повторный вход сервисной
  учёткой.

Ошибки сервера приходят в формате {"error": {"code", "message", "details"}}
— клиент бросает SqlWebError с понятным текстом для чата.

Все методы (кроме login/refresh/health) требуют валидной пары токенов;
первый же вызов сам выполнит вход (ленивая авторизация).
"""
from __future__ import annotations

import logging
from typing import Any, Optional

import requests

from config import SETTINGS

log = logging.getLogger(__name__)

# SQL-запрос может выполняться дольше обычного HTTP-вызова — для query/script
# таймаут увеличивается до этого минимума (сек)
QUERY_MIN_TIMEOUT = 180.0


class SqlWebError(RuntimeError):
    """Ошибка REST API Sql-web-client (текст готов для показа в чате)."""

    def __init__(self, message: str, code: str = "", status: int = 0) -> None:
        super().__init__(message)
        self.code = code or ""
        self.status = status


class SqlWebClient:
    """Минимальный клиент REST API Sql-web-client (requests, без SDK)."""

    def __init__(self, base_url: str, login: str, password: str,
                 timeout: Optional[float] = None,
                 verify_ssl: Optional[bool] = None,
                 ca_bundle: Optional[str] = None) -> None:
        base = (base_url or "").strip().rstrip("/")
        if not base.lower().startswith(("http://", "https://")):
            raise SqlWebError(
                "SQLWEB_BASE_URL должен начинаться с http:// или https://")
        if not login or not password:
            raise SqlWebError(
                "Не задана сервисная учётка Sql-web-client "
                "(SQLWEB_LOGIN / SQLWEB_PASSWORD в .env)")
        self.base_url = base
        self.login = login
        self.password = password
        self.timeout = float(timeout or SETTINGS.sqlweb_timeout or 30.0)
        verify = ca_bundle if ca_bundle else (
            SETTINGS.sqlweb_verify_ssl if verify_ssl is None else verify_ssl)
        self.session = requests.Session()
        self.session.verify = verify
        self._access: str = ""
        self._refresh: str = ""
        self.user: dict = {}          # {id, login, role, disabled}

    # ----------------------------------------------------------------- auth
    def _login(self) -> None:
        """Вход сервисной учёткой; хранит пару токенов и данные пользователя."""
        try:
            resp = self.session.post(
                f"{self.base_url}/api/auth/login",
                json={"login": self.login, "password": self.password},
                timeout=self.timeout)
        except requests.RequestException as e:
            raise SqlWebError(f"Сервер SQL недоступен ({self.base_url}): {e}") from e
        data = self._parse_json(resp, "auth/login")
        if resp.status_code != 200:
            raise SqlWebError(
                f"Вход сервисной учётки не прошёл: {self._error_text(data, resp)}",
                status=resp.status_code)
        self._access = str(data.get("access_token") or "")
        self._refresh = str(data.get("refresh_token") or "")
        if not self._access:
            raise SqlWebError("Сервер SQL не вернул access_token")
        self.user = dict(data.get("user") or {})
        role = self.user.get("role", "?")
        log.info("Sql-web-client: вошли как %s (роль %s)",
                 self.user.get("login", self.login), role)

    def _refresh_tokens(self) -> bool:
        """Обновить пару токенов; False — refresh-сессия недействительна."""
        if not self._refresh:
            return False
        try:
            resp = self.session.post(
                f"{self.base_url}/api/auth/refresh",
                json={"refresh_token": self._refresh},
                timeout=self.timeout)
        except requests.RequestException:
            return False
        if resp.status_code != 200:
            return False
        try:
            data = resp.json()
        except ValueError:
            return False
        self._access = str(data.get("access_token") or "")
        self._refresh = str(data.get("refresh_token") or "")
        if data.get("user"):
            self.user = dict(data["user"])
        return bool(self._access)

    def _ensure_auth(self) -> None:
        if self._access:
            return
        self._login()

    def _auth_headers(self) -> dict:
        return {"Authorization": f"Bearer {self._access}"}

    # ----------------------------------------------------------------- core
    @staticmethod
    def _parse_json(resp: requests.Response, what: str) -> Any:
        try:
            data = resp.json()
        except ValueError as e:
            raise SqlWebError(
                f"{what}: сервер вернул не JSON (HTTP {resp.status_code})") from e
        return data

    @staticmethod
    def _error_text(data: dict, resp: requests.Response) -> str:
        """Текст ошибки из {"error": {"code", "message", "details"}}."""
        err = data.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or "").strip()
            return msg or f"HTTP {resp.status_code}"
        if err is not None:
            return str(err)
        detail = data.get("detail")
        if isinstance(detail, dict):
            return str(detail.get("message") or detail)
        return str(detail or f"HTTP {resp.status_code}")

    def _request(self, method: str, path: str, *, json_body=None,
                 params: Optional[dict] = None,
                 timeout: Optional[float] = None,
                 retry_auth: bool = True) -> Any:
        """Запрос с Bearer-токеном; при 401 — refresh и повтор (один раз)."""
        self._ensure_auth()
        t = timeout or self.timeout
        url = f"{self.base_url}{path}"
        resp = self._do(method, url, json_body, params, t)
        if resp.status_code == 401 and retry_auth:
            if self._refresh_tokens():
                resp = self._do(method, url, json_body, params, t)
            else:
                # refresh-сессия отозвана/истекла: тихий повторный вход
                log.info("Sql-web-client: refresh не прошёл — повторный вход")
                self._access = ""
                self._login()
                resp = self._do(method, url, json_body, params, t)
        data = self._parse_json(resp, path)
        if resp.status_code >= 400:
            raise SqlWebError(self._error_text(data, resp),
                              status=resp.status_code)
        return data

    def _do(self, method: str, url: str, json_body, params, t: float) \
            -> requests.Response:
        try:
            return self.session.request(
                method, url, json=json_body, params=params, headers=self._auth_headers(),
                timeout=t)
        except requests.RequestException as e:
            raise SqlWebError(f"Сервер SQL недоступен: {e}") from e

    def _get(self, path: str, **params: Any) -> dict:
        clean = {k: v for k, v in params.items() if v is not None}
        return self._request("GET", path, params=clean or None)

    def _post(self, path: str, json_body: dict, **kwargs) -> dict:
        return self._request("POST", path, json_body=json_body, **kwargs)

    # ------------------------------------------------------------- service
    def health(self) -> dict:
        """Статус сервера: GET /api/health (без авторизации)."""
        try:
            resp = self.session.get(f"{self.base_url}/api/health",
                                    timeout=self.timeout)
        except requests.RequestException as e:
            raise SqlWebError(f"Сервер SQL недоступен ({self.base_url}): {e}") from e
        data = self._parse_json(resp, "api/health")
        if resp.status_code >= 400:
            raise SqlWebError(self._error_text(data, resp),
                              status=resp.status_code)
        return data

    def me(self) -> dict:
        return self._get("/api/auth/me")

    def query_limits(self) -> dict:
        return self._get("/api/queries/limits")

    # ---------------------------------------------------------- connections
    def connections(self) -> list[dict]:
        """Список подключений: GET /api/connections."""
        data = self._get("/api/connections")
        return data if isinstance(data, list) else []

    def connection(self, connection_id: int) -> dict:
        return self._get(f"/api/connections/{int(connection_id)}")

    def test_connection(self, connection_id: int) -> dict:
        """Проверка связи: POST /api/connections/{id}/test."""
        return self._post(f"/api/connections/{int(connection_id)}/test", {})

    def databases(self, connection_id: int) -> list[str]:
        data = self._get(f"/api/connections/{int(connection_id)}/databases")
        return [str(x) for x in data] if isinstance(data, list) else []

    # ------------------------------------------------------------- metadata
    def tables(self, connection_id: int, database: str = "") -> list[dict]:
        """Список таблиц подключения (TableItemResponse: name, schema, table_type)."""
        data = self._get(f"/api/connections/{int(connection_id)}/tables",
                         database=database or None)
        return data if isinstance(data, list) else []

    def structure(self, connection_id: int, table: str, database: str = "") -> dict:
        """Структура: колонки, PK, индексы, DDL (GET .../structure)."""
        return self._get(f"/api/connections/{int(connection_id)}/structure",
                         table=table, database=database or None)

    # ----------------------------------------------------------------- rows
    def rows(self, connection_id: int, table: str, database: str = "",
             page: int = 1, page_size: Optional[int] = None,
             search: str = "", sort: Optional[list[dict]] = None,
             filters: Optional[list[dict]] = None) -> dict:
        """Страница данных таблицы (POST .../rows, TableReadRequest).

        page_size ограничивается 1..500: у TableReadRequest сервера стоит
        le=500, большее значение даёт HTTP 422.
        """
        body: dict[str, Any] = {
            "table": table,
            "page": max(1, int(page or 1)),
            "page_size": min(max(1, int(page_size or SETTINGS.sqlweb_page_size
                                       or 10)), 500),
            "search": search or "",
            "sort": sort or [],
            "filters": filters or [],
        }
        if database:
            body["database"] = database
        return self._post(f"/api/connections/{int(connection_id)}/rows", body)

    def changes(self, connection_id: int, table: str, *,
                database: str = "",
                updates: Optional[list[dict]] = None,
                inserts: Optional[list[dict]] = None,
                deletes: Optional[list[dict]] = None) -> dict:
        """Изменение строк (POST .../changes): {updated, inserted, deleted}."""
        body: dict[str, Any] = {
            "table": table,
            "updates": updates or [],
            "inserts": inserts or [],
            "deletes": deletes or [],
        }
        if database:
            body["database"] = database
        return self._post(f"/api/connections/{int(connection_id)}/changes", body)

    # ----------------------------------------------------------------- SQL
    def query(self, connection_id: int, sql: str, *,
              database: str = "",
              limit: Optional[int] = None,
              timeout_ms: Optional[int] = None,
              confirm_no_where: bool = False) -> dict:
        """Выполнить один SQL-оператор (POST .../query)."""
        body: dict[str, Any] = {"sql": sql}
        if database:
            body["database"] = database
        if limit:
            body["limit"] = int(limit)
        if timeout_ms:
            body["timeout_ms"] = int(timeout_ms)
        if confirm_no_where:
            body["confirm_no_where"] = True
        return self._post(f"/api/connections/{int(connection_id)}/query", body,
                          timeout=max(self.timeout, QUERY_MIN_TIMEOUT))

    def script(self, connection_id: int, sql: str, *,
               database: str = "",
               limit: Optional[int] = None,
               timeout_ms: Optional[int] = None,
               stop_on_error: bool = True,
               confirm_no_where: bool = False) -> dict:
        """Выполнить пакет SQL-операторов (POST .../script)."""
        body: dict[str, Any] = {"sql": sql, "stop_on_error": stop_on_error}
        if database:
            body["database"] = database
        if limit:
            body["limit"] = int(limit)
        if timeout_ms:
            body["timeout_ms"] = int(timeout_ms)
        if confirm_no_where:
            body["confirm_no_where"] = True
        return self._post(f"/api/connections/{int(connection_id)}/script", body,
                          timeout=max(self.timeout, QUERY_MIN_TIMEOUT))

    # --------------------------------------------------------------- export
    def export(self, connection_id: int, table: str, fmt: str = "xlsx",
               *, database: str = "", search: str = "",
               sort: Optional[list[dict]] = None,
               filters: Optional[list[dict]] = None,
               max_rows: int = 50000) -> bytes:
        """Выгрузка таблицы в файл (POST .../export/{fmt}) -> bytes."""
        body: dict[str, Any] = {
            "table": table,
            "max_rows": int(max_rows),
            "search": search or "",
            "sort": sort or [],
            "filters": filters or [],
        }
        if database:
            body["database"] = database
        fmt = "xlsx" if fmt.lower() != "csv" else "csv"
        self._ensure_auth()
        resp = self._do("POST",
                        f"{self.base_url}/api/connections/"
                        f"{int(connection_id)}/export/{fmt}", body, None,
                        max(self.timeout, 120.0))
        if resp.status_code >= 400:
            try:
                data = resp.json()
            except ValueError:
                data = {}
            raise SqlWebError(self._error_text(data, resp),
                              status=resp.status_code)
        if not resp.content:
            raise SqlWebError("Сервер SQL вернул пустой файл")
        return resp.content

    # ----------------------------------------------------------------- misc
    def logout(self) -> None:
        """Отозвать refresh-сессию (мягко; ошибки игнорируются)."""
        if not self._refresh:
            return
        try:
            self._request("POST", "/api/auth/logout",
                          json_body={"refresh_token": self._refresh},
                          retry_auth=False)
        except SqlWebError:
            pass


def get_client() -> SqlWebClient:
    """Клиент из настроек .env; SqlWebError, если режим не сконфигурирован."""
    if not SETTINGS.sqlweb_enabled:
        raise SqlWebError("Режим SQL выключен (SQLWEB_ENABLED=false)")
    return SqlWebClient(
        SETTINGS.sqlweb_base_url,
        SETTINGS.sqlweb_login,
        SETTINGS.sqlweb_password,
        timeout=SETTINGS.sqlweb_timeout,
        verify_ssl=SETTINGS.sqlweb_verify_ssl,
        ca_bundle=SETTINGS.sqlweb_ca_bundle,
    )
