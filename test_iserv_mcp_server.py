from __future__ import annotations

import asyncio
from datetime import datetime, timezone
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
        "iserv_messages",
        "iserv_get_unread_messages",
        "iserv_download_media",
        "iserv_extract_media_text",
    }
    assert tools["iserv_messages"].inputSchema["required"] == ["room_ids"]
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
    payload = "\n".join(block.text for block in result)
    assert '"unread_available": true' in payload
    assert '"unread_count": 1' in payload
    assert '"current_date": "' in payload


def test_missing_credentials_are_reported_as_structured_errors(monkeypatch) -> None:
    monkeypatch.delenv("ISERV_URL", raising=False)
    monkeypatch.delenv("ISERV_USERNAME", raising=False)
    monkeypatch.delenv("ISERV_PASSWORD", raising=False)
    result = asyncio.run(iserv_mcp_server.mcp.call_tool("iserv_list_rooms", {}))
    assert "missing_iserv_url" in result[0].text


def test_messages_rejects_empty_room_ids() -> None:
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool("iserv_messages", {"room_ids": []})
    )
    assert "invalid_room_ids" in result[0].text


def test_messages_rejects_blank_room_ids() -> None:
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "iserv_messages", {"room_ids": ["!ok:server", "   "]}
        )
    )
    assert "invalid_room_ids" in result[0].text


def test_messages_rejects_invalid_timestamps() -> None:
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "iserv_messages",
            {"room_ids": ["!ok:server"], "since": "2026-01-01T00:00:00"},
        )
    )
    assert "invalid_timestamp" in result[0].text

    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "iserv_messages",
            {"room_ids": ["!ok:server"], "since": "gar kein zeitstempel"},
        )
    )
    assert "invalid_timestamp" in result[0].text

    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "iserv_messages",
            {
                "room_ids": ["!ok:server"],
                "since": "2026-01-02T00:00:00+00:00",
                "until": "2026-01-01T00:00:00+00:00",
            },
        )
    )
    assert "invalid_timestamp_range" in result[0].text


def test_messages_single_room_returns_one_per_room_entry(monkeypatch) -> None:
    _mock_messenger(monkeypatch)
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "iserv_messages", {"room_ids": ["!raum:server"]}
        )
    )
    payload = "\n".join(block.text for block in result)
    assert '"room_id": "!raum:server"' in payload
    assert "Nachricht aus !raum:server" in payload
    assert "invalid_room" not in payload


def test_messages_multiple_rooms_keep_per_room_errors(monkeypatch) -> None:
    _mock_messenger(monkeypatch, failing_room_ids={"!kaputt:server"})
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "iserv_messages",
            {"room_ids": ["!a:server", "!kaputt:server", "!b:server"]},
        )
    )
    payload = "\n".join(block.text for block in result)
    assert '"room_id": "!a:server"' in payload
    assert '"room_id": "!kaputt:server"' in payload
    assert '"room_id": "!b:server"' in payload
    assert '"code": "invalid_room"' in payload
    assert "Kein Raum gefunden: !kaputt:server" in payload
    assert "Nachricht aus !a:server" in payload
    assert "Nachricht aus !b:server" in payload


def test_messages_passes_parsed_time_window(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    _mock_messenger(monkeypatch, captured=captured)
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "iserv_messages",
            {
                "room_ids": ["!raum:server"],
                "since": "2026-01-01T00:00:00+01:00",
                "until": "2026-01-02T00:00:00Z",
            },
        )
    )
    assert "invalid" not in result[0].text
    assert captured["since"] == datetime(2025, 12, 31, 23, 0, tzinfo=timezone.utc)
    assert captured["until"] == datetime(2026, 1, 2, 0, 0, tzinfo=timezone.utc)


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


def _mock_messenger(
    monkeypatch,
    *,
    failing_room_ids: set[str] | None = None,
    captured: dict[str, Any] | None = None,
) -> None:
    """Replace the iServ session with an in-memory fake (no network)."""
    failing = set(failing_room_ids or ())

    def fake_find_room_by_id(
        session: Any, auth: dict[str, str], base_url: str, room_id: str
    ) -> tuple[str, str]:
        if room_id in failing:
            raise ValueError(f"Kein Raum gefunden: {room_id}")
        return (f"Raum {room_id}", room_id)

    def fake_get_last_messages(
        session: Any,
        auth: dict[str, str],
        base_url: str,
        room: tuple[str, str],
        since: Any,
        until: Any,
    ) -> list[dict[str, Any]]:
        if captured is not None:
            captured["since"] = since
            captured["until"] = until
        return [
            {
                "room_id": room[1],
                "room_name": room[0],
                "sender": "@user:server",
                "body": f"Nachricht aus {room[1]}",
                "sent_at": "2026-01-01T12:00:00+00:00",
                "event_id": "$event",
            }
        ]

    monkeypatch.setattr(
        iserv_mcp_server,
        "authenticated_session",
        lambda: _context_manager(object(), {}, "https://example.test"),
    )
    monkeypatch.setattr(iserv_mcp_server, "find_room_by_id", fake_find_room_by_id)
    monkeypatch.setattr(iserv_mcp_server, "get_last_messages", fake_get_last_messages)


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
