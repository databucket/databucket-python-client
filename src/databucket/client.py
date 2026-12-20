from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any, TypeVar

import requests

from .bucket import Bucket
from .model import DatabucketError, Job, JobsRun, Project
from .rules import _value

#: The header selecting the version of the data API.
API_VERSION_HEADER = "Databucket-Api-Version"
_API_VERSION = "2"
_USER_AGENT = "databucket-python-client/2"
#: Sent by Databucket 4.3.0+ with the answers to a request with an API token: when the token expires.
TOKEN_EXPIRES_HEADER = "Databucket-Token-Expires"
#: A warning is given once when the API token expires within this time.
_EXPIRY_WARNING = timedelta(days=14)

T = TypeVar("T")

log = logging.getLogger("databucket")


class Databucket:
    """Client for one Databucket project, signed in as one user (typically a ROBOT account).

    ::

        databucket = Databucket(
            "https://databucket.example.com",
            username="tests-robot",
            password=os.environ["DATABUCKET_PASSWORD"],
            project="Acme Shop",
        )
        users = databucket.bucket("dev-users")
        user = users.reserve(Rules.where(Rule.property("$.status").eq("active"))).one()

    The client signs in on the first call and again when the token expires. One client can be shared by threads.
    All data calls use API version 2 (header ``Databucket-Api-Version: 2``). Each request is logged at DEBUG level
    by the logger ``databucket``.

    :param url: the address of Databucket, e.g. ``https://databucket.example.com`` or ``http://localhost:8080``
    :param username: sign in with a username and password (``POST /api/public/signin``), together with ``password``
    :param password: the password of ``username``
    :param sso_token: sign in with an access token of the identity provider (OAuth2 client credentials of a ROBOT
        account), exchanged for a Databucket token (``POST /api/public/sso/token-exchange``); called on every
        sign-in, so it can fetch a fresh token
    :param token: a Databucket token you already have (no sign-in; it is not renewed): an API token (``dbk_...``,
        Databucket 4.3.0+, made by an admin in Settings → Users → API tokens, valid up to a year) or a sign-in token
    :param project: the project by id or by name (needed only when the user has several projects)
    :param timeout: timeout of each request in seconds (default 30)
    :param session: your own ``requests.Session``, e.g. with a proxy or certificates
    :param on_token_expiring: called once when the API token expires within 14 days (default: a warning of the
        logger ``databucket``), so a new one is asked for in time
    """

    def __init__(
        self,
        url: str,
        *,
        username: str | None = None,
        password: str | None = None,
        sso_token: Callable[[], str] | None = None,
        token: str | None = None,
        project: int | str | None = None,
        timeout: float = 30.0,
        session: requests.Session | None = None,
        on_token_expiring: Callable[[datetime], None] | None = None,
    ) -> None:
        if not url or not url.strip():
            raise ValueError("The Databucket url is empty")
        self._base_url = url.rstrip("/")
        self._timeout = timeout
        self._session = session or requests.Session()
        self._project_id = project if isinstance(project, int) else None
        self._project_name = project if isinstance(project, str) else None
        self._current_token = token
        self._current_project: Project | None = None
        self._token_expires_at: datetime | None = None
        self._expiry_warned = False
        self._on_token_expiring = on_token_expiring or _warn_token_expiring
        self._lock = threading.Lock()
        # data rows are changed with PATCH (Databucket 3.26.0+); an older server answers 405, then PUT, from then on
        self._change_with_put = False

        self._sign_in_fn: Callable[[int | None], Any] | None = None
        if username is not None or password is not None:
            if not username or password is None:
                raise ValueError("Sign-in with a password needs both username and password")
            self._sign_in_fn = lambda project_id: self._sign_in_call(
                "/api/public/signin",
                {"username": username, "password": password, **_project(project_id)},
            )
        elif sso_token is not None:
            self._sign_in_fn = lambda project_id: self._sign_in_call(
                "/api/public/sso/token-exchange", {"token": sso_token(), **_project(project_id)}
            )
        if self._sign_in_fn is None and not self._current_token:
            raise ValueError("No credentials: give username and password, sso_token or token")

    def bucket(self, name: str) -> Bucket[Any]:
        """A bucket. For typed properties: ``users: Bucket[User] = databucket.bucket("dev-users")``."""
        return Bucket(self, name)

    def run_jobs(self, keyword: str, preview: bool = False) -> JobsRun:
        """Runs all the jobs with the keyword (Settings → Jobs), e.g. "DEV cleaning", one after another by id, as this
        user (ROBOT or higher, with access to the jobs' buckets). A failed job doesn't stop the others: check
        ``errors``. ``preview=True`` changes nothing; the count of each job is then the rows it would run on.
        Needs Databucket 3.23.0+. Raises :class:`DatabucketError` with status 404 when no job has the keyword (the
        message lists the keywords), 409 when the jobs of the keyword are running."""
        if not keyword or not keyword.strip():
            raise ValueError("The keyword is empty")
        path = "/api/task-schedules/run" + ("?preview=true" if preview else "")
        result = self._call("POST", path, {"keyword": keyword})
        jobs = [
            Job(
                id=job.get("id"),
                name=job.get("name"),
                task=job.get("task"),
                bucket=job.get("bucket"),
                status=job.get("status"),
                count=job.get("count"),
                message=job.get("message"),
            )
            for job in result.get("jobs") or []
        ]
        return JobsRun(
            keyword=result.get("keyword"),
            preview=bool(result.get("preview")),
            ok=int(result.get("ok") or 0),
            errors=int(result.get("errors") or 0),
            jobs=jobs,
        )

    def project(self) -> Project | None:
        """The project the client works in (signs in if not done yet); None when only a token was given."""
        self.token()
        return self._current_project

    def token_expires_at(self) -> datetime | None:
        """When the API token expires, as the server tells it (Databucket 4.3.0+, header ``Databucket-Token-Expires``);
        None before the first call and for a sign-in token."""
        return self._token_expires_at

    def token(self) -> str:
        """The current access token (signs in if needed)."""
        token = self._current_token
        if token:
            return token
        with self._lock:
            # another thread may have signed in meanwhile
            if self._current_token:
                return self._current_token
            return self._sign_in()

    # ------------------------------------------------------------------ sign-in

    def _sign_in(self) -> str:
        if self._sign_in_fn is None:
            raise DatabucketError(0, "No credentials: give username and password, sso_token or token")

        project_id = self._project_id
        response = self._sign_in_fn(project_id) or {}
        if project_id is None and not response.get("token") and isinstance(response.get("projects"), list):
            # the user has several projects: pick one by name
            project_id = self._pick_project(response["projects"])
            response = self._sign_in_fn(project_id) or {}
        signed_in = response.get("project")
        if (
            self._project_name is not None
            and project_id is None
            and signed_in
            and signed_in.get("name") != self._project_name
        ):
            raise DatabucketError(0, f"The user is not assigned to the project '{self._project_name}'")

        if not response.get("token") or response.get("changePassword"):
            reason = ": the user has to change the password first" if response.get("changePassword") else ""
            raise DatabucketError(0, f"Sign-in gave no token for a project{reason}", json.dumps(response))

        self._current_project = Project(int(signed_in["id"]), signed_in["name"]) if signed_in else None
        self._current_token = str(response["token"])
        project = self._current_project
        log.debug("Signed in to project %s (%s)", project.name if project else None, project.id if project else None)
        return self._current_token

    def _pick_project(self, projects: list[dict[str, Any]]) -> int:
        for p in projects:
            if p.get("name") == self._project_name:
                return int(p["id"])
        names = ", ".join(str(p.get("name")) for p in projects)
        if self._project_name is None:
            raise DatabucketError(0, f"The user has several projects, choose one with the 'project' option: [{names}]")
        raise DatabucketError(0, f"The user is not assigned to the project '{self._project_name}'; projects: [{names}]")

    def _sign_in_call(self, path: str, body: dict[str, Any]) -> Any:
        status, text = self._send("POST", path, {"Content-Type": "application/json"}, json.dumps(body))
        return self._handle("POST", path, status, text)

    # ------------------------------------------------------------------ HTTP

    def _call(self, method: str, path: str, body: Any = None, retry: bool = True) -> Any:
        """A call of the data API (version 2) with the token; signs in again once on 401."""
        token = self.token()
        headers = {"Authorization": f"Bearer {token}", API_VERSION_HEADER: _API_VERSION}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, default=_json_default)
        status, text = self._send(method, path, headers, data)

        if status == 401 and self._sign_in_fn is None:
            raise DatabucketError(
                401,
                "The token was refused: an API token expired or was revoked, or its user was disabled or left the"
                f" project ({method} {path.split('?')[0]})",
                text,
            )
        if status == 401 and retry and self._sign_in_fn is not None:
            # the token expired: sign in again once
            with self._lock:
                if self._current_token == token:
                    self._current_token = None
            return self._call(method, path, body, retry=False)
        return self._handle(method, path, status, text)

    def _change(self, path: str, body: Any) -> Any:
        """Changes data rows: PATCH, or PUT for a server before 3.26.0."""
        if not self._change_with_put:
            try:
                return self._call("PATCH", path, body)
            except DatabucketError as e:
                if e.status != 405:
                    raise
                self._change_with_put = True
        return self._call("PUT", path, body)

    def _send(self, method: str, path: str, headers: dict[str, str], data: str | None) -> tuple[int, str]:
        url = self._base_url + path
        start = time.monotonic()
        try:
            response = self._session.request(
                method,
                url,
                headers={"Accept": "application/json", "User-Agent": _USER_AGENT, **headers},
                data=data.encode("utf-8") if data is not None else None,
                timeout=self._timeout,
            )
        except requests.Timeout as e:
            raise DatabucketError(0, f"{method} {url} failed: timeout after {self._timeout} s") from e
        except requests.RequestException as e:
            raise DatabucketError(0, f"{method} {url} failed: {e}") from e
        log.debug("%s %s -> %s (%d ms)", method, url, response.status_code, (time.monotonic() - start) * 1000)
        self._read_token_expiry(response.headers.get(TOKEN_EXPIRES_HEADER))
        response.encoding = response.encoding or "utf-8"
        return response.status_code, response.text

    def _read_token_expiry(self, value: str | None) -> None:
        if not value:
            return
        try:
            expires_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        self._token_expires_at = expires_at
        if not self._expiry_warned and expires_at < datetime.now(timezone.utc) + _EXPIRY_WARNING:
            self._expiry_warned = True
            self._on_token_expiring(expires_at)

    def _handle(self, method: str, path: str, status: int, text: str) -> Any:
        parsed = _parse(text)
        if status >= 400:
            message = None
            if isinstance(parsed, dict):
                message = parsed.get("message") or parsed.get("error")
            if not message:
                message = text if text.strip() else "no response body"
            raise DatabucketError(status, f"{message} ({method} {path.split('?')[0]})", text)
        return parsed


def _project(project_id: int | None) -> dict[str, int]:
    return {} if project_id is None else {"projectId": project_id}


def _parse(text: str) -> Any:
    if not text or not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _json_default(value: Any) -> Any:
    if isinstance(value, date):
        return _value(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _warn_token_expiring(expires_at: datetime) -> None:
    log.warning(
        "The Databucket API token expires at %s: ask an admin of the project for a new one"
        " (Settings > Users > API tokens)",
        expires_at.isoformat(),
    )
