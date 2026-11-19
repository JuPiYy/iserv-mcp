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
import os
from pathlib import Path
import re
from typing import Any, Iterator
from urllib.parse import quote, urlparse

import anyio
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import BlobResourceContents, EmbeddedResource, TextContent

from iserv_messenger_rooms import (
    DEFAULT_MESSAGE_WINDOW_HOURS,
    authenticate_messenger,
    find_room_by_id,
    get_last_messages,
    get_unread_messages,
    list_room_details,
    login,
    matrix_headers,
    normalize_host,
    parse_iso8601,
)


MAX_MEDIA_BYTES = 10 * 1024 * 1024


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


@contextmanager
def authenticated_session() -> Iterator[tuple[requests.Session, dict[str, str], str]]:
    base_url = normalize_host(_required_environment("ISERV_URL"))
    username = _required_environment("ISERV_USERNAME")
    password = _required_environment("ISERV_PASSWORD")
    session = requests.Session()
    session.headers.update({"User-Agent": "iServMcpServer/1.0"})
    try:
        login(session, base_url, username, password)
        auth = authenticate_messenger(session, base_url)
        yield session, auth, base_url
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
    finally:
        session.close()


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
    response = session.get(
        endpoint, headers=matrix_headers(auth), stream=True, timeout=60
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
        "1) call iserv_context FIRST for the server's local date, time, "
        "timezone and the unread-message status (situational awareness); "
        "2) call iserv_list_rooms to get the stable room_id values of all "
        "joined rooms; "
        "3) call iserv_messages with those room_ids (optional since/until "
        "ISO-8601 time filters; without them only the last 24 hours are "
        "returned, configurable via window_hours) for room history, or "
        "iserv_unread_messages for unread messages only. "
        "Optionally call iserv_download_media with an mxc:// URL from a "
        "message's media field to get the media metadata AND the full file "
        "content (server-side authenticated, in-memory only, max 10 MiB, "
        "returned as a text block with the metadata plus an embedded "
        "resource with the base64-encoded content; no token returned). "
        "Tool descriptions are in English; runtime error messages are in "
        "German and are always returned as a structured "
        '{"error": {"code": ..., "message": ...}} object.'
    ),
)


@mcp.tool(name="iserv_context")
def iserv_context() -> Any:
    """Return local clock context plus the unread-message status.

    Purpose:
        Provides situational awareness for a consuming agent: the server's
        local date, time, weekday, timezone (name and UTC offset) and whether
        unread iServ Messenger messages exist (count). The unread check is
        read-only and never marks messages as read.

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
            unread_rooms = get_unread_messages(session, auth, base_url)
    except IservMcpError as error:
        result.update(
            unread_available=None, unread_count=None, error=error.as_dict()
        )
        return result
    unread_count = sum(len(room.get("messages", [])) for room in unread_rooms)
    result.update(unread_available=unread_count > 0, unread_count=unread_count)
    return result


@mcp.tool(name="iserv_list_rooms")
def iserv_list_rooms() -> Any:
    """List all joined iServ Messenger rooms with their stable room_id values.

    Purpose:
        Returns one entry per joined room with "name", "room_id" and
        "last_message_sent_at", sorted by the latest message (newest first).
        Room names are NOT stable identifiers; every other tool addresses
        rooms exclusively by their unique room_id.

    When to call:
        Call AFTER iserv_context and BEFORE iserv_messages, in order to
        resolve the room_id values that iserv_messages requires.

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


@mcp.tool(name="iserv_messages")
def iserv_messages(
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
        Call AFTER iserv_context and iserv_list_rooms, and pass the room_id
        values returned by iserv_list_rooms. Use iserv_unread_messages instead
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
            for room_id in room_ids:
                try:
                    room = find_room_by_id(session, auth, base_url, room_id)
                    results.append({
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
                    })
                except ValueError as error:
                    results.append({
                        "room_id": room_id,
                        "room_name": None,
                        "messages": [],
                        "error": {"code": "invalid_room", "message": str(error)},
                    })
        return results
    except IservMcpError as error:
        return _error(error)
    except ValueError as error:
        return _error(IservMcpError(str(error), code="invalid_timestamp"))


@mcp.tool(name="iserv_unread_messages")
def iserv_unread_messages(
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
        Call AFTER iserv_context (its unread_count tells whether this call is
        worthwhile). Use this instead of iserv_messages when only unread
        messages are needed; use iserv_list_rooms + iserv_messages for full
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


@mcp.tool(name="iserv_download_media")
def iserv_download_media(mxc: str) -> Any:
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
        (returned by iserv_messages / iserv_unread_messages) whenever the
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
