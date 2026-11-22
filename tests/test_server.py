from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import requests
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import BlobResourceContents, EmbeddedResource, TextContent

import iserv_mcp.server as iserv_mcp_server
from iserv_mcp.server import IservMcpError

from conftest import _call_tool_text, _context_manager, _free_port


def test_tool_schemas_are_read_only() -> None:
    tools = {tool.name: tool for tool in asyncio.run(iserv_mcp_server.mcp.list_tools())}
    assert set(tools) == {
        "context",
        "list_rooms",
        "messages",
        "unread_messages",
        "download_media",
        "homework",
    }
    assert tools["messages"].inputSchema["required"] == ["room_ids"]
    assert "window_hours" in tools["messages"].inputSchema["properties"]
    assert "window_hours" in tools["unread_messages"].inputSchema["properties"]
    homework_schema = tools["homework"].inputSchema
    assert homework_schema.get("required", []) == []
    assert set(homework_schema["properties"]) == {
        "status",
        "search",
        "tag",
        "include_details",
        "limit",
    }
    assert not any(name.startswith(("send", "mark", "write", "delete")) for name in tools)

def test_situational_context_has_clock_and_unread_status(monkeypatch) -> None:
    def forbidden_full_resolution(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(
            "context darf nicht die volle unread-Auflösung (get_unread_messages) nutzen"
        )

    monkeypatch.setattr(
        iserv_mcp_server, "get_unread_messages", forbidden_full_resolution
    )
    monkeypatch.setattr(
        iserv_mcp_server,
        "authenticated_session",
        lambda: _context_manager(
            object(),
            {},
            "https://example.test",
            count=1,
        ),
    )
    payload = _call_tool_text("context", {})
    assert '"unread_available": true' in payload
    assert '"unread_count": 1' in payload
    assert '"current_date": "' in payload

def test_context_reports_structured_error_without_hard_failure(
    monkeypatch,
) -> None:
    class FailingContext:
        def __enter__(self) -> Any:
            raise IservMcpError(
                "Die iServ-Anfrage ist fehlgeschlagen.", code="upstream_error"
            )

        def __exit__(self, *_args: Any) -> bool:
            return False

    monkeypatch.setattr(
        iserv_mcp_server, "authenticated_session", lambda: FailingContext()
    )
    payload = _call_tool_text("context", {})
    # Clock-Felder sind immer da, unread-Felder null + error-Objekt statt hartem Fehler
    assert '"current_date": "' in payload
    assert '"current_time": "' in payload
    assert '"weekday": "' in payload
    assert '"timezone"' in payload
    assert '"unread_available": null' in payload
    assert '"unread_count": null' in payload
    assert '"code": "upstream_error"' in payload

def test_missing_credentials_are_reported_as_structured_errors(monkeypatch) -> None:
    monkeypatch.delenv("ISERV_URL", raising=False)
    monkeypatch.delenv("ISERV_USERNAME", raising=False)
    monkeypatch.delenv("ISERV_PASSWORD", raising=False)
    result = asyncio.run(iserv_mcp_server.mcp.call_tool("list_rooms", {}))
    assert "missing_iserv_url" in result[0].text

def test_messages_rejects_empty_room_ids() -> None:
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool("messages", {"room_ids": []})
    )
    assert "invalid_room_ids" in result[0].text

def test_messages_rejects_blank_room_ids() -> None:
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "messages", {"room_ids": ["!ok:server", "   "]}
        )
    )
    assert "invalid_room_ids" in result[0].text

def test_messages_rejects_invalid_timestamps() -> None:
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "messages",
            {"room_ids": ["!ok:server"], "since": "2026-01-01T00:00:00"},
        )
    )
    assert "invalid_timestamp" in result[0].text

    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "messages",
            {"room_ids": ["!ok:server"], "since": "gar kein zeitstempel"},
        )
    )
    assert "invalid_timestamp" in result[0].text

    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "messages",
            {
                "room_ids": ["!ok:server"],
                "since": "2026-01-02T00:00:00+00:00",
                "until": "2026-01-01T00:00:00+00:00",
            },
        )
    )
    assert "invalid_timestamp_range" in result[0].text

def test_messages_rejects_invalid_window_hours() -> None:
    assert (
        "invalid_window_hours"
        in _call_tool_text(
            "messages", {"room_ids": ["!ok:server"], "window_hours": -5}
        )
    )

def test_unread_messages_rejects_invalid_timestamps_and_window() -> None:
    assert (
        "invalid_timestamp"
        in _call_tool_text("unread_messages", {"since": "garbage"})
    )
    assert (
        "invalid_timestamp"
        in _call_tool_text("unread_messages", {"until": "2026-01-01T00:00:00"})
    )
    assert (
        "invalid_timestamp_range"
        in _call_tool_text(
            "unread_messages",
            {
                "since": "2026-01-02T00:00:00Z",
                "until": "2026-01-01T00:00:00Z",
            },
        )
    )
    assert (
        "invalid_window_hours"
        in _call_tool_text("unread_messages", {"window_hours": -1})
    )

def test_validate_window_hours_rejects_non_numbers() -> None:
    with pytest.raises(IservMcpError) as excinfo:
        iserv_mcp_server._validate_window_hours("abc")
    assert excinfo.value.code == "invalid_window_hours"
    with pytest.raises(IservMcpError) as excinfo:
        iserv_mcp_server._validate_window_hours(True)
    assert excinfo.value.code == "invalid_window_hours"
    assert iserv_mcp_server._validate_window_hours(2) == 2.0
    assert iserv_mcp_server._validate_window_hours(0) == 0.0

def test_bearer_token_validation_is_case_insensitive_for_scheme() -> None:
    assert iserv_mcp_server._valid_bearer_token("Bearer secret", "secret")
    assert iserv_mcp_server._valid_bearer_token("bearer secret", "secret")
    assert not iserv_mcp_server._valid_bearer_token("Bearer wrong", "secret")
    assert not iserv_mcp_server._valid_bearer_token("", "secret")

def test_public_url_configures_ngrok_host_and_origin(monkeypatch) -> None:
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://example.ngrok-free.app")
    monkeypatch.setenv("MCP_DNS_REBIND_PROTECTION", "true")
    settings = iserv_mcp_server._transport_security_settings()
    assert settings.enable_dns_rebinding_protection
    assert "example.ngrok-free.app" in settings.allowed_hosts
    assert "https://example.ngrok-free.app" in settings.allowed_origins

def test_dns_rebinding_protection_can_be_disabled(monkeypatch) -> None:
    monkeypatch.setenv("MCP_DNS_REBIND_PROTECTION", "false")
    settings = iserv_mcp_server._transport_security_settings()
    assert not settings.enable_dns_rebinding_protection

def test_generated_certificate_is_reusable(tmp_path: Path, monkeypatch) -> None:
    certfile = tmp_path / "server.crt"
    keyfile = tmp_path / "server.key"
    monkeypatch.setenv("MCP_HOST", "127.0.0.1")
    iserv_mcp_server._ensure_certificate(certfile, keyfile)
    first_cert = certfile.read_bytes()
    iserv_mcp_server._ensure_certificate(certfile, keyfile)
    assert certfile.read_bytes() == first_cert
    assert keyfile.exists()

def test_certificate_paths_require_pair(monkeypatch) -> None:
    monkeypatch.setenv("MCP_TLS_CERTFILE", "server.crt")
    monkeypatch.delenv("MCP_TLS_KEYFILE", raising=False)
    try:
        iserv_mcp_server._certificate_paths()
    except RuntimeError as error:
        assert "gemeinsam" in str(error)
    else:
        raise AssertionError("Expected certificate pair validation")

# ---------------------------------------------------------------------------
# download_media: Metadaten (Text-Block) + Dateiinhalt (EmbeddedResource)
# ---------------------------------------------------------------------------

# Dummy-Wert nur für Tests; kein echtes Token.

FAKE_ACCESS_TOKEN = "fake-access-token-value-for-tests-only"

MEDIA_BYTES = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 8 + "ende".encode()

MEDIA_MXC = "mxc://server/AbCdEf"

class _FakeMediaResponse:
    def __init__(
        self,
        *,
        chunks: list[bytes] | None = None,
        headers: dict[str, str] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._chunks = chunks or []
        self.headers = headers or {}
        self._error = error
        self.closed = False

    def raise_for_status(self) -> None:
        if self._error is not None:
            raise self._error

    def iter_content(self, chunk_size: int) -> Any:
        yield from self._chunks

    def close(self) -> None:
        self.closed = True

class _FakeMediaSession:
    """Minimal fake of requests.Session for the media download endpoint."""

    def __init__(
        self,
        response: _FakeMediaResponse | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self._response = response
        self._error = error
        self.headers: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> _FakeMediaResponse:
        self.requests.append({"url": url, **kwargs})
        if self._error is not None:
            raise self._error
        assert self._response is not None
        return self._response

    def close(self) -> None:
        pass

def _install_media_backend(
    monkeypatch,
    response: _FakeMediaResponse | None = None,
    *,
    session_error: Exception | None = None,
) -> _FakeMediaSession:
    session = _FakeMediaSession(response, error=session_error)
    monkeypatch.setattr(
        iserv_mcp_server,
        "authenticated_session",
        lambda: _context_manager(
            session,
            {"access_token": FAKE_ACCESS_TOKEN, "user_id": "@user:server"},
            "https://example.test",
        ),
    )
    return session

def _call_download_media(mxc: str) -> list[Any]:
    return asyncio.run(
        iserv_mcp_server.mcp.call_tool("download_media", {"mxc": mxc})
    )

def test_download_media_returns_metadata_text_block_and_embedded_blob(
    monkeypatch,
) -> None:
    response = _FakeMediaResponse(
        chunks=[MEDIA_BYTES[:100], MEDIA_BYTES[100:]],
        headers={
            "Content-Type": "image/png",
            "Content-Disposition": 'attachment; filename="bild.png"',
        },
    )
    session = _install_media_backend(monkeypatch, response)

    result = _call_download_media(MEDIA_MXC)

    assert len(result) == 2
    text_block, resource_block = result
    assert isinstance(text_block, TextContent)
    assert text_block.type == "text"
    metadata = json.loads(text_block.text)
    assert metadata == {
        "mxc": MEDIA_MXC,
        "filename": "bild.png",
        "mime_type": "image/png",
        "size": len(MEDIA_BYTES),
    }

    assert isinstance(resource_block, EmbeddedResource)
    assert resource_block.type == "resource"
    resource = resource_block.resource
    assert isinstance(resource, BlobResourceContents)
    assert str(resource.uri) == MEDIA_MXC
    assert resource.mimeType == "image/png"
    assert base64.b64decode(resource.blob) == MEDIA_BYTES

    # Download-Endpunkt serverseitig mit auth-Header
    assert len(session.requests) == 1
    request = session.requests[0]
    assert request["url"] == (
        "https://example.test/_matrix/media/v3/download/server/AbCdEf"
    )
    assert request["stream"] is True
    assert FAKE_ACCESS_TOKEN in request["headers"]["Authorization"]

    # weder Access-Token noch andere Credentials dürfen im Tool-Result auftauchen
    serialized = json.dumps(
        [block.model_dump(mode="json") for block in result], ensure_ascii=False
    )
    assert FAKE_ACCESS_TOKEN not in serialized
    assert "access_token" not in serialized
    assert "@user:server" not in serialized

def test_download_media_uses_real_content_type_and_filename(monkeypatch) -> None:
    response = _FakeMediaResponse(
        chunks=[b"hello world"],
        headers={
            "Content-Type": "text/plain; charset=utf-8",
            "Content-Disposition": "attachment; filename*=UTF-8''bericht.txt",
        },
    )
    _install_media_backend(monkeypatch, response)

    result = _call_download_media(MEDIA_MXC)
    metadata = json.loads(result[0].text)
    assert metadata["filename"] == "bericht.txt"
    assert metadata["mime_type"] == "text/plain; charset=utf-8"
    assert metadata["size"] == len(b"hello world")
    assert result[1].resource.mimeType == "text/plain; charset=utf-8"
    assert base64.b64decode(result[1].resource.blob) == b"hello world"

@pytest.mark.parametrize(
    "mxc",
    [
        "https://evil.example/x",
        "mxc://server",
        "mxc://",
        "mxc:///onlyid",
        "mxc://server/a/b",
        "",
    ],
)
def test_download_media_rejects_invalid_mxc(monkeypatch, mxc: str) -> None:
    session = _install_media_backend(monkeypatch, _FakeMediaResponse(chunks=[b"x"]))

    result = _call_download_media(mxc)

    assert len(result) == 1
    assert result[0].type == "text"
    payload = json.loads(result[0].text)
    assert payload["error"]["code"] == "invalid_mxc"
    assert not any(block.type == "resource" for block in result)
    assert session.requests == []  # kein HTTP-Request bei ungültiger URI

def test_download_media_too_large_via_content_length(monkeypatch) -> None:
    limit = iserv_mcp_server.MAX_MEDIA_BYTES
    response = _FakeMediaResponse(
        chunks=[b"x" * 1024],
        headers={"Content-Length": str(limit + 1), "Content-Type": "image/png"},
    )
    _install_media_backend(monkeypatch, response)

    result = _call_download_media(MEDIA_MXC)

    assert len(result) == 1
    payload = json.loads(result[0].text)
    assert payload["error"]["code"] == "media_too_large"
    assert not any(block.type == "resource" for block in result)  # kein partieller Blob

def test_download_media_too_large_via_stream_without_content_length(
    monkeypatch,
) -> None:
    limit = iserv_mcp_server.MAX_MEDIA_BYTES
    chunk = b"x" * (1024 * 1024)
    response = _FakeMediaResponse(
        chunks=[chunk] * (limit // (1024 * 1024) + 2),
        headers={"Content-Type": "application/octet-stream"},
    )
    _install_media_backend(monkeypatch, response)

    result = _call_download_media(MEDIA_MXC)

    assert len(result) == 1
    payload = json.loads(result[0].text)
    assert payload["error"]["code"] == "media_too_large"
    assert not any(block.type == "resource" for block in result)

def test_download_media_exactly_at_limit_is_allowed(monkeypatch) -> None:
    limit = iserv_mcp_server.MAX_MEDIA_BYTES
    data = bytes(limit)
    response = _FakeMediaResponse(
        chunks=[data],
        headers={
            "Content-Length": str(limit),
            "Content-Type": "application/octet-stream",
        },
    )
    _install_media_backend(monkeypatch, response)

    result = _call_download_media(MEDIA_MXC)

    assert len(result) == 2
    assert json.loads(result[0].text)["size"] == limit
    assert base64.b64decode(result[1].resource.blob) == data

@pytest.mark.parametrize(
    "code", ["authentication_error", "upstream_error", "invalid_iserv_url"]
)
def test_download_media_passes_structured_errors_through(
    monkeypatch, code: str
) -> None:
    class FailingContext:
        def __enter__(self):
            raise IservMcpError("Fehler", code=code)

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(
        iserv_mcp_server, "authenticated_session", lambda: FailingContext()
    )

    result = _call_download_media(MEDIA_MXC)

    assert len(result) == 1
    payload = json.loads(result[0].text)
    assert payload["error"]["code"] == code
    assert not any(block.type == "resource" for block in result)

def _install_real_session_backend(monkeypatch, session: _FakeMediaSession) -> None:
    """Echtes authenticated_session, aber Login/Matrix ohne Netzwerk."""
    monkeypatch.setenv("ISERV_URL", "https://example.test")
    monkeypatch.setenv("ISERV_USERNAME", "user")
    monkeypatch.setenv("ISERV_PASSWORD", "pass")
    monkeypatch.setattr(iserv_mcp_server, "login", lambda *a, **k: None)
    monkeypatch.setattr(
        iserv_mcp_server,
        "authenticate_messenger",
        lambda *a, **k: {"access_token": FAKE_ACCESS_TOKEN, "user_id": "@user:server"},
    )
    monkeypatch.setattr(iserv_mcp_server.requests, "Session", lambda: session)

def test_download_media_upstream_error_from_http_layer(monkeypatch) -> None:
    session = _FakeMediaSession(error=requests.ConnectionError("kaputt"))
    _install_real_session_backend(monkeypatch, session)

    result = _call_download_media(MEDIA_MXC)

    assert len(result) == 1
    payload = json.loads(result[0].text)
    assert payload["error"]["code"] == "upstream_error"
    serialized = json.dumps([b.model_dump(mode="json") for b in result])
    assert FAKE_ACCESS_TOKEN not in serialized

def test_download_media_authentication_error_from_login(monkeypatch) -> None:
    monkeypatch.setenv("ISERV_URL", "https://example.test")
    monkeypatch.setenv("ISERV_USERNAME", "user")
    monkeypatch.setenv("ISERV_PASSWORD", "wrong")

    def failing_login(*_args, **_kwargs):
        raise RuntimeError("login fehlgeschlagen")

    monkeypatch.setattr(iserv_mcp_server, "login", failing_login)

    result = _call_download_media(MEDIA_MXC)

    assert len(result) == 1
    payload = json.loads(result[0].text)
    assert payload["error"]["code"] == "authentication_error"

def test_download_media_http_error_status_is_upstream_error(monkeypatch) -> None:
    response = _FakeMediaResponse(
        error=requests.HTTPError("404 Not Found"),
        headers={},
    )
    session = _FakeMediaSession(response)
    _install_real_session_backend(monkeypatch, session)

    result = _call_download_media(MEDIA_MXC)

    assert len(result) == 1
    payload = json.loads(result[0].text)
    assert payload["error"]["code"] == "upstream_error"

def test_download_media_content_downloads_in_memory_with_size_limit() -> None:
    session = _FakeMediaSession(
        _FakeMediaResponse(
            chunks=[MEDIA_BYTES],
            headers={
                "Content-Type": "image/png",
                "Content-Disposition": "attachment; filename=bild.png",
            },
        )
    )
    auth = {"access_token": FAKE_ACCESS_TOKEN}

    data, content_type, filename = iserv_mcp_server._download_media_content(
        session,
        auth,
        "https://example.test",
        MEDIA_MXC,
        max_bytes=iserv_mcp_server.MAX_MEDIA_BYTES,
    )

    assert data == MEDIA_BYTES
    assert content_type == "image/png"
    assert filename == "bild.png"
    request = session.requests[0]
    assert request["headers"]["Authorization"] == f"Bearer {FAKE_ACCESS_TOKEN}"

def test_download_media_content_quotes_server_and_media_id() -> None:
    session = _FakeMediaSession(
        _FakeMediaResponse(chunks=[b"ok"], headers={"Content-Type": "text/plain"})
    )
    iserv_mcp_server._download_media_content(
        session,
        {"access_token": FAKE_ACCESS_TOKEN},
        "https://example.test",
        "mxc://ex ample.org/a b+c",
        max_bytes=1024,
    )
    assert session.requests[0]["url"] == (
        "https://example.test/_matrix/media/v3/download/ex%20ample.org/a%20b%2Bc"
    )

# ---------------------------------------------------------------------------
# End-to-End: lokal gestartete Server-Instanz (HTTP) + simuliertes Backend
# ---------------------------------------------------------------------------

def test_download_media_end_to_end_over_local_http(monkeypatch) -> None:
    """Startet den echten MCP-Server lokal (plain HTTP) mit simuliertem
    iServ-Backend und prüft download_media über echtes MCP-over-HTTP."""
    e2e_token = "e2e-bearer-token-for-local-test"
    port = _free_port()

    def fake_get(self, url: str, **kwargs: Any) -> _FakeMediaResponse:
        media_id = url.rsplit("/", 1)[1]
        if media_id == "ok":
            return _FakeMediaResponse(
                chunks=[MEDIA_BYTES[:7], MEDIA_BYTES[7:]],
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Disposition": 'attachment; filename="e2e.bin"',
                },
            )
        if media_id == "big-header":
            return _FakeMediaResponse(
                headers={
                    "Content-Length": str(iserv_mcp_server.MAX_MEDIA_BYTES + 1),
                    "Content-Type": "application/octet-stream",
                },
            )
        if media_id == "big-stream":
            chunk = b"x" * (1024 * 1024)
            return _FakeMediaResponse(
                chunks=[chunk]
                * (iserv_mcp_server.MAX_MEDIA_BYTES // (1024 * 1024) + 2),
                headers={"Content-Type": "application/octet-stream"},
            )
        if media_id == "upstream":
            return _FakeMediaResponse(
                error=requests.HTTPError("500 Server Error")
            )
        return _FakeMediaResponse(error=requests.HTTPError("404"))

    monkeypatch.setattr(_FakeMediaSession, "get", fake_get)
    # echtes authenticated_session, damit die Fehler-Mapping
    # (RequestException -> upstream_error) greift wie im Produktivbetrieb
    _install_real_session_backend(monkeypatch, _FakeMediaSession())

    config = uvicorn.Config(
        iserv_mcp_server.BearerTokenMiddleware(
            iserv_mcp_server.mcp.streamable_http_app(), e2e_token
        ),
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.1)
    assert server.started, "lokaler uvicorn-Server ist nicht gestartet"

    async def run_client() -> None:
        url = f"http://127.0.0.1:{port}/mcp"
        headers = {"Authorization": f"Bearer {e2e_token}"}
        async with streamablehttp_client(url, headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()

                tools = await session.list_tools()
                tool = next(
                    t for t in tools.tools if t.name == "download_media"
                )
                assert "metadata AND the full content" in (tool.description or "")

                # gültige mxc-URI: Text-Block + EmbeddedResource, byte-identisch
                result = await session.call_tool(
                    "download_media", {"mxc": MEDIA_MXC.replace("AbCdEf", "ok")}
                )
                blocks = result.content
                assert len(blocks) == 2
                assert blocks[0].type == "text" and blocks[1].type == "resource"
                metadata = json.loads(blocks[0].text)
                assert metadata == {
                    "mxc": "mxc://server/ok",
                    "filename": "e2e.bin",
                    "mime_type": "application/octet-stream",
                    "size": len(MEDIA_BYTES),
                }
                resource = blocks[1].resource
                assert str(resource.uri) == "mxc://server/ok"
                assert resource.mimeType == "application/octet-stream"
                assert base64.b64decode(resource.blob) == MEDIA_BYTES

                serialized = json.dumps(
                    [b.model_dump(mode="json") for b in blocks], ensure_ascii=False
                )
                assert FAKE_ACCESS_TOKEN not in serialized
                assert e2e_token not in serialized
                assert "access_token" not in serialized

                # ungültige mxc-URI
                result = await session.call_tool(
                    "download_media", {"mxc": "https://evil.example/x"}
                )
                assert len(result.content) == 1
                assert (
                    json.loads(result.content[0].text)["error"]["code"] == "invalid_mxc"
                )
                assert not any(b.type == "resource" for b in result.content)

                # > 10 MiB (Content-Length und Stream): media_too_large, kein Blob
                for media_id in ("big-header", "big-stream"):
                    result = await session.call_tool(
                        "download_media", {"mxc": f"mxc://server/{media_id}"}
                    )
                    assert len(result.content) == 1
                    assert (
                        json.loads(result.content[0].text)["error"]["code"]
                        == "media_too_large"
                    )
                    assert not any(b.type == "resource" for b in result.content)

                # Upstream-Fehler
                result = await session.call_tool(
                    "download_media", {"mxc": "mxc://server/upstream"}
                )
                assert len(result.content) == 1
                assert (
                    json.loads(result.content[0].text)["error"]["code"]
                    == "upstream_error"
                )
                assert FAKE_ACCESS_TOKEN not in json.dumps(
                    [b.model_dump(mode="json") for b in result.content]
                )

    try:
        asyncio.run(run_client())
    finally:
        server.should_exit = True
        thread.join(timeout=10)
