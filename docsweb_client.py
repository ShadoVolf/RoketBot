"""HTTP-клиент REST API сервера Documentation_Editor (режим документации).

Сервер: https://github.com/ShadoVolf/Documentation_Editor — FastAPI
+ SQLAlchemy (MySQL) + cookie-сеансы. Авторизация:

  POST /api/auth/login {Login, Password} -> cookie ``de_session`` (HttpOnly,
  SameSite=Strict); ответ {user: {ID, Login, Name, Role}};
  POST /api/auth/logout — удалить сеанс;
  GET  /api/auth/me — требуется ли вход и кто вошёл.

Запросы, изменяющие данные (POST/PUT/DELETE), сервер принимает только с
заголовком ``X-Requested-With: XMLHttpRequest`` — клиент ставит его на все
запросы. Ошибки приходят в формате FastAPI ``{"detail": "текст"}`` —
клиент бросает DocsWebError с понятным текстом для чата.

Важно: экспорт и GET-запросы тоже идут с заголовком X-Requested-With —
middleware сервера проверяет его только для MUTATING_METHODS, лишний
заголовок на GET безвреден.

Все методы (кроме login/me/health) требуют cookie-сеанс; первый же вызов
сам выполнит вход (ленивая авторизация). Сеанс живёт auth_session_hours
на сервере (по умолчанию 12 ч); при ответе 401 клиент молча входит заново.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

import requests

from config import SETTINGS

log = logging.getLogger(__name__)

# Экспорт документации может собираться дольше обычного вызова — для
# export таймаут увеличивается до этого минимума (сек)
EXPORT_MIN_TIMEOUT = 120.0


class DocsWebError(RuntimeError):
    """Ошибка REST API Documentation_Editor (текст готов для показа в чат)."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class DocsWebClient:
    """Минимальный клиент REST API Documentation_Editor (requests)."""

    def __init__(self, base_url: str, login: str, password: str,
                 timeout: Optional[float] = None,
                 verify_ssl: Optional[bool] = None,
                 ca_bundle: Optional[str] = None) -> None:
        base = (base_url or "").strip().rstrip("/")
        if not base.lower().startswith(("http://", "https://")):
            raise DocsWebError(
                "DOCSWEB_BASE_URL должен начинаться с http:// или https://")
        if not login or not password:
            raise DocsWebError(
                "Не задана сервисная учётка Documentation_Editor "
                "(DOCSWEB_LOGIN / DOCSWEB_PASSWORD в .env)")
        self.base_url = base
        self.login = login
        self.password = password
        self.timeout = float(timeout or SETTINGS.docsweb_timeout or 30.0)
        verify = ca_bundle if ca_bundle else (
            SETTINGS.docsweb_verify_ssl if verify_ssl is None else verify_ssl)
        self.session = requests.Session()
        self.session.verify = verify
        self.user: dict = {}          # {ID, Login, Name, Role}
        self._authorised = False

    # ----------------------------------------------------------------- auth
    def _do(self, method: str, path: str, *, json_body=None,
            params: Optional[dict] = None,
            timeout: Optional[float] = None) -> requests.Response:
        url = f"{self.base_url}{path}"
        try:
            return self.session.request(
                method, url, json=json_body, params=params,
                headers={"X-Requested-With": "XMLHttpRequest"},
                timeout=timeout or self.timeout)
        except requests.RequestException as e:
            raise DocsWebError(
                f"Сервер документации недоступен ({self.base_url}): {e}") from e

    def _login(self) -> None:
        """Вход сервисной учёткой; cookie de_session ставится в session."""
        resp = self._do("POST", "/api/auth/login",
                        json_body={"Login": self.login,
                                   "Password": self.password})
        data = self._parse_json(resp, "auth/login")
        if resp.status_code != 200:
            raise DocsWebError(
                f"Вход сервисной учётки не прошёл: "
                f"{self._error_text(data, resp)}",
                status=resp.status_code)
        user = data.get("user") or {}
        self.user = dict(user)
        self._authorised = True
        log.info("Documentation_Editor: вошли как %s (роль %s)",
                 user.get("Login", self.login), user.get("Role", "?"))

    def _logout(self) -> None:
        """Выход (мягко; ошибки игнорируются)."""
        if not self._authorised:
            return
        try:
            self._do("POST", "/api/auth/logout")
        except DocsWebError:
            pass
        self._authorised = False
        self.user = {}

    def _ensure_auth(self) -> None:
        if not self._authorised:
            self._login()

    # ----------------------------------------------------------------- core
    @staticmethod
    def _parse_json(resp: requests.Response, what: str) -> Any:
        try:
            return resp.json()
        except ValueError as e:
            raise DocsWebError(
                f"{what}: сервер вернул не JSON (HTTP {resp.status_code})") \
                from e

    @staticmethod
    def _error_text(data: Any, resp: requests.Response) -> str:
        """Текст ошибки из FastAPI {"detail": ...} (detail может быть списком
        ошибок валидации pydantic — тогда берём msg первого)."""
        if isinstance(data, dict):
            detail = data.get("detail")
            if isinstance(detail, list) and detail:
                first = detail[0]
                if isinstance(first, dict) and first.get("msg"):
                    return f"{first.get('msg')} (loc: {first.get('loc')})"
            if detail is not None:
                return str(detail)
            if data.get("error"):
                return str(data["error"])
        if data is not None:
            return str(data)
        return f"HTTP {resp.status_code}"

    def _request(self, method: str, path: str, *, json_body=None,
                 params: Optional[dict] = None,
                 timeout: Optional[float] = None,
                 retry_auth: bool = True) -> Any:
        """Запрос с cookie-сеансом; при 401 — повторный вход и повтор."""
        self._ensure_auth()
        resp = self._do(method, path, json_body=json_body, params=params,
                        timeout=timeout)
        if resp.status_code == 401 and retry_auth:
            # сеанс истёк на сервере (auth_session_hours): тихий повторный вход
            log.info("Documentation_Editor: сеанс истёк — повторный вход")
            self._authorised = False
            self._login()
            resp = self._do(method, path, json_body=json_body, params=params,
                            timeout=timeout)
        data = self._parse_json(resp, path)
        if resp.status_code >= 400:
            raise DocsWebError(self._error_text(data, resp),
                               status=resp.status_code)
        return data

    def _get(self, path: str, **params: Any) -> Any:
        clean = {k: v for k, v in params.items() if v is not None}
        return self._request("GET", path, params=clean or None)

    def _post(self, path: str, json_body: dict) -> Any:
        return self._request("POST", path, json_body=json_body)

    def _put(self, path: str, json_body: dict) -> Any:
        return self._request("PUT", path, json_body=json_body)

    def _delete(self, path: str) -> Any:
        return self._request("DELETE", path)

    # ------------------------------------------------------------- service
    def health(self) -> dict:
        """Статус сервера: GET /api/health (без авторизации)."""
        try:
            resp = self.session.get(f"{self.base_url}/api/health",
                                    timeout=self.timeout)
        except requests.RequestException as e:
            raise DocsWebError(
                f"Сервер документации недоступен ({self.base_url}): {e}") \
                from e
        data = self._parse_json(resp, "api/health")
        if resp.status_code >= 400:
            raise DocsWebError(self._error_text(data, resp),
                               status=resp.status_code)
        return data

    def me(self) -> dict:
        """Кто вошёл и требуется ли вход: GET /api/auth/me."""
        return self._request("GET", "/api/auth/me")

    # ------------------------------------------------------------ программы
    def programs(self) -> list[dict]:
        """Список программ (GET /api/programs): ID, Name, File, Note,
        DocCount, ChangeCount."""
        data = self._get("/api/programs")
        return data if isinstance(data, list) else []

    def program(self, program_id: int) -> dict:
        """Карточка программы (GET /api/programs/{id})."""
        return self._get(f"/api/programs/{int(program_id)}")

    # ---------------------------------------------------------------- статьи
    def docs(self, program_id: Optional[int] = None,
             kind: Optional[str] = None,
             q: Optional[str] = None) -> list[dict]:
        """Статьи для дерева (GET /api/docs): ID, ProgramID, Kind, Section,
        Title, Slug, SortOrder, UpdatedAt."""
        data = self._get("/api/docs", program_id=program_id, kind=kind, q=q)
        return (data or {}).get("docs") if isinstance(data, dict) else []

    def doc(self, doc_id: int) -> dict:
        """Карточка статьи (GET /api/docs/{id}): статья + Images + Revision
        + Source."""
        return self._get(f"/api/docs/{int(doc_id)}")

    def search(self, q: str, program_id: Optional[int] = None,
               kind: Optional[str] = None, limit: int = 30) -> list[dict]:
        """Полнотекстовый поиск (GET /api/search): ID, Title, Section,
        Snippet, Score."""
        data = self._get("/api/search", q=q, program_id=program_id,
                         kind=kind, limit=limit)
        return (data or {}).get("results") if isinstance(data, dict) else []

    def create_doc(self, *, program_id: int = 0, kind: str = "user",
                   section: str = "Общее", title: str = "", slug: str = "",
                   content: str = "", sort_order: int = 0) -> dict:
        """Создание статьи (POST /api/docs). Первая ревизия создаётся
        вместе со статьёй."""
        return self._post("/api/docs", {
            "ProgramID": program_id, "Kind": kind, "Section": section,
            "Title": title, "Slug": slug, "Content": content,
            "SortOrder": sort_order})

    def update_doc(self, doc_id: int, *, kind: str, section: str,
                   title: str, content: str, sort_order: int = 0,
                   program_id: Optional[int] = None,
                   base_rev_id: Optional[int] = None) -> dict:
        """Сохранение статьи с проверкой исходной ревизии (PUT /api/docs/{id}).

        base_rev_id — ID текущей ревизии из карточки статьи; если статья
        успела измениться, сервер ответит 409 (конфликт ревизии).
        """
        body: dict[str, Any] = {
            "Kind": kind, "Section": section, "Title": title,
            "Content": content, "SortOrder": sort_order,
        }
        if program_id is not None:
            body["ProgramID"] = program_id
        if base_rev_id is not None:
            body["BaseRevID"] = base_rev_id
        return self._put(f"/api/docs/{int(doc_id)}", body)

    def delete_doc(self, doc_id: int) -> dict:
        """Удаление статьи; изображения и ревизии удаляются каскадом."""
        return self._delete(f"/api/docs/{int(doc_id)}")

    # --------------------------------------------------------------- ревизии
    def revisions(self, doc_id: int) -> list[dict]:
        """Список ревизий статьи, свежие сверху (GET /api/docs/{id}/revisions)."""
        data = self._get(f"/api/docs/{int(doc_id)}/revisions")
        return (data or {}).get("revisions") if isinstance(data, dict) else []

    def revision(self, rev_id: int) -> dict:
        """Текст ревизии (GET /api/revisions/{id})."""
        return self._get(f"/api/revisions/{int(rev_id)}")

    def restore_revision(self, rev_id: int) -> dict:
        """Восстановление старой версии (POST /api/revisions/{id}/restore)."""
        return self._post(f"/api/revisions/{int(rev_id)}/restore", {})

    # ---------------------------------------------------------------- история
    def history(self, program_id: int) -> list[dict]:
        """Записи истории программы от новых к старым (GET
        /api/programs/{id}/changes): ID, Text, Date, CanEdit."""
        data = self._get(f"/api/programs/{int(program_id)}/changes")
        return (data or {}).get("changes") if isinstance(data, dict) else []

    def add_history(self, program_id: int, text: str) -> dict:
        """Добавление записи в историю вручную (POST
        /api/programs/{id}/changes); дата — текущее время сервера."""
        return self._post(f"/api/programs/{int(program_id)}/changes",
                          {"Text": text})

    # ---------------------------------------------------------------- экспорт
    def export_doc(self, doc_id: int, fmt: str = "docx") -> bytes:
        """Экспорт статьи (GET /api/docs/{id}/export/{fmt}) -> bytes.

        fmt: docx | pdf | html (html — архив ZIP статического сайта).
        """
        fmt = self._norm_fmt(fmt)
        return self._export(
            f"/api/docs/{int(doc_id)}/export/{fmt}", fmt)

    def export_program(self, program_id: int, fmt: str = "docx",
                       kind: Optional[str] = None) -> bytes:
        """Экспорт документации программы (GET /api/programs/{id}/export/{fmt})."""
        fmt = self._norm_fmt(fmt)
        params = {"kind": kind} if kind else None
        return self._export(
            f"/api/programs/{int(program_id)}/export/{fmt}", fmt,
            params=params)

    @staticmethod
    def _norm_fmt(fmt: str) -> str:
        low = (fmt or "").strip().lower()
        if low in ("word", "docx", "doc"):
            return "docx"
        if low in ("html", "zip", "site", "сайт"):
            return "html"
        if low in ("pdf",):
            return "pdf"
        return low or "docx"

    def _export(self, path: str, fmt: str,
                params: Optional[dict] = None) -> bytes:
        self._ensure_auth()
        resp = self._do("GET", path, params=params,
                        timeout=max(self.timeout, EXPORT_MIN_TIMEOUT))
        if resp.status_code == 401:
            self._authorised = False
            self._login()
            resp = self._do("GET", path, params=params,
                            timeout=max(self.timeout, EXPORT_MIN_TIMEOUT))
        if resp.status_code >= 400:
            try:
                data = resp.json()
            except ValueError:
                data = {}
            raise DocsWebError(self._error_text(data, resp),
                               status=resp.status_code)
        if not resp.content:
            raise DocsWebError("Сервер документации вернул пустой файл")
        return resp.content

    # ----------------------------------------------------------------- misc
    def logout(self) -> None:
        """Завершить сеанс сервисной учётки (мягко, ошибки игнорируются)."""
        self._logout()


def get_client() -> DocsWebClient:
    """Клиент из настроек .env; DocsWebError, если режим не сконфигурирован."""
    if not SETTINGS.docsweb_enabled:
        raise DocsWebError("Режим документации выключен (DOCSWEB_ENABLED=false)")
    return DocsWebClient(
        SETTINGS.docsweb_base_url,
        SETTINGS.docsweb_login,
        SETTINGS.docsweb_password,
        timeout=SETTINGS.docsweb_timeout,
        verify_ssl=SETTINGS.docsweb_verify_ssl,
        ca_bundle=SETTINGS.docsweb_ca_bundle,
    )
