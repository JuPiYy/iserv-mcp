from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

import iserv_mcp_server
from iserv_mcp_server import IservMcpError


def test_tool_schemas_are_read_only() -> None:
    tools = {tool.name: tool for tool in asyncio.run(iserv_mcp_server.mcp.list_tools())}
    assert set(tools) == {
        "iserv_get_situational_context",
        "iserv_list_rooms",
        "iserv_get_room_messages",
        "iserv_get_rooms_messages",
        "iserv_get_unread_messages",
        "iserv_download_media",
        "iserv_extract_media_text",
    }
    assert tools["iserv_get_room_messages"].inputSchema["required"] == ["room_id"]
    assert tools["iserv_get_rooms_messages"].inputSchema["required"] == ["room_ids"]
    assert not any(name.startswith(("send", "mark", "write", "delete")) for name in tools)


def test_situational_context_has_clock_and_unread_status(monkeypatch) -> None:
    monkeypatch.setattr(
        iserv_mcp_server,
        "authenticated_session",
        lambda: _context_manager(
            object(), {}, "https://example.test", unread=[{"event_id": "$1"}]
        ),
    )
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool("iserv_get_situational_context", {})
    )
    payload = result[0].text
    assert '"unread_available": true' in payload
    assert '"unread_count": 1' in payload
    assert '"current_date": "' in payload


def test_missing_credentials_are_reported_as_structured_errors(monkeypatch) -> None:
    monkeypatch.delenv("ISERV_URL", raising=False)
    monkeypatch.delenv("ISERV_USERNAME", raising=False)
    monkeypatch.delenv("ISERV_PASSWORD", raising=False)
    result = asyncio.run(iserv_mcp_server.mcp.call_tool("iserv_list_rooms", {}))
    assert "missing_iserv_url" in result[0].text


def test_room_messages_validate_inputs() -> None:
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "iserv_get_room_messages", {"room_id": "", "since": None, "until": None}
        )
    )
    assert "invalid_room_id" in result[0].text


def test_media_limits_are_bounded() -> None:
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "iserv_extract_media_text",
            {"mxc": "mxc://server/id", "max_bytes": 0},
        )
    )
    assert "invalid_max_bytes" in result[0].text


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


def _context_manager(
    session: Any,
    auth: dict[str, str],
    base_url: str,
    *,
    unread: list[dict[str, Any]] | None = None,
):
    class Context:
        def __enter__(self):
            if unread is not None:
                original = iserv_mcp_server.get_unread_messages
                iserv_mcp_server.get_unread_messages = (
                    lambda *_args, **_kwargs: unread
                )
                self.original = original
            return session, auth, base_url

        def __exit__(self, *_args):
            if hasattr(self, "original"):
                iserv_mcp_server.get_unread_messages = self.original

    return Context()
