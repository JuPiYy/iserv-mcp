from __future__ import annotations

import threading
import time
from typing import Any

import pytest
import requests

import iserv_mcp.server as iserv_mcp_server
import iserv_mcp.messenger as iserv_messenger_rooms
import iserv_mcp.http as iserv_http
from iserv_mcp.server import IservMcpError


# ---------------------------------------------------------------------------
# issue #17: process-wide session cache (web login + Matrix token reused
# across tool calls, TTL, one-time re-authentication on HTTP 401)
# ---------------------------------------------------------------------------

class _CacheFakeResponse:
    def __init__(self, status: int = 200, json_data: Any = None, text: str = "") -> None:
        self.status_code = status
        self._json = json_data
        self.text = text
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)

    def json(self) -> Any:
        if self._json is None:
            raise ValueError("no json body")
        return self._json

    def close(self) -> None:
        pass

class _CacheFakeSession:
    """Minimal fake of requests.Session with a response queue."""

    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.cookies: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []
        self.closed = False
        self._queue: list[_CacheFakeResponse] = []

    def queue(self, response: _CacheFakeResponse) -> None:
        self._queue.append(response)

    def _next(self, method: str, url: str, **kwargs: Any) -> _CacheFakeResponse:
        self.requests.append({"method": method, "url": url, **kwargs})
        if self._queue:
            return self._queue.pop(0)
        return _CacheFakeResponse(200, json_data={})

    def get(self, url: str, **kwargs: Any) -> _CacheFakeResponse:
        return self._next("get", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> _CacheFakeResponse:
        return self._next("post", url, **kwargs)

    def close(self) -> None:
        self.closed = True

def _install_counting_backend(monkeypatch, sessions: list) -> dict[str, int]:
    """Env + login/authenticate/Session patches that count the setup calls.

    ``requests.Session()`` appends a new _CacheFakeSession to ``sessions``.
    """
    monkeypatch.setenv("ISERV_URL", "https://example.test")
    monkeypatch.setenv("ISERV_USERNAME", "user")
    monkeypatch.setenv("ISERV_PASSWORD", "pass")
    counters = {"login": 0, "authenticate": 0}

    def fake_login(*_args, **_kwargs):
        counters["login"] += 1

    def fake_authenticate(*_args, **_kwargs):
        counters["authenticate"] += 1
        return {
            "access_token": f"tok-{counters['authenticate']}",
            "user_id": "@user:server",
            "home_server": "server",
        }

    monkeypatch.setattr(iserv_mcp_server, "login", fake_login)
    monkeypatch.setattr(iserv_mcp_server, "authenticate_messenger", fake_authenticate)
    monkeypatch.setattr(
        iserv_mcp_server.requests,
        "Session",
        lambda: sessions.append(_CacheFakeSession()) or sessions[-1],
    )
    return counters

def test_session_cache_reuses_login_and_token_across_calls(monkeypatch) -> None:
    sessions: list[_CacheFakeSession] = []
    counters = _install_counting_backend(monkeypatch, sessions)

    with iserv_mcp_server.authenticated_session() as (_s1, auth1, _b1):
        assert auth1["access_token"] == "tok-1"
    with iserv_mcp_server.authenticated_session() as (_s2, auth2, _b2):
        assert auth2["access_token"] == "tok-1"

    assert counters == {"login": 1, "authenticate": 1}
    assert len(sessions) == 1  # one pooled session, reused
    assert not sessions[0].closed  # cached session stays open

def test_session_cache_shared_between_web_and_messenger_calls(monkeypatch) -> None:
    sessions: list[_CacheFakeSession] = []
    counters = _install_counting_backend(monkeypatch, sessions)

    with iserv_mcp_server.web_authenticated_session() as (_s, _base):
        pass
    assert counters == {"login": 1, "authenticate": 0}

    with iserv_mcp_server.authenticated_session() as (_s2, auth, _base2):
        assert auth["access_token"] == "tok-1"
    # the messenger call reused the cached web login, only the token is new
    assert counters == {"login": 1, "authenticate": 1}
    assert len(sessions) == 1

def test_session_cache_expires_after_ttl(monkeypatch) -> None:
    monkeypatch.setenv("ISERV_SESSION_CACHE_TTL", "0.05")
    sessions: list[_CacheFakeSession] = []
    counters = _install_counting_backend(monkeypatch, sessions)

    with iserv_mcp_server.authenticated_session():
        pass
    time.sleep(0.1)  # let the cached entry expire
    with iserv_mcp_server.authenticated_session():
        pass

    assert counters == {"login": 2, "authenticate": 2}
    assert len(sessions) == 2
    assert sessions[0].closed  # replaced entry is closed

def test_session_cache_disabled_with_ttl_zero(monkeypatch) -> None:
    monkeypatch.setenv("ISERV_SESSION_CACHE_TTL", "0")
    sessions: list[_CacheFakeSession] = []
    counters = _install_counting_backend(monkeypatch, sessions)

    with iserv_mcp_server.authenticated_session():
        pass
    with iserv_mcp_server.authenticated_session():
        pass

    # old behaviour: fresh session (and login) per call, closed afterwards
    assert counters == {"login": 2, "authenticate": 2}
    assert len(sessions) == 2
    assert all(session.closed for session in sessions)

def test_401_on_matrix_request_refreshes_token_once_and_retries(monkeypatch) -> None:
    sessions: list[_CacheFakeSession] = []
    counters = _install_counting_backend(monkeypatch, sessions)

    with iserv_mcp_server.authenticated_session() as (_s, _auth, _base):
        pass
    assert counters == {"login": 1, "authenticate": 1}

    session = sessions[0]
    session.queue(_CacheFakeResponse(401))
    session.queue(_CacheFakeResponse(200, json_data={"ok": True}))

    with iserv_mcp_server.authenticated_session() as (s, auth, _base):
        response = s.get(
            "https://example.test/_matrix/client/v3/sync",
            headers={"Authorization": "Bearer tok-1"},
        )
        assert response.status_code == 200
        # exactly one re-authentication, token-only (web login still valid)
        assert counters == {"login": 1, "authenticate": 2}
        assert auth["access_token"] == "tok-2"  # mutated in place
        retried = session.requests[-1]
        assert retried["headers"]["Authorization"] == "Bearer tok-2"

def test_401_on_web_request_triggers_full_relogin_once(monkeypatch) -> None:
    sessions: list[_CacheFakeSession] = []
    counters = _install_counting_backend(monkeypatch, sessions)

    with iserv_mcp_server.web_authenticated_session() as (_s, _base):
        pass
    assert counters == {"login": 1, "authenticate": 0}

    session = sessions[0]
    session.queue(_CacheFakeResponse(401))
    session.queue(_CacheFakeResponse(200, text="<html>ok</html>"))

    with iserv_mcp_server.web_authenticated_session() as (s, _base):
        response = s.get("https://example.test/iserv/exercise")
        assert response.status_code == 200
        assert counters == {"login": 2, "authenticate": 0}  # exactly one re-login

def test_failed_login_is_not_cached(monkeypatch) -> None:
    monkeypatch.setenv("ISERV_URL", "https://example.test")
    monkeypatch.setenv("ISERV_USERNAME", "user")
    monkeypatch.setenv("ISERV_PASSWORD", "wrong")
    calls = {"login": 0}

    def failing_login(*_args, **_kwargs):
        calls["login"] += 1
        raise RuntimeError("Anmeldung fehlgeschlagen.")

    monkeypatch.setattr(iserv_mcp_server, "login", failing_login)
    monkeypatch.setattr(
        iserv_mcp_server.requests, "Session", lambda: _CacheFakeSession()
    )

    for _ in range(2):
        with pytest.raises(IservMcpError) as excinfo:
            with iserv_mcp_server.authenticated_session():
                pass
        assert excinfo.value.code == "authentication_error"
    assert calls["login"] == 2  # every call retries the login, nothing cached

# ---------------------------------------------------------------------------
# Issue #24: Timeouts senken + Retry mit Backoff (iserv_http)
# ---------------------------------------------------------------------------

class _RetryResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)

    def json(self) -> dict:
        return self._payload

class _RetrySession:
    """Fake session: each call consumes one outcome (exception or response)."""

    def __init__(self, outcomes: list) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, str, dict]] = []
        self.headers: dict[str, str] = {}
        self._method = "GET"

    def _next(self, url: str, kwargs: dict):
        self.calls.append((self._method, url, kwargs))
        outcome = self.outcomes.pop(0) if self.outcomes else _RetryResponse(200)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def get(self, url: str, **kwargs: Any) -> _RetryResponse:
        self._method = "GET"
        return self._next(url, kwargs)

    def post(self, url: str, **kwargs: Any) -> _RetryResponse:
        self._method = "POST"
        return self._next(url, kwargs)

    def close(self) -> None:
        pass

def test_request_with_retry_retries_transient_errors_with_exponential_backoff(
    monkeypatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(iserv_http, "_sleep", sleeps.append)
    session = _RetrySession([
        requests.ConnectionError("kaputt"),
        requests.Timeout("zu langsam"),
        _RetryResponse(200, {"ok": True}),
    ])
    result = iserv_http.request_with_retry(session, "GET", "https://x.test/a")
    assert result.json() == {"ok": True}
    assert len(session.calls) == 3
    assert sleeps == [0.5, 1.0]  # exponentielles Backoff, Basis 0.5 s
    # Default-Timeout ist das (connect, read)-Tupel, nicht mehr ein Skalar
    for _, _, kwargs in session.calls:
        assert kwargs["timeout"] == (
            iserv_http.CONNECT_TIMEOUT,
            iserv_http.READ_TIMEOUT,
        )
        assert kwargs["timeout"] == (5.0, 15.0)

def test_request_with_retry_retries_5xx_but_never_4xx(monkeypatch) -> None:
    monkeypatch.setattr(iserv_http, "_sleep", lambda _s: None)
    session_5xx = _RetrySession([
        _RetryResponse(500),
        _RetryResponse(503),
        _RetryResponse(200, {"ok": 1}),
    ])
    result = iserv_http.request_with_retry(session_5xx, "GET", "https://x.test/")
    assert result.status_code == 200 and len(session_5xx.calls) == 3

    session_4xx = _RetrySession([_RetryResponse(401)])
    result = iserv_http.request_with_retry(session_4xx, "GET", "https://x.test/")
    # 4xx wird NICHT retried; die Response geht an den Caller (raise_for_status)
    assert result.status_code == 401 and len(session_4xx.calls) == 1

def test_request_with_retry_gives_up_after_attempts_and_reraises(monkeypatch) -> None:
    monkeypatch.setattr(iserv_http, "_sleep", lambda _s: None)
    session = _RetrySession([requests.ConnectionError("x")] * 5)
    with pytest.raises(requests.ConnectionError):
        iserv_http.request_with_retry(
            session, "GET", "https://x.test/", attempts=3, backoff=0
        )
    assert len(session.calls) == 3

def test_request_with_retry_shrinks_timeout_to_deadline_and_stops(
    monkeypatch,
) -> None:
    # gefaelschte Uhr: Request laeuft "langsam", Deadline begrenzt die Versuche
    times = iter([0.0, 0.0, 20.0, 20.0, 40.0, 40.0])
    monkeypatch.setattr(iserv_http, "_now", lambda: next(times))
    monkeypatch.setattr(iserv_http, "_sleep", lambda _s: None)
    session = _RetrySession([requests.Timeout("t")] * 5)
    with pytest.raises(requests.Timeout):
        iserv_http.request_with_retry(
            session,
            "GET",
            "https://x.test/",
            timeout=(5.0, 15.0),
            attempts=5,
            backoff=0.5,
            max_seconds=30.0,
        )
    timeouts = [kwargs["timeout"] for _, _, kwargs in session.calls]
    assert timeouts[0] == (5.0, 15.0)  # volle Deadline verfuegbar
    assert timeouts[1] == (5.0, 10.0)  # auf Rest-Deadline geschrumpft
    assert len(session.calls) == 2  # 3. Versuch entfaellt: Deadline erreicht

def test_run_parallel_preserves_order_and_bounds_workers(monkeypatch) -> None:
    monkeypatch.setattr(iserv_http, "MAX_WORKERS", 3)
    seen_threads: set[int] = set()
    lock = threading.Lock()

    def work(i: int) -> int:
        with lock:
            seen_threads.add(threading.get_ident())
        time.sleep(0.01)
        return i * 2

    result = iserv_http.run_parallel(work, range(10))
    assert result == [i * 2 for i in range(10)]
    assert 1 < len(seen_threads) <= 3  # parallel, aber begrenzt

def test_run_parallel_propagates_exceptions() -> None:
    def work(i: int) -> int:
        if i == 2:
            raise ValueError("kaputt")
        return i

    with pytest.raises(ValueError):
        iserv_http.run_parallel(work, range(5))

def test_matrix_get_goes_through_retry_layer_with_tuple_timeout(
    monkeypatch,
) -> None:
    monkeypatch.setattr(iserv_http, "_sleep", lambda _s: None)
    session = _RetrySession([
        requests.ConnectionError("flaky"),
        _RetryResponse(200, {"chunk": [1, 2]}),
    ])
    data = iserv_messenger_rooms.matrix_get(
        session,
        "https://matrix.test",
        {"access_token": "tok", "user_id": "@u:s"},
        "/_matrix/x",
        params={"a": "b"},
    )
    assert data == {"chunk": [1, 2]}
    assert len(session.calls) == 2  # 1 transienter Fehler wurde retried
    assert session.calls[0][2]["timeout"] == (5.0, 15.0)
    assert session.calls[0][2]["headers"]["Authorization"] == "Bearer tok"
    assert session.calls[0][2]["params"] == {"a": "b"}

class _LoginResponse:
    def __init__(self, text: str = "", url: str = "https://x.test/") -> None:
        self.text = text
        self.url = url
        self.status_code = 200

    def raise_for_status(self) -> None:
        pass

class _LoginSession:
    def __init__(self, *, fail_first_get: bool = False) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.headers: dict[str, str] = {}
        self.cookies: dict[str, str] = {"IServSAT": "x"}
        self._fail_first_get = fail_first_get
        self._get_count = 0

    def get(self, url: str, **kwargs: Any) -> _LoginResponse:
        self.calls.append(("GET", url, kwargs))
        self._get_count += 1
        if self._fail_first_get and self._get_count == 1:
            raise requests.ConnectionError("flaky")
        if url.endswith("/iserv/"):
            return _LoginResponse(
                '<meta http-equiv="refresh" content="0;url=/iserv/app/authentication/redirect?x=1">',
                url,
            )
        return _LoginResponse()

    def post(self, url: str, **kwargs: Any) -> _LoginResponse:
        self.calls.append(("POST", url, kwargs))
        return _LoginResponse()

    def close(self) -> None:
        pass

def test_login_uses_retry_layer_and_tuple_timeouts(monkeypatch) -> None:
    monkeypatch.setattr(iserv_http, "_sleep", lambda _s: None)
    session = _LoginSession(fail_first_get=True)
    iserv_messenger_rooms.login(session, "https://x.test", "u", "p")
    gets = [c for c in session.calls if c[0] == "GET"]
    posts = [c for c in session.calls if c[0] == "POST"]
    assert len(gets) == 4 and len(posts) == 1  # erstes GET wurde einmal retried
    for _, _, kwargs in session.calls:
        assert kwargs["timeout"] == (iserv_http.CONNECT_TIMEOUT, iserv_http.READ_TIMEOUT)
        assert kwargs["timeout"] == (5.0, 15.0)  # statt bisher timeout=20
