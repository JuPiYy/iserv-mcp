"""Read-only iServ MCP server with Streamable HTTP transport."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hmac
import ipaddress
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

from iserv_media_extractor import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_TEXT_CHARS,
    extract_media_text,
)
from iserv_messenger_rooms import (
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
        "Read-only access to iServ Messenger. Before using other iServ tools, "
        "call iserv_get_situational_context for current local date/time/timezone "
        "and unread-message status."
    ),
)


@mcp.tool(name="iserv_get_situational_context")
def iserv_get_situational_context() -> Any:
    """Return local clock context plus unread status."""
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
            unread = get_unread_messages(session, auth, base_url)
    except IservMcpError as error:
        result.update(
            unread_available=None, unread_count=None, error=error.as_dict()
        )
        return result
    result.update(unread_available=bool(unread), unread_count=len(unread))
    return result


@mcp.tool(name="iserv_list_rooms")
def iserv_list_rooms() -> Any:
    try:
        with authenticated_session() as (session, auth, base_url):
            return list_room_details(session, auth, base_url)
    except IservMcpError as error:
        return _error(error)


@mcp.tool(name="iserv_get_room_messages")
def iserv_get_room_messages(
    room_id: str, since: str | None = None, until: str | None = None
) -> Any:
    if not room_id or not room_id.strip():
        return _error(IservMcpError("room_id ist erforderlich.", code="invalid_room_id"))
    try:
        _validate_range(since, until)
        with authenticated_session() as (session, auth, base_url):
            room = find_room_by_id(session, auth, base_url, room_id)
            return get_last_messages(
                session, auth, base_url, room,
                parse_iso8601(since, "since") if since else None,
                parse_iso8601(until, "until") if until else None,
            )
    except IservMcpError as error:
        return _error(error)
    except ValueError as error:
        return _error(IservMcpError(str(error), code="invalid_timestamp"))


@mcp.tool(name="iserv_get_rooms_messages")
def iserv_get_rooms_messages(
    room_ids: list[str], since: str | None = None, until: str | None = None
) -> Any:
    if not room_ids or any(not isinstance(room_id, str) or not room_id.strip() for room_id in room_ids):
        return _error(IservMcpError("room_ids muss mindestens eine nicht-leere room_id enthalten.", code="invalid_room_ids"))
    try:
        _validate_range(since, until)
        since_value = parse_iso8601(since, "since") if since else None
        until_value = parse_iso8601(until, "until") if until else None
        results: list[dict[str, Any]] = []
        with authenticated_session() as (session, auth, base_url):
            for room_id in room_ids:
                try:
                    room = find_room_by_id(session, auth, base_url, room_id)
                    results.append({
                        "room_id": room_id,
                        "messages": get_last_messages(
                            session, auth, base_url, room, since_value, until_value
                        ),
                    })
                except ValueError as error:
                    results.append({"room_id": room_id, "messages": [], "error": {"code": "invalid_room", "message": str(error)}})
        return results
    except IservMcpError as error:
        return _error(error)


@mcp.tool(name="iserv_get_unread_messages")
def iserv_get_unread_messages() -> Any:
    try:
        with authenticated_session() as (session, auth, base_url):
            return get_unread_messages(session, auth, base_url)
    except IservMcpError as error:
        return _error(error)


@mcp.tool(name="iserv_download_media")
def iserv_download_media(mxc: str) -> Any:
    try:
        with authenticated_session() as (session, auth, base_url):
            data, content_type, filename = _download_media_content(
                session, auth, base_url, mxc, max_bytes=DEFAULT_MAX_BYTES
            )
        return {
            "mxc": mxc,
            "mime_type": content_type,
            "filename": filename,
            "content_length": len(data),
            "note": "Das Medium wurde serverseitig authentifiziert; kein Matrix-Token wird zurückgegeben.",
        }
    except IservMcpError as error:
        return _error(error)


@mcp.tool(name="iserv_extract_media_text")
def iserv_extract_media_text(
    mxc: str,
    max_bytes: int | None = None,
    max_text_chars: int | None = None,
) -> Any:
    byte_limit = max_bytes if max_bytes is not None else DEFAULT_MAX_BYTES
    text_limit = max_text_chars if max_text_chars is not None else DEFAULT_MAX_TEXT_CHARS
    if not 1 <= byte_limit <= DEFAULT_MAX_BYTES:
        return _error(IservMcpError(f"max_bytes muss zwischen 1 und {DEFAULT_MAX_BYTES} liegen.", code="invalid_max_bytes"))
    if not 1 <= text_limit <= DEFAULT_MAX_TEXT_CHARS:
        return _error(IservMcpError(f"max_text_chars muss zwischen 1 und {DEFAULT_MAX_TEXT_CHARS} liegen.", code="invalid_max_text_chars"))
    try:
        with authenticated_session() as (session, auth, base_url):
            data, content_type, filename = _download_media_content(
                session, auth, base_url, mxc, max_bytes=byte_limit
            )
        return extract_media_text(
            data, mxc=mxc, mime_type=content_type, filename=filename,
            max_text_chars=text_limit,
        ).as_dict()
    except (IservMcpError, ValueError) as error:
        if isinstance(error, IservMcpError):
            return _error(error)
        return _error(IservMcpError(str(error), code="invalid_media"))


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
