"""Read-only iServ MCP server with Streamable HTTP transport.

Language policy (binding; also documented in README.md and
API_DOCUMENTATION.md):

- Tool descriptions (the docstrings below), the FastMCP server
  ``instructions`` and this module docstring are in **English**, because
  MCP clients are international.
- Runtime error messages (``error.message``) are in **German**; the
  machine-readable ``error.code`` is language-neutral. Errors are always
  returned as a structured ``{"error": {"code": ..., "message": ...}}``
  object.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Iterator
from urllib.parse import quote, urlparse

import anyio
import requests
from cryptography import x509

import iserv_http
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import BlobResourceContents, EmbeddedResource, TextContent

from iserv_messenger_rooms import (
    DEFAULT_MESSAGE_WINDOW_HOURS,
    authenticate_messenger,
    get_last_messages,
    get_unread_count,
    get_unread_messages,
    list_room_details,
    list_rooms_by_id,
    login,
    matrix_headers,
    normalize_host,
    parse_iso8601,
)
from iserv_homework import (
    DEFAULT_HOMEWORK_LIMIT,
    STATUS_LABELS,
    get_homework,
)


MAX_MEDIA_BYTES = 10 * 1024 * 1024

# Media downloads may take longer per read than API calls (up to 10 MiB,
# streamed in 64 KiB chunks); the connect timeout and the retry/backoff
# behaviour come from iserv_http (issue #24).
MEDIA_READ_TIMEOUT = float(os.environ.get("ISERV_MEDIA_READ_TIMEOUT", "30").strip() or 30)


class IservMcpError(RuntimeError):
    """Safe, structured error returned by an MCP tool."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self)}


def _error(error: IservMcpError) -> dict[str, Any]:
    return {"error": error.as_dict()}


def _valid_bearer_token(authorization: str, configured_token: str) -> bool:
    scheme, separator, supplied_token = authorization.partition(" ")
    return bool(
        configured_token
        and separator
        and scheme.casefold() == "bearer"
        and supplied_token
        and hmac.compare_digest(supplied_token, configured_token)
    )


class BearerTokenMiddleware:
    """Protect the Streamable HTTP endpoint with a static bearer token."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        if not _valid_bearer_token(headers.get("authorization", ""), self.token):
            body = b'{"error":"Unauthorized"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", b"Bearer"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def _required_environment(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise IservMcpError(
            f"{name} muss als Umgebungsvariable gesetzt sein.",
            code=f"missing_{name.lower()}",
        )
    return value


def _environment_list(name: str) -> list[str]:
    return [item.strip() for item in os.environ.get(name, "").split(",") if item.strip()]


class _SseTeardownNoiseFilter(logging.Filter):
    """Filtert das erwartete Teardown-Rauschen des mcp-SDK heraus.

    Beendet ein Client die MCP-Session (DELETE /mcp bzw. Verbindungsabbruch),
    waehrend noch ein GET-SSE-Stream offen ist, loggt das mcp-SDK in
    ``standalone_sse_writer`` ein ``anyio.ClosedResourceError`` als ERROR mit
    Traceback. Das ist harmloses, erwartetes Verhalten beim Session-Ende
    (siehe Issue #35), kein Serverfehler.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "mcp.server.streamable_http":
            return True
        exc = record.exc_info[1] if record.exc_info else None
        return not isinstance(exc, anyio.ClosedResourceError)


def _transport_security_settings() -> TransportSecuritySettings:
    enabled = os.environ.get("MCP_DNS_REBIND_PROTECTION", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    allowed_hosts = _environment_list("MCP_ALLOWED_HOSTS")
    allowed_origins = _environment_list("MCP_ALLOWED_ORIGINS")
    public_url = os.environ.get("MCP_PUBLIC_URL", "").strip()
    if public_url:
        parsed = urlparse(public_url)
        if not parsed.scheme or not parsed.hostname:
            raise RuntimeError("MCP_PUBLIC_URL muss eine vollständige URL sein.")
        public_host = parsed.netloc
        if public_host not in allowed_hosts:
            allowed_hosts.append(public_host)
        public_origin = f"{parsed.scheme}://{parsed.netloc}"
        if public_origin not in allowed_origins:
            allowed_origins.append(public_origin)
    if enabled and not allowed_hosts:
        host = os.environ.get("MCP_HOST", "127.0.0.1")
        if host in {"0.0.0.0", "::", ""}:
            # Wildcard-Bindung (z. B. Docker mit MCP_HOST=0.0.0.0): das Muster
            # "0.0.0.0:*" matcht keinen echten Host-Header eines Clients und
            # wuerde jede Anfrage mit 421 ablehnen. Stattdessen lokale
            # Standardnamen erlauben; Dienstnamen im Container-Netzwerk
            # konfiguriert man ueber MCP_ALLOWED_HOSTS.
            allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
            if not allowed_origins:
                allowed_origins = [
                    "http://127.0.0.1:*",
                    "https://127.0.0.1:*",
                    "http://localhost:*",
                    "https://localhost:*",
                    "http://[::1]:*",
                    "https://[::1]:*",
                ]
        else:
            allowed_hosts = [f"{host}:*"]
            if host == "127.0.0.1":
                allowed_hosts.append("localhost:*")
            if not allowed_origins:
                allowed_origins = [
                    f"http://{host}:*",
                    f"https://{host}:*",
                ]
                if host == "127.0.0.1":
                    allowed_origins.extend(
                        ["http://localhost:*", "https://localhost:*"]
                    )
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=enabled,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


# ---------------------------------------------------------------------------
# Session cache (issue #17): one requests.Session (connection pooling) plus
# web-login cookies and the Matrix access token are reused across tool calls
# for ISERV_SESSION_CACHE_TTL seconds (default 30 min). On HTTP 401 the
# session is re-authenticated exactly once and the request retried once.
# ---------------------------------------------------------------------------

DEFAULT_SESSION_CACHE_TTL_SECONDS = 1800.0

_session_cache_lock = threading.Lock()
_session_cache_entry: "_SessionState | None" = None


def _session_cache_ttl() -> float:
    """TTL of the session cache in seconds; <= 0 disables the cache."""
    raw = os.environ.get("ISERV_SESSION_CACHE_TTL", "").strip()
    if not raw:
        return DEFAULT_SESSION_CACHE_TTL_SECONDS
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_SESSION_CACHE_TTL_SECONDS


class _SessionState:
    """One cached upstream session: web cookies + optional Matrix token."""

    __slots__ = (
        "base_url",
        "username",
        "password",
        "session",
        "auth",
        "created",
        "expires",
        "cached",
    )

    def __init__(
        self,
        *,
        base_url: str,
        username: str,
        password: str,
        session: requests.Session,
        auth: dict[str, str] | None,
        ttl: float,
    ) -> None:
        self.base_url = base_url
        self.username = username
        self.password = password
        self.session = session
        self.auth = auth
        now = time.monotonic()
        self.created = now
        self.expires = now + ttl if ttl > 0 else 0.0
        self.cached = ttl > 0

    def matches(self, base_url: str, username: str, password: str) -> bool:
        return (
            self.base_url == base_url
            and self.username == username
            and self.password == password
        )

    def is_valid(self, now: float) -> bool:
        return self.cached and now < self.expires

    def touch(self, ttl: float) -> None:
        self.expires = time.monotonic() + ttl if ttl > 0 else 0.0

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass


def reset_session_cache() -> None:
    """Drop the cached session (used by tests and on demand)."""
    global _session_cache_entry
    with _session_cache_lock:
        entry = _session_cache_entry
        _session_cache_entry = None
    if entry is not None:
        entry.close()


def _store_matrix_auth(state: _SessionState, auth: dict[str, str]) -> None:
    """Update the Matrix token IN PLACE so callers holding ``state.auth``
    (e.g. via ``matrix_headers(auth)``) automatically use the fresh token."""
    if state.auth is None:
        state.auth = {}
    state.auth.clear()
    state.auth.update(auth)


def _get_session_state(
    base_url: str, username: str, password: str, *, need_matrix: bool
) -> _SessionState:
    """Return a (possibly cached) authenticated session state.

    The web login handshake and the Matrix token are performed only when no
    valid cached entry exists; a cached web-only entry is upgraded with a
    Matrix token on demand. ``login``/``authenticate_messenger``/
    ``requests.Session`` are resolved via the module globals at call time so
    tests can monkeypatch them.
    """
    global _session_cache_entry
    ttl = _session_cache_ttl()
    with _session_cache_lock:
        now = time.monotonic()
        entry = _session_cache_entry
        if (
            entry is not None
            and entry.matches(base_url, username, password)
            and entry.is_valid(now)
        ):
            if not need_matrix or entry.auth is not None:
                return entry
            # web-only entry: keep the web login, fetch only the token
            auth = authenticate_messenger(entry.session, base_url)
            _store_matrix_auth(entry, auth)
            entry.touch(ttl)
            return entry
        session = requests.Session()
        try:
            session.headers.update({"User-Agent": "iServMcpServer/1.0"})
            login(session, base_url, username, password)
            auth = authenticate_messenger(session, base_url) if need_matrix else None
        except BaseException:
            try:
                session.close()
            except Exception:
                pass
            raise
        state = _SessionState(
            base_url=base_url,
            username=username,
            password=password,
            session=session,
            auth=dict(auth) if auth is not None else None,
            ttl=ttl,
        )
        if ttl > 0:
            old = _session_cache_entry
            _session_cache_entry = state
            if old is not None and old is not state:
                old.close()
        return state


def _reauthenticate(state: _SessionState, *, had_authorization: bool) -> None:
    """Re-authenticate once after an HTTP 401 (web login and/or Matrix token).

    Runs on the raw session (not the proxy) so it cannot recurse; takes the
    cache lock only when no other setup holds it.
    """
    with _session_cache_lock:
        ttl = _session_cache_ttl()
        refreshed = False
        if had_authorization and state.auth is not None:
            # Matrix token rejected: the web session may still be valid, so
            # try to refresh only the token first (single upstream request).
            try:
                auth = authenticate_messenger(state.session, state.base_url)
            except requests.RequestException:
                auth = None
            if auth is not None:
                _store_matrix_auth(state, auth)
                refreshed = True
        if not refreshed:
            login(state.session, state.base_url, state.username, state.password)
            if state.auth is not None or had_authorization:
                auth = authenticate_messenger(state.session, state.base_url)
                _store_matrix_auth(state, auth)
        state.touch(ttl)


class _ReauthSession:
    """Proxy around the cached ``requests.Session``.

    Delegates everything to the underlying session, but intercepts ``get`` /
    ``post``: on HTTP 401 the session is re-authenticated exactly once and the
    request is retried once with the fresh credentials (a new Bearer token is
    written into the request headers; cookies live in the session jar).
    """

    def __init__(self, state: _SessionState) -> None:
        self._state = state

    def __getattr__(self, name: str) -> Any:
        return getattr(self._state.session, name)

    def get(self, url: str, **kwargs: Any) -> Any:
        return self._request("get", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> Any:
        return self._request("post", url, **kwargs)

    def _send(self, method: str, url: str, **kwargs: Any) -> Any:
        # Contract B: every leg (initial attempt AND the single replay after
        # re-auth) runs through the iserv_http transport, so transport
        # retries/timeouts bound each leg; the 401 handling stays in
        # _request (re-auth exactly once, then exactly one replay).
        return iserv_http.request_with_retry(self._state.session, method, url, **kwargs)

    def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        response = self._send(method, url, **kwargs)
        if getattr(response, "status_code", None) == 401:
            headers = kwargs.get("headers")
            had_authorization = isinstance(headers, dict) and "Authorization" in headers
            _reauthenticate(self._state, had_authorization=had_authorization)
            if had_authorization and self._state.auth:
                headers = dict(headers)
                headers["Authorization"] = f"Bearer {self._state.auth['access_token']}"
                kwargs["headers"] = headers
            response = self._send(method, url, **kwargs)
        return response


@contextmanager
def authenticated_session() -> Iterator[tuple[requests.Session, dict[str, str], str]]:
    try:
        base_url = normalize_host(_required_environment("ISERV_URL"))
        username = _required_environment("ISERV_USERNAME")
        password = _required_environment("ISERV_PASSWORD")
        state = _get_session_state(base_url, username, password, need_matrix=True)
        session: requests.Session = _ReauthSession(state)
        try:
            yield session, state.auth, base_url
        finally:
            if not state.cached:
                state.close()
    except IservMcpError:
        raise
    except ValueError as error:
        raise IservMcpError(
            "ISERV_URL ist ungültig.", code="invalid_iserv_url"
        ) from error
    except RuntimeError as error:
        raise IservMcpError(
            "Die iServ-Anmeldung ist fehlgeschlagen.", code="authentication_error"
        ) from error
    except requests.RequestException as error:
        raise IservMcpError(
            "Die iServ-Anfrage ist fehlgeschlagen.", code="upstream_error"
        ) from error


@contextmanager
def web_authenticated_session() -> Iterator[tuple[requests.Session, str]]:
    """Web-only authenticated session (login, no Matrix token).

    Used by tools that only need the iServ web session cookies
    (IServSession/IServSAT/IServSATId), e.g. the exercise module, so they
    keep working even when the Matrix messenger endpoint is unavailable.

    The web login is cached per process together with the Matrix token (see
    ``_get_session_state``), so consecutive tool calls within the TTL do not
    repeat the login handshake.

    Only errors of the setup (env, URL, login) are mapped here; a
    ValueError raised by the caller inside the ``with`` block (e.g. an
    unknown homework tag) propagates unchanged so the tool can map it to
    its own error code.
    """
    try:
        base_url = normalize_host(_required_environment("ISERV_URL"))
    except ValueError as error:
        raise IservMcpError(
            "ISERV_URL ist ungültig.", code="invalid_iserv_url"
        ) from error
    username = _required_environment("ISERV_USERNAME")
    password = _required_environment("ISERV_PASSWORD")
    try:
        state = _get_session_state(base_url, username, password, need_matrix=False)
    except RuntimeError as error:
        raise IservMcpError(
            "Die iServ-Anmeldung ist fehlgeschlagen.", code="authentication_error"
        ) from error
    except requests.RequestException as error:
        raise IservMcpError(
            "Die iServ-Anfrage ist fehlgeschlagen.", code="upstream_error"
        ) from error
    session: requests.Session = _ReauthSession(state)
    try:
        yield session, base_url
    except requests.RequestException as error:
        raise IservMcpError(
            "Die iServ-Anfrage ist fehlgeschlagen.", code="upstream_error"
        ) from error
    finally:
        if not state.cached:
            state.close()


def _validate_range(since: str | None, until: str | None) -> None:
    try:
        since_value = parse_iso8601(since, "since") if since else None
        until_value = parse_iso8601(until, "until") if until else None
    except ValueError as error:
        raise IservMcpError(str(error), code="invalid_timestamp") from error
    if since_value is not None and until_value is not None and since_value >= until_value:
        raise IservMcpError(
            "'since' muss vor 'until' liegen.", code="invalid_timestamp_range"
        )


def _validate_window_hours(window_hours: Any) -> float:
    if isinstance(window_hours, bool) or not isinstance(window_hours, (int, float)):
        raise IservMcpError(
            "'window_hours' muss eine Zahl größer oder gleich 0 sein.",
            code="invalid_window_hours",
        )
    if window_hours < 0:
        raise IservMcpError(
            "'window_hours' darf nicht negativ sein.",
            code="invalid_window_hours",
        )
    return float(window_hours)


def _filename_from_disposition(value: str | None) -> str | None:
    if not value:
        return None
    match = re.search(
        r"filename\*?=(?:UTF-8'')?\"?([^\";]+)\"?", value, re.IGNORECASE
    )
    return match.group(1).strip() if match else None


def _download_media_content(
    session: requests.Session,
    auth: dict[str, str],
    base_url: str,
    mxc: str,
    *,
    max_bytes: int,
) -> tuple[bytes, str | None, str | None]:
    parsed = urlparse(mxc)
    if parsed.scheme != "mxc" or not parsed.netloc or not parsed.path.strip("/"):
        raise IservMcpError("mxc muss eine mxc://-URL sein.", code="invalid_mxc")
    media_id = parsed.path.strip("/")
    if "/" in media_id or parsed.netloc != parsed.netloc.strip():
        raise IservMcpError("mxc muss eine mxc://-URL sein.", code="invalid_mxc")
    endpoint = (
        f"{base_url}/_matrix/media/v3/download/"
        f"{quote(parsed.netloc, safe='')}/{quote(media_id, safe='')}"
    )
    response = iserv_http.get(
        session,
        endpoint,
        headers=matrix_headers(auth),
        stream=True,
        timeout=(iserv_http.CONNECT_TIMEOUT, MEDIA_READ_TIMEOUT),
    )
    try:
        response.raise_for_status()
        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise IservMcpError(
                f"Medium überschreitet das Limit von {max_bytes} Bytes.",
                code="media_too_large",
            )
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise IservMcpError(
                    f"Medium überschreitet das Limit von {max_bytes} Bytes.",
                    code="media_too_large",
                )
            chunks.append(chunk)
        return (
            b"".join(chunks),
            response.headers.get("Content-Type"),
            _filename_from_disposition(response.headers.get("Content-Disposition")),
        )
    finally:
        response.close()


mcp = FastMCP(
    "iServ Read-only",
    host=os.environ.get("MCP_HOST", "127.0.0.1"),
    port=int(os.environ.get("MCP_PORT", "8000")),
    streamable_http_path=os.environ.get("MCP_PATH", "/mcp"),
    transport_security=_transport_security_settings(),
    instructions=(
        "Read-only MCP tools for the iServ Messenger. No write operations are "
        "implemented; passwords, cookies and Matrix access tokens are never "
        "returned in tool results. "
        "Recommended call flow: "
        "1) call context FIRST for the server's local date, time, "
        "timezone and the unread-message status (situational awareness); "
        "2) call list_rooms to get the stable room_id values of all "
        "joined rooms; "
        "3) call messages with those room_ids (optional since/until "
        "ISO-8601 time filters; without them only the last 24 hours are "
        "returned, configurable via window_hours) for room history, or "
        "unread_messages for unread messages only. "
        "Optionally call download_media with an mxc:// URL from a "
        "message's media field to get the media metadata AND the full file "
        "content (server-side authenticated, in-memory only, max 10 MiB, "
        "returned as a text block with the metadata plus an embedded "
        "resource with the base64-encoded content; no token returned). "
        "Independently of the messenger, call homework to fetch the "
        "iServ exercise module (Hausaufgaben): current and/or past "
        "exercises with title, due date (ISO-8601 UTC), tags and feedback, "
        "optionally with per-exercise details (description, attachments, "
        "submission status) via include_details. "
        "Tool descriptions are in English; runtime error messages are in "
        "German and are always returned as a structured "
        '{"error": {"code": ..., "message": ...}} object.'
    ),
)


@mcp.tool(name="context")
def context() -> Any:
    """Return local clock context plus the unread-message status.

    Purpose:
        Provides situational awareness for a consuming agent: the server's
        local date, time, weekday, timezone (name and UTC offset) and whether
        unread iServ Messenger messages exist (count). The unread check is
        read-only and never marks messages as read; it is deliberately
        lightweight (a single minimal Matrix sync that only evaluates the
        unread notification counts) because only the NUMBER is needed here —
        use unread_messages when the actual unread messages are required.

    When to call:
        Call this FIRST, before any other iServ tool, so the agent knows the
        current local time (needed to interpret since/until filters and the
        sent_at timestamps of messages) and whether unread messages are
        waiting.

    Parameters:
        None.

    Errors:
        This tool does not fail hard. If the iServ lookup fails, the result
        still contains all clock fields plus "unread_available": null,
        "unread_count": null and an embedded "error" object. Typical codes:
        missing_iserv_url, missing_iserv_username, missing_iserv_password,
        invalid_iserv_url, authentication_error, upstream_error.
    """
    now = datetime.now().astimezone()
    result: dict[str, Any] = {
        "current_date": now.date().isoformat(),
        "current_time": now.time().isoformat(timespec="seconds"),
        "weekday": now.strftime("%A"),
        "timezone": now.tzname() or "UTC",
        "timezone_offset": now.strftime("%z"),
    }
    try:
        with authenticated_session() as (session, auth, base_url):
            unread_count = get_unread_count(session, auth, base_url)
    except IservMcpError as error:
        result.update(
            unread_available=None, unread_count=None, error=error.as_dict()
        )
        return result
    result.update(unread_available=unread_count > 0, unread_count=unread_count)
    return result


@mcp.tool(name="list_rooms")
def list_rooms() -> Any:
    """List all joined iServ Messenger rooms with their stable room_id values.

    Purpose:
        Returns one entry per joined room with "name", "room_id" and
        "last_message_sent_at", sorted by the latest message (newest first).
        Room names are NOT stable identifiers; every other tool addresses
        rooms exclusively by their unique room_id.

    When to call:
        Call AFTER context and BEFORE messages, in order to
        resolve the room_id values that messages requires.

    Parameters:
        None.

    Errors:
        Returned as a structured {"error": {"code", "message"}} object.
        Typical codes: missing_iserv_url, missing_iserv_username,
        missing_iserv_password, invalid_iserv_url, authentication_error,
        upstream_error.
    """
    try:
        with authenticated_session() as (session, auth, base_url):
            return list_room_details(session, auth, base_url)
    except IservMcpError as error:
        return _error(error)


@mcp.tool(name="messages")
def messages(
    room_ids: list[str],
    since: str | None = None,
    until: str | None = None,
    window_hours: float = DEFAULT_MESSAGE_WINDOW_HOURS,
) -> Any:
    """Return messages from one or more iServ Messenger rooms.

    Purpose:
        Fetches the message history of the given rooms, newest first. The
        result is a list with exactly one entry per requested room_id:
        {"room_id": ..., "room_name": ..., "messages": [...], "error":
        {...}?}. room_id and room_name appear once per room object, never
        per message. Each message contains only sender (display name),
        body and sent_at (ISO-8601 UTC with "Z" suffix, e.g.
        "2026-11-19T08:14:14Z"); "event_id" is included only when needed
        for reply_to referencing, and "media" / "reply_to" are optional.
        The media block contains only mxc_url, filename, mimetype and
        optionally size / download_url.

    Time window:
        By default ONLY the messages of the last 24 hours are returned
        (configurable via window_hours), so large rooms do not paginate
        back to the beginning. If "since" OR "until" is passed explicitly,
        that value overrides the default completely and NO default window
        is applied additionally (a missing bound stays unbounded).
        window_hours = 0 disables the default window (full history).

    When to call:
        Call AFTER context and list_rooms, and pass the room_id
        values returned by list_rooms. Use unread_messages instead
        if only unread messages are needed.

    Parameters:
        room_ids (required): non-empty list of room_id strings, e.g.
            ["!abc:server"]. A single-element list behaves like a query for
            just that room.
        since (optional): ISO-8601 timestamp WITH timezone, e.g.
            "2026-01-01T00:00:00+01:00" or "2026-01-01T00:00:00Z"; messages
            strictly before this time are excluded (inclusive lower bound).
            The value is normalized to UTC internally. Default: omitted
            together with until = last window_hours hours (24).
        until (optional): same format; messages at or after this time are
            excluded (exclusive upper bound). Normalized to UTC internally.
            Default: omitted together with since = no upper bound beyond
            the default window. Must be later than since.
        window_hours (optional): default time window in hours, a number
            >= 0; default 24 (last 24 hours). Only applied when neither
            since nor until is given. 0 disables the default window.

    Errors:
        A top-level structured {"error": {"code", "message"}} is returned
        for: invalid_room_ids (room_ids empty, not a list, or containing
        non-string/blank entries), invalid_timestamp (since/until malformed
        or missing a timezone), invalid_timestamp_range (since >= until),
        invalid_window_hours (window_hours not a number >= 0),
        missing_iserv_url / missing_iserv_username / missing_iserv_password,
        invalid_iserv_url, authentication_error, upstream_error.
        A failure of a single room does NOT abort the call: that room's
        entry contains "messages": [] and an "error" with code invalid_room,
        while the other rooms are still returned.
    """
    if (
        not isinstance(room_ids, list)
        or not room_ids
        or any(
            not isinstance(room_id, str) or not room_id.strip()
            for room_id in room_ids
        )
    ):
        return _error(
            IservMcpError(
                "room_ids muss mindestens eine nicht-leere room_id enthalten.",
                code="invalid_room_ids",
            )
        )

    try:
        _validate_range(since, until)
        window = _validate_window_hours(window_hours)
        since_value = parse_iso8601(since, "since") if since else None
        until_value = parse_iso8601(until, "until") if until else None
        results: list[dict[str, Any]] = []
        with authenticated_session() as (session, auth, base_url):
            # Phase 1 (issue #19): resolve the joined-room list exactly ONCE
            # per call, sequentially (single-threaded -> guaranteed 1 sync),
            # through the iserv_http transport (issue #24 retries/timeouts).
            rooms_by_id = list_rooms_by_id(session, auth, base_url)

            # Phase 2 (issue #24): independent per-room fetches run on a
            # bounded thread pool via iserv_http.run_parallel; pool.map keeps
            # the result order aligned with room_ids, and a failing room only
            # affects its own entry (invalid_room, unchanged behaviour).
            def _fetch_room(room_id: str) -> dict[str, Any]:
                try:
                    room = rooms_by_id.get(room_id)
                    if room is None:
                        raise ValueError(f"Kein Raum gefunden: {room_id}")
                    return {
                        "room_id": room_id,
                        "room_name": room[0],
                        "messages": get_last_messages(
                            session,
                            auth,
                            base_url,
                            room,
                            since_value,
                            until_value,
                            window_hours=window,
                        ),
                    }
                except ValueError as error:
                    return {
                        "room_id": room_id,
                        "room_name": None,
                        "messages": [],
                        "error": {"code": "invalid_room", "message": str(error)},
                    }

            results = iserv_http.run_parallel(_fetch_room, room_ids)
        return results
    except IservMcpError as error:
        return _error(error)
    except ValueError as error:
        return _error(IservMcpError(str(error), code="invalid_timestamp"))


@mcp.tool(name="unread_messages")
def unread_messages(
    since: str | None = None,
    until: str | None = None,
    window_hours: float = DEFAULT_MESSAGE_WINDOW_HOURS,
) -> Any:
    """Return unread iServ Messenger messages without marking them as read.

    Purpose:
        Lists the unread messages across all joined rooms as a list of room
        objects: [{"room_id": ..., "room_name": ..., "messages": [...]}]
        (rooms without messages inside the time window are omitted; within
        each room the messages are newest first). room_id and room_name
        appear once per room object, never per message. Each message
        contains only sender (display name), body and sent_at (ISO-8601
        UTC with "Z" suffix, e.g. "2026-11-19T08:14:14Z"); "event_id" is
        included only when needed for reply_to referencing, and "media" /
        "reply_to" are optional. The tool is strictly read-only: no
        message is marked as read.

    Time window:
        By default ONLY unread messages of the last 24 hours are returned
        (configurable via window_hours). If "since" OR "until" is passed
        explicitly, that value overrides the default completely and NO
        default window is applied additionally. window_hours = 0 disables
        the default window.

    When to call:
        Call AFTER context (its unread_count tells whether this call is
        worthwhile). Use this instead of messages when only unread
        messages are needed; use list_rooms + messages for full
        room history.

    Parameters:
        since (optional): ISO-8601 timestamp WITH timezone; unread messages
            strictly before this time are excluded (inclusive lower bound).
            Normalized to UTC internally. Default: omitted together with
            until = last window_hours hours (24).
        until (optional): same format; messages at or after this time are
            excluded (exclusive upper bound). Default: omitted together
            with since = no upper bound beyond the default window.
            Must be later than since.
        window_hours (optional): default time window in hours, a number
            >= 0; default 24. Only applied when neither since nor until is
            given. 0 disables the default window.

    Errors:
        Returned as a structured {"error": {"code", "message"}} object.
        Typical codes: invalid_timestamp (since/until malformed or missing
        a timezone), invalid_timestamp_range (since >= until),
        invalid_window_hours (window_hours not a number >= 0),
        missing_iserv_url, missing_iserv_username, missing_iserv_password,
        invalid_iserv_url, authentication_error, upstream_error.
    """
    try:
        _validate_range(since, until)
        window = _validate_window_hours(window_hours)
        since_value = parse_iso8601(since, "since") if since else None
        until_value = parse_iso8601(until, "until") if until else None
        with authenticated_session() as (session, auth, base_url):
            return get_unread_messages(
                session,
                auth,
                base_url,
                since_value,
                until_value,
                window_hours=window,
            )
    except IservMcpError as error:
        return _error(error)
    except ValueError as error:
        return _error(IservMcpError(str(error), code="invalid_timestamp"))


@mcp.tool(name="homework")
def homework(
    status: str = "all",
    search: str | None = None,
    tag: str | None = None,
    include_details: bool = False,
    limit: int = DEFAULT_HOMEWORK_LIMIT,
) -> Any:
    """Return iServ exercises (Hausaufgaben) from the exercise module.

    Purpose:
        Read-only access to the iServ "Aufgaben" module
        (/iserv/exercise and /iserv/exercise/past/exercise), using the
        web session established by the login handshake (see
        docs/iserv-web-api.md). The result is a flat list of exercise
        entries, sorted by due date, newest first:

        {"id": 412, "title": "...", "status": "past"|"current",
         "url": "/iserv/exercise/past/exercise/show/412",
         "due_date": "2025-09-17T12:10:00Z", "state": "Vergangen",
         "feedback": "1 Rückmeldung"|null, "tags": ["Englisch"]}

        "due_date" is always ISO-8601 UTC with a "Z" suffix. With
        include_details=true each entry additionally contains the merged
        detail-page fields: "start_date" (ISO-8601 UTC when the page
        provides it, otherwise the displayed local time), "created_by",
        "description" (plain text), "task_state", "attachments"
        (filename, file_id, size, open_url, download_url),
        "feedback_files" (teacher feedback attachments) and "submission"
        (submission status text).

    When to call:
        Call whenever the user asks for homework / exercises ("Welche
        Hausaufgaben habe ich?"). Use status="current" for open
        exercises only, "past" for past ones, "all" (default) for both.

    Parameters:
        status (optional): "current", "past" or "all" (default "all").
        search (optional): free-text title filter, passed to the server
            as filter[search].
        tag (optional): tag name (e.g. "Englisch") to filter by; resolved
            to the tag id via the list page's filter[tag][] select.
            Unknown tag -> error code invalid_tag.
        include_details (optional): when true, the detail page of every
            returned exercise is fetched (in parallel with a bounded
            thread pool) and merged into the entry (default false).
        limit (optional): maximum number of entries returned, integer
            >= 1 (default 100).

    Errors:
        Returned as a structured {"error": {"code", "message"}} object.
        Typical codes: invalid_status, invalid_search, invalid_tag,
        invalid_include_details, invalid_limit, missing_iserv_url,
        missing_iserv_username, missing_iserv_password, invalid_iserv_url,
        authentication_error, upstream_error.
    """
    if not isinstance(status, str) or status not in STATUS_LABELS:
        return _error(
            IservMcpError(
                "'status' muss 'current', 'past' oder 'all' sein.",
                code="invalid_status",
            )
        )
    if search is not None:
        if not isinstance(search, str) or not search.strip():
            return _error(
                IservMcpError(
                    "'search' muss ein nicht-leerer Text sein.",
                    code="invalid_search",
                )
            )
        search = search.strip()
    if tag is not None:
        if not isinstance(tag, str) or not tag.strip():
            return _error(
                IservMcpError(
                    "'tag' muss ein nicht-leerer Text sein.",
                    code="invalid_tag",
                )
            )
        tag = tag.strip()
    if not isinstance(include_details, bool):
        return _error(
            IservMcpError(
                "'include_details' muss true oder false sein.",
                code="invalid_include_details",
            )
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return _error(
            IservMcpError(
                "'limit' muss eine ganze Zahl größer oder gleich 1 sein.",
                code="invalid_limit",
            )
        )
    try:
        with web_authenticated_session() as (session, base_url):
            return get_homework(
                session,
                base_url,
                status=status,
                search=search,
                tag=tag,
                include_details=include_details,
                limit=limit,
            )
    except IservMcpError as error:
        return _error(error)
    except ValueError as error:
        # get_homework raises ValueError for an unknown tag filter
        return _error(IservMcpError(str(error), code="invalid_tag"))


@mcp.tool(name="download_media")
def download_media(mxc: str) -> Any:
    """Return metadata AND the full content of a Matrix media file.

    Purpose:
        Downloads the media server-side with the authenticated session, in
        memory only and limited to 10 MiB (hard limit; larger files are
        rejected with media_too_large and no partial content is returned).
        The tool result always contains exactly two content blocks:

        1. a text block with the metadata as JSON: "mxc", "filename",
           "mime_type" and "size" (size in bytes);
        2. an embedded resource (BlobResourceContents) with the complete
           file content base64-encoded in "blob", "uri" set to the mxc://
           URI and "mimeType" set to the actual MIME type of the file.

        Clients should treat the embedded resource as a FILE (save it or
        attach it), not as text to be read into the context window.

        The Matrix access token, cookies and credentials are used only
        server-side and are NEVER part of the tool result.

    When to call:
        Call with the mxc:// URL from a message's "media.mxc_url" field
        (returned by messages / unread_messages) whenever the
        attached file itself is needed, not just its metadata.

    Parameters:
        mxc (required): Matrix media URI of the form
            "mxc://<server>/<media_id>", e.g. "mxc://example.org/AbCdEf".

    Errors:
        Returned as a structured {"error": {"code", "message"}} object in a
        single text block (no embedded resource is returned on error).
        Typical codes: invalid_mxc (not a well-formed mxc:// URI),
        media_too_large (larger than 10 MiB), missing_iserv_url,
        missing_iserv_username, missing_iserv_password, invalid_iserv_url,
        authentication_error, upstream_error.
    """
    try:
        with authenticated_session() as (session, auth, base_url):
            data, content_type, filename = _download_media_content(
                session, auth, base_url, mxc, max_bytes=MAX_MEDIA_BYTES
            )
        metadata = {
            "mxc": mxc,
            "filename": filename,
            "mime_type": content_type,
            "size": len(data),
        }
        return [
            TextContent(
                type="text",
                text=json.dumps(metadata, ensure_ascii=False, indent=2),
            ),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri=mxc,
                    mimeType=content_type,
                    blob=base64.b64encode(data).decode("ascii"),
                ),
            ),
        ]
    except IservMcpError as error:
        return _error(error)


def _certificate_paths() -> tuple[Path, Path, bool]:
    certfile = os.environ.get("MCP_TLS_CERTFILE", "").strip()
    keyfile = os.environ.get("MCP_TLS_KEYFILE", "").strip()
    if bool(certfile) != bool(keyfile):
        raise RuntimeError("MCP_TLS_CERTFILE und MCP_TLS_KEYFILE müssen gemeinsam gesetzt werden.")
    if certfile and keyfile:
        return Path(certfile), Path(keyfile), True
    directory = Path(os.environ.get("MCP_TLS_DIR", ".mcp-certs"))
    directory.mkdir(parents=True, exist_ok=True)
    return directory / "server.crt", directory / "server.key", False


def _ensure_certificate(certfile: Path, keyfile: Path) -> None:
    if certfile.exists() and keyfile.exists():
        return
    if certfile.exists() or keyfile.exists():
        raise RuntimeError("Zertifikat und Schlüssel müssen beide vorhanden sein oder beide fehlen.")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    configured_host = os.environ.get("MCP_HOST", "127.0.0.1")
    names = {"localhost", configured_host}
    if configured_host in {"127.0.0.1", "::1"}:
        names.add("127.0.0.1")
        names.add("::1")
    san = [x509.DNSName(name) for name in names if ":" not in name and not name.replace(".", "").isdigit()]
    san.extend(
        x509.IPAddress(__import__("ipaddress").ip_address(name))
        for name in names
        if name.replace(".", "").isdigit() or ":" in name
    )
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, configured_host)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, configured_host)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .sign(key, hashes.SHA256())
    )
    keyfile.parent.mkdir(parents=True, exist_ok=True)
    keyfile.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    certfile.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))


def run_http() -> None:
    import uvicorn

    # Expected teardown noise from the mcp SDK (session ended while a GET SSE
    # stream was open) must not appear as ERROR traceback in the logs.
    logging.getLogger("mcp.server.streamable_http").addFilter(_SseTeardownNoiseFilter())

    tls_enabled = os.environ.get("MCP_TLS_ENABLED", "true").strip().lower() not in {
        "0", "false", "no", "off"
    }
    ssl_kwargs: dict[str, str] = {}
    if tls_enabled:
        certfile, keyfile, custom_paths = _certificate_paths()
        if custom_paths and (not certfile.exists() or not keyfile.exists()):
            raise RuntimeError(
                "Die angegebenen MCP-TLS-Zertifikatdateien müssen vorhanden sein."
            )
        if not custom_paths:
            _ensure_certificate(certfile, keyfile)
        ssl_kwargs = {"ssl_certfile": str(certfile), "ssl_keyfile": str(keyfile)}
    token = os.environ.get("MCP_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("MCP_API_TOKEN muss als Umgebungsvariable gesetzt sein.")
    config = uvicorn.Config(
        BearerTokenMiddleware(mcp.streamable_http_app(), token),
        host=mcp.settings.host,
        port=mcp.settings.port,
        log_level=mcp.settings.log_level.lower(),
        **ssl_kwargs,
    )
    anyio.run(uvicorn.Server(config).serve)


def main() -> None:
    run_http()


if __name__ == "__main__":
    main()
