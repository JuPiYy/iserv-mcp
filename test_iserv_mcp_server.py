from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import requests
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.fastmcp import FastMCP
from mcp.types import BlobResourceContents, EmbeddedResource, TextContent

import iserv_mcp.server as iserv_mcp_server
import iserv_mcp.messenger as iserv_messenger_rooms
from iserv_mcp.server import IservMcpError


NOW = datetime(2026, 11, 19, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _reset_iserv_session_cache():
    """The upstream session cache is process-global (issue #17): reset it
    around every test so the tests stay isolated from each other."""
    iserv_mcp_server.reset_session_cache()
    yield
    iserv_mcp_server.reset_session_cache()


def _call_tool(name: str, arguments: dict[str, Any]) -> Any:
    result = asyncio.run(iserv_mcp_server.mcp.call_tool(name, arguments))
    parsed = [json.loads(block.text) for block in result]
    return parsed[0] if len(parsed) == 1 else parsed


def _call_tool_list(name: str, arguments: dict[str, Any]) -> list[Any]:
    """Call a tool that returns a list; one content block per list element."""
    result = asyncio.run(iserv_mcp_server.mcp.call_tool(name, arguments))
    return [json.loads(block.text) for block in result]


def _call_tool_text(name: str, arguments: dict[str, Any]) -> str:
    result = asyncio.run(iserv_mcp_server.mcp.call_tool(name, arguments))
    return "\n".join(block.text for block in result)


def _ts(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _event(
    event_id: str,
    sent_at: datetime,
    sender: str = "@user:server",
    body: str = "Hallo",
    content_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    content: dict[str, Any] = {"msgtype": "m.text", "body": body}
    if content_extra:
        content.update(content_extra)
    return {
        "type": "m.room.message",
        "event_id": event_id,
        "sender": sender,
        "origin_server_ts": _ts(sent_at),
        "content": content,
    }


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


def test_messages_single_room_returns_one_per_room_entry(monkeypatch) -> None:
    _mock_messenger(monkeypatch)
    payload = _call_tool_list("messages", {"room_ids": ["!raum:server"]})
    assert len(payload) == 1
    entry = payload[0]
    assert entry["room_id"] == "!raum:server"
    assert entry["room_name"] == "Raum !raum:server"
    assert "error" not in entry
    assert len(entry["messages"]) == 1
    message = entry["messages"][0]
    assert set(message) == {"sender", "body", "sent_at"}
    assert message["body"] == "Nachricht aus !raum:server"
    assert message["sent_at"].endswith("Z")


def test_messages_multiple_rooms_keep_per_room_errors(monkeypatch) -> None:
    _mock_messenger(monkeypatch, failing_room_ids={"!kaputt:server"})
    payload = _call_tool_list(
        "messages",
        {"room_ids": ["!a:server", "!kaputt:server", "!b:server"]},
    )
    assert [entry["room_id"] for entry in payload] == [
        "!a:server",
        "!kaputt:server",
        "!b:server",
    ]
    broken = payload[1]
    assert broken["messages"] == []
    assert broken["error"]["code"] == "invalid_room"
    assert "Kein Raum gefunden: !kaputt:server" in broken["error"]["message"]
    assert payload[0]["messages"][0]["body"] == "Nachricht aus !a:server"
    assert payload[2]["messages"][0]["body"] == "Nachricht aus !b:server"
    for entry in (payload[0], payload[2]):
        assert set(entry["messages"][0]) == {"sender", "body", "sent_at"}


def test_messages_resolves_room_list_once_for_all_room_ids(monkeypatch) -> None:
    """Issue #19: N room_ids -> exactly ONE room-list resolution (one sync)."""
    resolve_calls: list[int] = []

    def fake_list_rooms_by_id(
        session: Any, auth: dict[str, str], base_url: str
    ) -> dict[str, tuple[str, str]]:
        resolve_calls.append(1)
        return {
            "!a:server": ("Raum A", "!a:server"),
            "!b:server": ("Raum B", "!b:server"),
        }

    def fake_get_last_messages(
        session: Any,
        auth: dict[str, str],
        base_url: str,
        room: tuple[str, str],
        since: Any,
        until: Any,
        window_hours: float = 24.0,
        **_kwargs: Any,
    ) -> list[dict[str, Any]]:
        return [
            {
                "sender": "@user:server",
                "body": f"Nachricht aus {room[1]}",
                "sent_at": "2026-01-01T12:00:00Z",
            }
        ]

    monkeypatch.setattr(
        iserv_mcp_server,
        "authenticated_session",
        lambda: _context_manager(object(), {}, "https://example.test"),
    )
    monkeypatch.setattr(iserv_mcp_server, "list_rooms_by_id", fake_list_rooms_by_id)
    monkeypatch.setattr(iserv_mcp_server, "get_last_messages", fake_get_last_messages)

    payload = _call_tool_list(
        "messages",
        {"room_ids": ["!a:server", "!unbekannt:server", "!b:server"]},
    )

    assert len(resolve_calls) == 1  # one sync for all room_ids, not one per room
    assert [entry["room_id"] for entry in payload] == [
        "!a:server",
        "!unbekannt:server",
        "!b:server",
    ]
    assert payload[0]["room_name"] == "Raum A"
    assert payload[0]["messages"][0]["body"] == "Nachricht aus !a:server"
    assert payload[1]["room_name"] is None
    assert payload[1]["messages"] == []
    assert payload[1]["error"]["code"] == "invalid_room"
    assert "Kein Raum gefunden: !unbekannt:server" in payload[1]["error"]["message"]
    assert payload[2]["room_name"] == "Raum B"
    assert payload[2]["messages"][0]["body"] == "Nachricht aus !b:server"


def test_messages_passes_parsed_time_window(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    _mock_messenger(monkeypatch, captured=captured)

    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool(
            "messages",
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
    assert captured["window_hours"] == 24.0


def test_messages_without_time_params_passes_default_window(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    _mock_messenger(monkeypatch, captured=captured)
    payload = _call_tool("messages", {"room_ids": ["!raum:server"]})
    assert "invalid" not in json.dumps(payload)
    # ohne explizite since/until: Default-Fenster (24h) wird im Backend angewendet
    assert captured["since"] is None
    assert captured["until"] is None
    assert captured["window_hours"] == 24.0


def test_messages_custom_window_hours_is_passed_through(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    _mock_messenger(monkeypatch, captured=captured)
    _call_tool(
        "messages", {"room_ids": ["!raum:server"], "window_hours": 2}
    )
    assert captured["window_hours"] == 2.0


def test_unread_messages_passes_window_and_returns_room_objects(
    monkeypatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_get_unread_messages(
        session: Any,
        auth: dict[str, str],
        base_url: str,
        since: Any = None,
        until: Any = None,
        window_hours: float = 24.0,
    ) -> list[dict[str, Any]]:
        captured.update(since=since, until=until, window_hours=window_hours)
        return [
            {
                "room_id": "!a:server",
                "room_name": "Raum A",
                "messages": [
                    {
                        "sender": "Max",
                        "body": "hi",
                        "sent_at": "2026-11-19T10:00:00Z",
                    }
                ],
            }
        ]

    monkeypatch.setattr(
        iserv_mcp_server,
        "authenticated_session",
        lambda: _context_manager(object(), {}, "https://example.test"),
    )
    monkeypatch.setattr(
        iserv_mcp_server, "get_unread_messages", fake_get_unread_messages
    )

    payload = _call_tool_list("unread_messages", {})
    assert captured == {"since": None, "until": None, "window_hours": 24.0}
    assert payload[0]["room_id"] == "!a:server"
    assert payload[0]["room_name"] == "Raum A"
    assert set(payload[0]["messages"][0]) == {"sender", "body", "sent_at"}

    payload = _call_tool_list(
        "unread_messages",
        {"since": "2026-11-18T00:00:00Z", "window_hours": 6},
    )
    assert captured["since"] == datetime(2026, 11, 18, tzinfo=timezone.utc)
    assert captured["until"] is None
    assert captured["window_hours"] == 6.0
    assert payload[0]["messages"][0]["sent_at"] == "2026-11-19T10:00:00Z"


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
# Tests auf Ebene von iserv_messenger_rooms (simuliertes Matrix-Backend)
# ---------------------------------------------------------------------------


def test_format_utc_timestamp_uses_z_suffix() -> None:
    berlin = timezone(timedelta(hours=1))
    value = datetime(2026, 11, 19, 8, 14, 14, tzinfo=berlin)
    assert iserv_messenger_rooms.format_utc_timestamp(value) == "2026-11-19T07:14:14Z"


def test_resolve_time_window_applies_default_only_without_explicit_bounds() -> None:
    since, until = iserv_messenger_rooms.resolve_time_window(
        None, None, 24, now=NOW
    )
    assert since == NOW - timedelta(hours=24)
    assert until is None

    explicit_since = NOW - timedelta(hours=48)
    since, until = iserv_messenger_rooms.resolve_time_window(
        explicit_since, None, 24, now=NOW
    )
    assert since == explicit_since
    assert until is None

    explicit_until = NOW + timedelta(hours=1)
    since, until = iserv_messenger_rooms.resolve_time_window(
        None, explicit_until, 24, now=NOW
    )
    assert since is None
    assert until == explicit_until

    since, until = iserv_messenger_rooms.resolve_time_window(
        None, None, 0, now=NOW
    )
    assert since is None
    assert until is None


def test_resolve_time_window_rejects_invalid_input() -> None:
    with pytest.raises(ValueError):
        iserv_messenger_rooms.resolve_time_window(None, None, -1)
    with pytest.raises(ValueError):
        iserv_messenger_rooms.resolve_time_window(None, None, "abc")
    with pytest.raises(ValueError):
        iserv_messenger_rooms.resolve_time_window(datetime(2026, 1, 1), None)
    with pytest.raises(ValueError):
        iserv_messenger_rooms.resolve_time_window(NOW, NOW)


def test_message_from_event_returns_only_slim_fields() -> None:
    message = iserv_messenger_rooms.message_from_event(_event("$1", NOW))
    assert set(message) == {"sender", "body", "sent_at"}
    assert message["sender"] == "@user:server"
    assert message["body"] == "Hallo"
    assert message["sent_at"] == "2026-11-19T12:00:00Z"


def test_message_from_event_resolves_display_names() -> None:
    message = iserv_messenger_rooms.message_from_event(
        _event("$1", NOW), {"@user:server": "Max Mustermann"}
    )
    assert message["sender"] == "Max Mustermann"


def test_message_from_event_ignores_non_message_events() -> None:
    assert (
        iserv_messenger_rooms.message_from_event(
            {"type": "m.room.name", "content": {"name": "x"}}
        )
        is None
    )


def test_message_from_event_event_id_only_when_needed_for_reply() -> None:
    message = iserv_messenger_rooms.message_from_event(_event("$1", NOW))
    assert "event_id" not in message
    message = iserv_messenger_rooms.message_from_event(
        _event("$1", NOW), include_event_id=True
    )
    assert message["event_id"] == "$1"


def test_message_from_event_reply_carries_reply_to_reference() -> None:
    event = _event(
        "$c",
        NOW,
        body="> <@user:server> Original\n\nAntwort",
        content_extra={"m.relates_to": {"m.in_reply_to": {"event_id": "$p"}}},
    )
    message = iserv_messenger_rooms.message_from_event(event)
    assert message["reply_to"] == {"event_id": "$p"}
    assert "event_id" not in message
    assert message["body"] == "Antwort"


def test_message_from_event_media_block_is_slim() -> None:
    event = _event(
        "$m",
        NOW,
        content_extra={
            "msgtype": "m.image",
            "url": "mxc://server/abc",
            "filename": "bild.png",
            "info": {"mimetype": "image/png", "size": 123},
        },
    )
    media = iserv_messenger_rooms.message_from_event(event)["media"]
    assert set(media) == {"mxc_url", "filename", "mimetype", "size", "download_url"}
    assert media["mxc_url"] == "mxc://server/abc"
    assert media["filename"] == "bild.png"
    assert media["mimetype"] == "image/png"


def test_message_from_event_handles_defective_media_fields() -> None:
    no_mxc = _event("$b", NOW, content_extra={"url": "https://evil.example/x"})
    assert "media" not in iserv_messenger_rooms.message_from_event(no_mxc)

    partial = _event(
        "$p2",
        NOW,
        content_extra={"msgtype": "m.file", "url": "mxc://server/x", "info": "kaputt"},
    )
    media = iserv_messenger_rooms.message_from_event(partial)["media"]
    assert media["mxc_url"] == "mxc://server/x"
    assert "mimetype" not in media
    assert "size" not in media
    assert media["filename"] == "Hallo"  # Fallback auf body


def test_latest_message_sent_at_is_utc_z() -> None:
    room_data = {"timeline": {"events": [_event("$1", NOW)]}}
    assert (
        iserv_messenger_rooms.latest_message_sent_at(room_data)
        == "2026-11-19T12:00:00Z"
    )


def _install_room_backend(monkeypatch, chunks: list[dict[str, Any]]) -> list[str]:
    calls: list[str] = []

    def fake_matrix_get(
        session: Any, base_url: str, auth: dict[str, str], path: str, **kwargs: Any
    ) -> dict[str, Any]:
        calls.append(path)
        index = len(calls) - 1
        return chunks[index] if index < len(chunks) else {"chunk": [], "end": None}

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)
    monkeypatch.setattr(
        iserv_messenger_rooms, "resolve_display_names", lambda *a, **k: {}
    )
    monkeypatch.setattr(iserv_messenger_rooms, "resolve_replies", lambda *a, **k: None)
    return calls


def test_get_last_messages_default_window_filters_and_stops_pagination(
    monkeypatch,
) -> None:
    recent = _event("$new", NOW - timedelta(hours=1), body="neu")
    edge = _event("$edge", NOW - timedelta(hours=24), body="genau an der Grenze")
    old = _event("$old", NOW - timedelta(hours=25), body="alt")
    chunks = [
        {"chunk": [recent, edge, old], "end": "t2"},
        {"chunk": [_event("$older", NOW - timedelta(hours=30))], "end": "t3"},
    ]
    calls = _install_room_backend(monkeypatch, chunks)

    messages = iserv_messenger_rooms.get_last_messages(
        None, {}, "https://matrix", ("Raum", "!r:server"), now=NOW
    )

    assert len(calls) == 1  # Paginierung stoppt an der Untergrenze
    assert [m["body"] for m in messages] == ["neu", "genau an der Grenze"]
    for message in messages:
        assert set(message) == {"sender", "body", "sent_at"}
        assert message["sent_at"].endswith("Z")


def test_get_last_messages_explicit_since_overrides_default_window(
    monkeypatch,
) -> None:
    recent = _event("$new", NOW - timedelta(hours=1), body="neu")
    old = _event("$old", NOW - timedelta(hours=25), body="alt")
    chunks = [
        {"chunk": [recent, old], "end": "t2"},
        {
            "chunk": [_event("$older", NOW - timedelta(hours=49), body="sehr alt")],
            "end": None,
        },
    ]
    calls = _install_room_backend(monkeypatch, chunks)

    messages = iserv_messenger_rooms.get_last_messages(
        None,
        {},
        "https://matrix",
        ("Raum", "!r:server"),
        since=NOW - timedelta(hours=48),
        now=NOW,
    )

    assert len(calls) == 2
    assert [m["body"] for m in messages] == ["neu", "alt"]


def test_get_last_messages_explicit_until_only_disables_default_window(
    monkeypatch,
) -> None:
    old = _event("$old", NOW - timedelta(hours=100), body="alt")
    chunks = [{"chunk": [old], "end": None}]
    calls = _install_room_backend(monkeypatch, chunks)

    messages = iserv_messenger_rooms.get_last_messages(
        None,
        {},
        "https://matrix",
        ("Raum", "!r:server"),
        until=NOW + timedelta(hours=1),
        now=NOW,
    )

    assert len(calls) == 1
    assert [m["body"] for m in messages] == ["alt"]


def test_get_last_messages_until_bound_is_exclusive(monkeypatch) -> None:
    at_until = _event("$u", NOW, body="genau bis")
    before = _event("$b", NOW - timedelta(hours=1), body="drin")
    chunks = [{"chunk": [at_until, before], "end": None}]
    _install_room_backend(monkeypatch, chunks)

    messages = iserv_messenger_rooms.get_last_messages(
        None,
        {},
        "https://matrix",
        ("Raum", "!r:server"),
        until=NOW,
        now=NOW + timedelta(hours=2),
    )

    assert [m["body"] for m in messages] == ["drin"]


def test_get_last_messages_marks_event_id_only_for_reply_referenced(
    monkeypatch,
) -> None:
    parent = _event("$p", NOW - timedelta(hours=2), body="Original")
    child = _event(
        "$c",
        NOW - timedelta(hours=1),
        body="> <@user:server> Original\n\nAntwort",
        content_extra={"m.relates_to": {"m.in_reply_to": {"event_id": "$p"}}},
    )
    chunks = [{"chunk": [child, parent], "end": None}]
    _install_room_backend(monkeypatch, chunks)

    messages = iserv_messenger_rooms.get_last_messages(
        None, {}, "https://matrix", ("Raum", "!r:server"), now=NOW
    )

    by_body = {m["body"]: m for m in messages}
    assert by_body["Antwort"]["reply_to"] == {"event_id": "$p"}
    assert "event_id" not in by_body["Antwort"]
    assert by_body["Original"]["event_id"] == "$p"


# ---------------------------------------------------------------------------
# issue #23: faster message pagination (large page limit, sequential pages)
# ---------------------------------------------------------------------------


def _install_paginating_backend(
    monkeypatch, chunks: list[dict[str, Any]]
) -> tuple[list[str], list[dict[str, Any]]]:
    """Fake matrix_get that returns the chunks in order and records params."""
    calls: list[str] = []
    params_seen: list[dict[str, Any]] = []

    def fake_matrix_get(
        session: Any, base_url: str, auth: dict[str, str], path: str, **kwargs: Any
    ) -> dict[str, Any]:
        calls.append(path)
        params_seen.append(dict(kwargs.get("params") or {}))
        index = len(calls) - 1
        return chunks[index] if index < len(chunks) else {"chunk": [], "end": None}

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)
    monkeypatch.setattr(
        iserv_messenger_rooms, "resolve_display_names", lambda *a, **k: {}
    )
    monkeypatch.setattr(iserv_messenger_rooms, "resolve_replies", lambda *a, **k: None)
    return calls, params_seen


def test_get_last_messages_uses_large_page_limit(monkeypatch) -> None:
    """Pagination requests MESSAGES_PAGE_LIMIT events per /messages call."""
    calls, params_seen = _install_paginating_backend(
        monkeypatch, [{"chunk": [], "end": None}]
    )

    iserv_messenger_rooms.get_last_messages(
        None, {}, "https://matrix", ("Raum", "!r:server"), window_hours=0, now=NOW
    )

    assert len(calls) == 1
    assert calls[0].endswith("/rooms/!r:server/messages")
    assert params_seen[0]["limit"] == iserv_messenger_rooms.MESSAGES_PAGE_LIMIT
    assert iserv_messenger_rooms.MESSAGES_PAGE_LIMIT == 1000
    assert params_seen[0]["dir"] == "b"
    assert "from" not in params_seen[0]  # first page has no "from" token


def test_get_last_messages_full_history_needs_few_requests(monkeypatch) -> None:
    """Issue #23: a 5000-event room is fetched in ceil(5000/1000)=5 data
    pages (+1 terminating empty page) instead of 50 pages with limit=100."""
    total = 5000
    page = iserv_messenger_rooms.MESSAGES_PAGE_LIMIT
    chunks: list[dict[str, Any]] = []
    for p in range(total // page):
        start = total - (p + 1) * page  # [start, start+page) = page indices
        # dir=b returns newest first: event i is newer the larger i is
        events = [
            _event(f"$e{i}", NOW - timedelta(seconds=total - i), body=f"m{i}")
            for i in range(start + page - 1, start - 1, -1)
        ]
        chunks.append({"chunk": events, "end": f"t{start}"})

    calls, params_seen = _install_paginating_backend(monkeypatch, chunks)

    messages = iserv_messenger_rooms.get_last_messages(
        None, {}, "https://matrix", ("Raum", "!r:server"), window_hours=0, now=NOW
    )

    data_pages = total // page
    assert len(calls) == data_pages + 1  # 5 data pages + 1 terminating empty page
    assert all(p["limit"] == page for p in params_seen)
    # pages are chained via the previous page's "end" token
    assert "from" not in params_seen[0]
    for i in range(1, len(params_seen)):
        assert params_seen[i]["from"] == chunks[i - 1]["end"]
    # legacy limit=100 would have needed 50 data pages + 1
    assert len(calls) < total // iserv_messenger_rooms.LEGACY_MESSAGES_PAGE_LIMIT
    assert len(messages) == total
    assert messages[0]["body"] == f"m{total - 1}"  # newest first
    assert messages[-1]["body"] == "m0"


def test_get_last_messages_http400_on_large_limit_falls_back_once(
    monkeypatch,
) -> None:
    """A server rejecting limit=1000 with 400 gets one retry with limit=100."""

    class _Resp:
        status_code = 400

    params_seen: list[dict[str, Any]] = []

    def fake_matrix_get(
        session: Any, base_url: str, auth: dict[str, str], path: str, **kwargs: Any
    ) -> dict[str, Any]:
        params = dict(kwargs.get("params") or {})
        params_seen.append(params)
        if params.get("limit") == iserv_messenger_rooms.MESSAGES_PAGE_LIMIT:
            error = requests.HTTPError("400 Client Error")
            error.response = _Resp()
            raise error
        return {
            "chunk": [_event("$e1", NOW - timedelta(hours=1), body="alt")],
            "end": None,
        }

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)
    monkeypatch.setattr(
        iserv_messenger_rooms, "resolve_display_names", lambda *a, **k: {}
    )
    monkeypatch.setattr(iserv_messenger_rooms, "resolve_replies", lambda *a, **k: None)

    messages = iserv_messenger_rooms.get_last_messages(
        None, {}, "https://matrix", ("Raum", "!r:server"), window_hours=0, now=NOW
    )

    assert [p["limit"] for p in params_seen] == [
        iserv_messenger_rooms.MESSAGES_PAGE_LIMIT,
        iserv_messenger_rooms.LEGACY_MESSAGES_PAGE_LIMIT,
    ]
    assert [m["body"] for m in messages] == ["alt"]


def test_get_last_messages_reraises_non_400_and_late_page_errors(
    monkeypatch,
) -> None:
    """Non-400 errors and 400s on later pages (from-token set) are NOT
    swallowed by the fallback."""

    class _Resp:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

    def make_fake(status_code: int, fail_on_from: bool):
        def fake_matrix_get(
            session: Any, base_url: str, auth: dict[str, str], path: str, **kwargs: Any
        ) -> dict[str, Any]:
            params = dict(kwargs.get("params") or {})
            if (params.get("from") is not None) == fail_on_from:
                error = requests.HTTPError(f"{status_code} error")
                error.response = _Resp(status_code)
                raise error
            if params.get("from") is None:
                return {
                    "chunk": [_event("$e1", NOW - timedelta(hours=1), body="neu")],
                    "end": "t1",
                }
            return {"chunk": [], "end": None}

        return fake_matrix_get

    monkeypatch.setattr(
        iserv_messenger_rooms, "resolve_display_names", lambda *a, **k: {}
    )
    monkeypatch.setattr(iserv_messenger_rooms, "resolve_replies", lambda *a, **k: None)

    # 500 on the first page: propagates (no fallback for non-400)
    monkeypatch.setattr(
        iserv_messenger_rooms, "matrix_get", make_fake(500, fail_on_from=False)
    )
    with pytest.raises(requests.HTTPError):
        iserv_messenger_rooms.get_last_messages(
            None, {}, "https://matrix", ("Raum", "!r:server"), window_hours=0, now=NOW
        )

    # 400 on a LATER page (from token set): propagates, no retry
    monkeypatch.setattr(
        iserv_messenger_rooms, "matrix_get", make_fake(400, fail_on_from=True)
    )
    with pytest.raises(requests.HTTPError):
        iserv_messenger_rooms.get_last_messages(
            None, {}, "https://matrix", ("Raum", "!r:server"), window_hours=0, now=NOW
        )


def _install_sync_backend(monkeypatch, sync_data: dict[str, Any]) -> list[str]:
    calls: list[str] = []

    def fake_matrix_get(
        session: Any, base_url: str, auth: dict[str, str], path: str, **kwargs: Any
    ) -> dict[str, Any]:
        calls.append(path)
        return sync_data

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)
    monkeypatch.setattr(
        iserv_messenger_rooms, "resolve_display_names", lambda *a, **k: {}
    )
    monkeypatch.setattr(iserv_messenger_rooms, "resolve_replies", lambda *a, **k: None)
    return calls


def _sync_room(name: str, events: list[dict[str, Any]], count: int) -> dict[str, Any]:
    return {
        "unread_notifications": {"notification_count": count},
        "state": {
            "events": [
                {"type": "m.room.name", "state_key": "", "content": {"name": name}}
            ]
        },
        "timeline": {"events": events},
        "account_data": {"events": []},
    }


def test_get_unread_messages_groups_by_room_and_applies_default_window(
    monkeypatch,
) -> None:
    sync = {
        "rooms": {
            "join": {
                "!a:server": _sync_room(
                    "Raum A",
                    [_event("$a1", NOW - timedelta(hours=2), body="neu")],
                    1,
                ),
                "!b:server": _sync_room(
                    "Raum B",
                    [_event("$b1", NOW - timedelta(hours=30), body="alt")],
                    1,
                ),
            }
        }
    }
    _install_sync_backend(monkeypatch, sync)

    rooms = iserv_messenger_rooms.get_unread_messages(
        None, {"user_id": "@me:server"}, "https://matrix", now=NOW
    )

    assert len(rooms) == 1  # Raum B liegt komplett außerhalb des Default-Fensters
    assert rooms[0]["room_id"] == "!a:server"
    assert rooms[0]["room_name"] == "Raum A"
    message = rooms[0]["messages"][0]
    assert set(message) == {"sender", "body", "sent_at"}
    assert message["sent_at"] == "2026-11-19T10:00:00Z"


def test_get_unread_messages_explicit_since_returns_older_unread(
    monkeypatch,
) -> None:
    sync = {
        "rooms": {
            "join": {
                "!b:server": _sync_room(
                    "Raum B",
                    [_event("$b1", NOW - timedelta(hours=30), body="alt")],
                    1,
                ),
            }
        }
    }
    _install_sync_backend(monkeypatch, sync)
    auth = {"user_id": "@me:server"}

    rooms = iserv_messenger_rooms.get_unread_messages(
        None, auth, "https://matrix", since=NOW - timedelta(hours=48), now=NOW
    )
    assert len(rooms) == 1
    assert rooms[0]["messages"][0]["body"] == "alt"

    rooms = iserv_messenger_rooms.get_unread_messages(
        None, auth, "https://matrix", now=NOW
    )
    assert rooms == []


def test_list_rooms_by_id_performs_exactly_one_sync(monkeypatch) -> None:
    """Issue #19: the room index needs ONE /sync, not one per room."""
    sync = {
        "rooms": {
            "join": {
                "!x:server": _sync_room("Raum X", [_event("$x1", NOW, body="hi")], 0),
                "!y:server": _sync_room("Raum Y", [], 0),
            }
        }
    }
    calls = _install_sync_backend(monkeypatch, sync)

    index = iserv_messenger_rooms.list_rooms_by_id(
        None, {"user_id": "@me:server"}, "https://matrix"
    )

    assert index == {
        "!x:server": ("Raum X", "!x:server"),
        "!y:server": ("Raum Y", "!y:server"),
    }
    assert calls == ["/_matrix/client/v3/sync"]


def test_find_room_by_id_stays_compatible_with_single_sync(monkeypatch) -> None:
    sync = {
        "rooms": {
            "join": {
                "!x:server": _sync_room("Raum X", [], 0),
            }
        }
    }
    calls = _install_sync_backend(monkeypatch, sync)
    auth = {"user_id": "@me:server"}

    assert (
        iserv_messenger_rooms.find_room_by_id(
            None, auth, "https://matrix", "!x:server"
        )
        == ("Raum X", "!x:server")
    )
    assert calls == ["/_matrix/client/v3/sync"]

    with pytest.raises(ValueError, match="Kein Raum gefunden: !zz:server"):
        iserv_messenger_rooms.find_room_by_id(
            None, auth, "https://matrix", "!zz:server"
        )
    assert calls == ["/_matrix/client/v3/sync", "/_matrix/client/v3/sync"]


def _install_unread_count_backend(monkeypatch, sync_data: dict[str, Any]) -> list[tuple[str, Any]]:
    calls: list[tuple[str, Any]] = []

    def fake_matrix_get(
        session: Any, base_url: str, auth: dict[str, str], path: str, **kwargs: Any
    ) -> dict[str, Any]:
        calls.append((path, kwargs.get("params")))
        return sync_data

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(
            "leichte unread-Zahl darf keine Lookups/Member-Fetches/Replies ausloesen"
        )

    monkeypatch.setattr(iserv_messenger_rooms, "resolve_display_names", forbidden)
    monkeypatch.setattr(iserv_messenger_rooms, "fetch_room_member_ids", forbidden)
    monkeypatch.setattr(iserv_messenger_rooms, "resolve_replies", forbidden)
    return calls


def test_get_unread_count_uses_one_lightweight_sync(monkeypatch) -> None:
    sync = {
        "rooms": {
            "join": {
                "!a:server": {
                    "unread_notifications": {"notification_count": 3},
                    "timeline": {"events": [_event("$x", NOW - timedelta(hours=1))]},
                },
                "!b:server": {
                    # Neuestes Event 30 h alt -> ausserhalb des Default-Fensters (24 h)
                    "unread_notifications": {"notification_count": 2},
                    "timeline": {"events": [_event("$y", NOW - timedelta(hours=30))]},
                },
                "!c:server": {
                    "unread_notifications": {"notification_count": 0},
                    "timeline": {"events": [_event("$z", NOW - timedelta(minutes=5))]},
                },
            }
        }
    }
    calls = _install_unread_count_backend(monkeypatch, sync)

    count = iserv_messenger_rooms.get_unread_count(
        None, {"user_id": "@me:server"}, "https://matrix", now=NOW
    )

    assert count == 3  # nur !a:server liegt im Default-Fenster
    assert len(calls) == 1  # exakt ein Sync, keine weiteren Requests
    path, params = calls[0]
    assert path == "/_matrix/client/v3/sync"
    filter_obj = json.loads(params["filter"])
    assert filter_obj["room"]["timeline"]["limit"] == 1
    assert filter_obj["room"]["state"]["lazy_load_members"] is True


def test_get_unread_count_explicit_since_includes_older_room(monkeypatch) -> None:
    sync = {
        "rooms": {
            "join": {
                "!a:server": {
                    "unread_notifications": {"notification_count": 3},
                    "timeline": {"events": [_event("$x", NOW - timedelta(hours=1))]},
                },
                "!b:server": {
                    "unread_notifications": {"notification_count": 2},
                    "timeline": {"events": [_event("$y", NOW - timedelta(hours=30))]},
                },
            }
        }
    }
    _install_unread_count_backend(monkeypatch, sync)
    auth = {"user_id": "@me:server"}

    count = iserv_messenger_rooms.get_unread_count(
        None, auth, "https://matrix", since=NOW - timedelta(hours=48), now=NOW
    )
    assert count == 5  # mit since=-48h zaehlt auch !b:server

    count = iserv_messenger_rooms.get_unread_count(
        None, auth, "https://matrix", now=NOW
    )
    assert count == 3


def test_get_unread_count_window_hours_zero_counts_all_unread(monkeypatch) -> None:
    sync = {
        "rooms": {
            "join": {
                "!b:server": {
                    "unread_notifications": {"notification_count": 2},
                    "timeline": {"events": [_event("$y", NOW - timedelta(hours=30))]},
                },
            }
        }
    }
    _install_unread_count_backend(monkeypatch, sync)

    count = iserv_messenger_rooms.get_unread_count(
        None, {"user_id": "@me:server"}, "https://matrix", window_hours=0, now=NOW
    )
    assert count == 2  # window_hours=0 deaktiviert das Default-Fenster


def _mock_messenger(
    monkeypatch,
    *,
    failing_room_ids: set[str] | None = None,
    captured: dict[str, Any] | None = None,
) -> None:
    """Replace the iServ session with an in-memory fake (no network)."""

    failing = set(failing_room_ids or ())
    known_room_ids = ("!raum:server", "!a:server", "!b:server")

    def fake_list_rooms_by_id(
        session: Any, auth: dict[str, str], base_url: str
    ) -> dict[str, tuple[str, str]]:
        # One room-list resolution per call; failing room_ids are simply
        # absent from the index and therefore produce invalid_room entries.
        return {
            room_id: (f"Raum {room_id}", room_id)
            for room_id in known_room_ids
            if room_id not in failing
        }

    def fake_get_last_messages(
        session: Any,
        auth: dict[str, str],
        base_url: str,
        room: tuple[str, str],
        since: Any,
        until: Any,
        window_hours: float = 24.0,
        **_kwargs: Any,
    ) -> list[dict[str, Any]]:
        if captured is not None:
            captured["since"] = since
            captured["until"] = until
            captured["window_hours"] = window_hours
        return [
            {
                "sender": "@user:server",
                "body": f"Nachricht aus {room[1]}",
                "sent_at": "2026-01-01T12:00:00Z",
            }
        ]

    monkeypatch.setattr(
        iserv_mcp_server,
        "authenticated_session",
        lambda: _context_manager(object(), {}, "https://example.test"),
    )
    monkeypatch.setattr(iserv_mcp_server, "list_rooms_by_id", fake_list_rooms_by_id)
    monkeypatch.setattr(iserv_mcp_server, "get_last_messages", fake_get_last_messages)


def _context_manager(
    session: Any,
    auth: dict[str, str],
    base_url: str,
    *,
    unread: list[dict[str, Any]] | None = None,
    count: int | None = None,
):
    class Context:
        def __enter__(self):
            if unread is not None:
                original = iserv_mcp_server.get_unread_messages
                iserv_mcp_server.get_unread_messages = (
                    lambda *_args, **_kwargs: unread
                )

                self.original = original
            if count is not None:
                original_count = iserv_mcp_server.get_unread_count
                iserv_mcp_server.get_unread_count = lambda *_args, **_kwargs: count
                self.original_count = original_count
            return session, auth, base_url

        def __exit__(self, *_args):
            if hasattr(self, "original"):
                iserv_mcp_server.get_unread_messages = self.original
            if hasattr(self, "original_count"):
                iserv_mcp_server.get_unread_count = self.original_count

    return Context()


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


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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


# ---------------------------------------------------------------------------
# homework: iServ-Aufgabenmodul (Exercise) — Parser, Tool, Fehler, E2E
# ---------------------------------------------------------------------------

import iserv_mcp.homework as iserv_homework  # noqa: E402
from analysis.mock_iserv import (  # noqa: E402
    CURRENT_EXERCISES,
    DETAILS,
    PAST_EXERCISES,
    TAGS,
    detail_page_html,
    list_page_html,
)


class _FakeWebResponse:
    def __init__(self, text: str, *, error: Exception | None = None) -> None:
        self.text = text
        self._error = error

    def raise_for_status(self) -> None:
        if self._error is not None:
            raise self._error


class _FakeWebSession:
    """Minimal fake of requests.Session serving the mock-iServ fixtures."""

    def __init__(self, *, error: Exception | None = None, fail_details: bool = False) -> None:
        self.headers: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []
        self._error = error
        self._fail_details = fail_details
        self.closed = False

    def get(self, url: str, **kwargs: Any) -> _FakeWebResponse:
        self.requests.append({"url": url, **kwargs})
        if self._error is not None:
            raise self._error
        from urllib.parse import urlparse

        path = urlparse(url).path
        params = kwargs.get("params") or {}
        if path == "/iserv/exercise":
            exercises = _apply_filters(CURRENT_EXERCISES, params)
            return _FakeWebResponse(list_page_html(exercises, "/iserv/exercise.csv"))
        if path == "/iserv/exercise/past/exercise":
            exercises = _apply_filters(PAST_EXERCISES, params)
            return _FakeWebResponse(
                list_page_html(exercises, "/iserv/exercise/past/exercise.csv")
            )
        for ex_id in DETAILS:
            if path.endswith(f"/show/{ex_id}"):
                if self._fail_details:
                    return _FakeWebResponse(
                        "<html><body>not found</body></html>",
                        error=requests.HTTPError("404 Not Found"),
                    )
                return _FakeWebResponse(detail_page_html(ex_id))
        return _FakeWebResponse(
            "<html><body>not found</body></html>",
            error=requests.HTTPError("404 Not Found"),
        )

    def close(self) -> None:
        self.closed = True


def _apply_filters(exercises: list[dict], params: dict) -> list[dict]:
    result = exercises
    search = (params.get("filter[search]") or "").strip().casefold()
    if search:
        result = [e for e in result if search in e["title"].casefold()]
    tag_id = params.get("filter[tag][]")
    if tag_id:
        wanted = TAGS.get(tag_id, tag_id)
        result = [e for e in result if wanted in e["tags"]]
    return result


def _install_homework_backend(monkeypatch, session: _FakeWebSession) -> None:
    """Echte web_authenticated_session, aber Login ohne Netzwerk."""
    monkeypatch.setenv("ISERV_URL", "https://example.test")
    monkeypatch.setenv("ISERV_USERNAME", "user")
    monkeypatch.setenv("ISERV_PASSWORD", "pass")
    monkeypatch.setattr(iserv_mcp_server, "login", lambda *a, **k: None)
    monkeypatch.setattr(iserv_mcp_server.requests, "Session", lambda: session)


def _call_homework(arguments: dict[str, Any]) -> list[Any]:
    """homework liefert eine Liste -> ein Content-Block pro Listenelement."""
    return _call_tool_list("homework", arguments)


def _call_homework_error(arguments: dict[str, Any]) -> Any:
    """Fehlerfall: genau ein Text-Block mit {"error": ...}."""
    return _call_tool("homework", arguments)


# --- Parser-Einheitstests ---------------------------------------------------


def test_parse_exercise_list_extracts_rows_and_tag_options() -> None:
    html = list_page_html(PAST_EXERCISES, "/iserv/exercise/past/exercise.csv")
    entries, tag_options = iserv_homework.parse_exercise_list(html)
    assert tag_options == {name: tid for tid, name in TAGS.items()}
    assert [e["id"] for e in entries] == [e["id"] for e in PAST_EXERCISES]
    first = entries[0]
    assert first["title"] == PAST_EXERCISES[0]["title"]
    assert first["url"] == PAST_EXERCISES[0]["show_path"]
    assert first["due_date"] == "2026-11-18T13:10:00Z"  # +01:00 -> UTC Z
    assert first["state"] == "Vergangen"
    assert first["tags"] == ["Englisch"]
    assert entries[1]["tags"] == [] and entries[1]["feedback"] is None
    assert entries[0]["feedback"] == "1 Rückmeldung"


def test_parse_exercise_list_empty_table() -> None:
    html = list_page_html([], "/iserv/exercise.csv")
    entries, tag_options = iserv_homework.parse_exercise_list(html)
    assert entries == []
    assert tag_options == {name: tid for tid, name in TAGS.items()}


def test_parse_exercise_detail_extracts_all_panels() -> None:
    detail = iserv_homework.parse_exercise_detail(detail_page_html(101))
    assert detail["title"] == DETAILS[101]["title"]
    assert detail["task_state"] == "Die Aufgabe ist beendet."
    assert "unit 4" in detail["description"]
    assert detail["created_by"] == "Herr Muster"
    assert detail["due_date"] == "2026-11-18T13:10:00Z"
    assert detail["start_date"] == "2026-11-17T07:15:00Z"
    assert detail["tags"] == ["Englisch"]
    assert detail["attachments"][0]["filename"] == "unit4.pdf"
    assert detail["attachments"][0]["download_url"].startswith(
        "/iserv/fs/download/exercise-dl/4675/"
    )
    assert detail["feedback_files"][0]["filename"] == "loesungen.pdf"
    assert detail["submission"] == DETAILS[101]["submission"]


def test_html_to_text_keeps_paragraph_breaks() -> None:
    root = iserv_homework.parse_html(
        "<div><p>Hello <strong>world</strong></p><p>zwei</p></div>"
    )
    assert iserv_homework.html_to_text(root) == "Hello world\nzwei"


# --- Tool-Tests mit simuliertem iServ-Backend -------------------------------


def test_homework_returns_all_entries_sorted_by_due_date(monkeypatch) -> None:
    session = _FakeWebSession()
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({})
    assert "error" not in json.dumps(payload)
    assert [e["id"] for e in payload] == [9001, 101, 202, 303]
    assert {e["status"] for e in payload} == {"current", "past"}
    for entry in payload:
        assert set(entry) >= {"id", "title", "status", "url", "due_date", "tags"}
        assert entry["due_date"].endswith("Z")
    current = next(e for e in payload if e["status"] == "current")
    assert current["url"] == "/iserv/exercise/show/9001"
    assert all("description" not in e for e in payload)


def test_homework_status_filter_current_and_past(monkeypatch) -> None:
    _install_homework_backend(monkeypatch, _FakeWebSession())
    current = _call_homework({"status": "current"})
    assert [e["id"] for e in current] == [9001]
    assert all(e["status"] == "current" for e in current)
    past = _call_homework({"status": "past"})
    assert [e["id"] for e in past] == [101, 202, 303]
    assert all(e["status"] == "past" for e in past)


def test_homework_search_is_passed_as_filter_param(monkeypatch) -> None:
    session = _FakeWebSession()
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({"status": "past", "search": "Vokabeln"})
    assert [e["id"] for e in payload] == [101]
    assert any(
        r["params"] and r["params"].get("filter[search]") == "Vokabeln"
        for r in session.requests
    )


def test_homework_tag_is_resolved_to_id_via_filter_select(monkeypatch) -> None:
    session = _FakeWebSession()
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({"status": "past", "tag": "englisch"})  # case-insensitive
    assert [e["id"] for e in payload] == [101]
    assert any(
        r["params"] and r["params"].get("filter[tag][]") == "3"
        for r in session.requests
    )


def test_homework_unknown_tag_returns_invalid_tag(monkeypatch) -> None:
    _install_homework_backend(monkeypatch, _FakeWebSession())
    payload = _call_homework_error({"tag": "Unbekannt"})
    assert payload["error"]["code"] == "invalid_tag"
    assert "Unbekannt" in payload["error"]["message"]


def test_homework_include_details_merges_detail_fields(monkeypatch) -> None:
    _install_homework_backend(monkeypatch, _FakeWebSession())
    payload = _call_homework({"status": "past", "include_details": True, "limit": 1})
    assert len(payload) == 1
    entry = payload[0]
    assert entry["id"] == 101
    assert entry["created_by"] == "Herr Muster"
    assert entry["due_date"] == "2026-11-18T13:10:00Z"
    assert "unit 4" in entry["description"]
    assert entry["attachments"][0]["filename"] == "unit4.pdf"
    assert entry["feedback_files"][0]["filename"] == "loesungen.pdf"
    assert entry["submission"] == DETAILS[101]["submission"]
    assert entry["task_state"] == "Die Aufgabe ist beendet."


def test_homework_limit_truncates_after_sorting(monkeypatch) -> None:
    _install_homework_backend(monkeypatch, _FakeWebSession())
    payload = _call_homework({"limit": 2})
    assert [e["id"] for e in payload] == [9001, 101]


@pytest.mark.parametrize(
    "arguments,code",
    [
        ({"status": "alles"}, "invalid_status"),
        ({"search": "   "}, "invalid_search"),
        ({"tag": ""}, "invalid_tag"),
        ({"tag": None}, None),  # None ist erlaubt (kein Filter)
        ({"limit": 0}, "invalid_limit"),
        ({"limit": -3}, "invalid_limit"),
    ],
)
def test_homework_rejects_invalid_parameters(monkeypatch, arguments, code) -> None:
    _install_homework_backend(monkeypatch, _FakeWebSession())
    if code is None:
        payload = _call_homework(arguments)
        assert isinstance(payload, list) and payload
        return
    payload = _call_homework_error(arguments)
    assert payload["error"]["code"] == code


def test_homework_wrong_types_are_rejected_by_the_mcp_schema() -> None:
    """Falsche Typen werden bereits vom MCP/pydantic-Schema abgewiesen."""
    from mcp.server.fastmcp.exceptions import ToolError

    for arguments in (
        {"status": 5},
        {"search": 42},
        {"include_details": "ja"},
        {"limit": 2.5},
    ):
        with pytest.raises(ToolError):
            asyncio.run(iserv_mcp_server.mcp.call_tool("homework", arguments))


def test_homework_missing_credentials_is_structured_error(monkeypatch) -> None:
    monkeypatch.delenv("ISERV_URL", raising=False)
    monkeypatch.delenv("ISERV_USERNAME", raising=False)
    monkeypatch.delenv("ISERV_PASSWORD", raising=False)
    result = asyncio.run(iserv_mcp_server.mcp.call_tool("homework", {}))
    assert "missing_iserv_url" in result[0].text


def test_homework_login_failure_maps_to_authentication_error(monkeypatch) -> None:
    monkeypatch.setenv("ISERV_URL", "https://example.test")
    monkeypatch.setenv("ISERV_USERNAME", "user")
    monkeypatch.setenv("ISERV_PASSWORD", "wrong")

    def failing_login(*_args, **_kwargs):
        raise RuntimeError("Anmeldung fehlgeschlagen.")

    monkeypatch.setattr(iserv_mcp_server, "login", failing_login)
    payload = _call_homework_error({})
    assert payload["error"]["code"] == "authentication_error"


def test_homework_upstream_error_maps_to_upstream_error(monkeypatch) -> None:
    session = _FakeWebSession(error=requests.ConnectionError("kaputt"))
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework_error({})
    assert payload["error"]["code"] == "upstream_error"


def test_homework_detail_404_is_skipped_per_entry(monkeypatch) -> None:
    session = _FakeWebSession(fail_details=True)
    _install_homework_backend(monkeypatch, session)
    # Liste funktioniert, Detail-URLs liefern im Fake 404: der Aufruf darf
    # nicht hart fehlschlagen, Detail-Felder fehlen dann pro Eintrag
    payload = _call_homework({"status": "past", "include_details": True})
    assert isinstance(payload, list) and len(payload) == 3
    assert all("description" not in e for e in payload)


class _TrackingWebSession(_FakeWebSession):
    """_FakeWebSession, das Detail-GETs künstlich verzögert und die maximale
    gleichzeitige Anzahl laufender Detail-GETs protokolliert (Beweis, dass
    die Detailseiten parallel geladen werden — issue #21)."""

    def __init__(self, *, detail_delay: float = 0.08, fail_ids: set[int] | None = None) -> None:
        super().__init__()
        self.detail_delay = detail_delay
        self.fail_ids = fail_ids or set()
        self._lock = threading.Lock()
        self._running = 0
        self.max_concurrent_details = 0

    def get(self, url: str, **kwargs: Any) -> _FakeWebResponse:
        from urllib.parse import urlparse

        path = urlparse(url).path
        if "/show/" not in path:
            return super().get(url, **kwargs)
        with self._lock:
            self._running += 1
            self.max_concurrent_details = max(self.max_concurrent_details, self._running)
        try:
            time.sleep(self.detail_delay)  # simuliertes RTT pro Detail-GET
            if any(path.endswith(f"/show/{ex_id}") for ex_id in self.fail_ids):
                return _FakeWebResponse(
                    "<html><body>not found</body></html>",
                    error=requests.HTTPError("404 Not Found"),
                )
            ex_id = int(path.rsplit("/show/", 1)[1])
            return _FakeWebResponse(detail_page_html(ex_id))
        finally:
            with self._lock:
                self._running -= 1


def test_homework_include_details_fetches_details_in_parallel(monkeypatch) -> None:
    """include_details=true lädt die Detailseiten parallel (Thread-Pool) —
    Reihenfolge und Merge-Logik bleiben wie sequentiell (issue #21)."""
    session = _TrackingWebSession(detail_delay=0.08)
    _install_homework_backend(monkeypatch, session)
    started = time.perf_counter()
    payload = _call_homework({"include_details": True})
    elapsed = time.perf_counter() - started
    # Reihenfolge unverändert (due_date absteigend)
    assert [e["id"] for e in payload] == [9001, 101, 202, 303]
    # alle Detail-Felder gemergt
    assert all("description" in e for e in payload)
    assert payload[1]["created_by"] == "Herr Muster"
    assert payload[1]["attachments"][0]["filename"] == "unit4.pdf"
    # Parallelität: mehrere gleichzeitige Detail-GETs, aber nie mehr als im Pool
    assert session.max_concurrent_details > 1
    assert session.max_concurrent_details <= iserv_homework.DETAIL_FETCH_MAX_WORKERS
    # Wall-Zeit deutlich unter der sequentiellen Summe (4 x 80 ms = 320 ms)
    assert elapsed < 3 * session.detail_delay, f"sequentiell? {elapsed:.3f}s"


def test_homework_include_details_selective_404_skips_only_that_entry(monkeypatch) -> None:
    """Ein einzelnes 404-Detail überspringt nur diesen Eintrag; alle anderen
    behalten ihre gemergten Detail-Felder, die Reihenfolge bleibt stabil."""
    session = _TrackingWebSession(fail_ids={202})
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({"include_details": True})
    assert [e["id"] for e in payload] == [9001, 101, 202, 303]
    by_id = {e["id"]: e for e in payload}
    assert "description" in by_id[9001]
    assert "description" in by_id[101]
    assert "description" not in by_id[202]  # 404 -> nur dieser Eintrag ohne Details
    assert "description" in by_id[303]
    assert by_id[101]["feedback_files"][0]["filename"] == "loesungen.pdf"
    # leere Detail-Felder (z. B. attachments=[]) überschreiben nichts
    assert "attachments" not in by_id[303]
    assert by_id[303]["tags"] == []


def test_homework_result_never_contains_credentials(monkeypatch) -> None:
    session = _FakeWebSession()
    _install_homework_backend(monkeypatch, session)
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool("homework", {"include_details": True})
    )
    serialized = json.dumps(
        [b.model_dump(mode="json") for b in result], ensure_ascii=False
    )
    assert "access_token" not in serialized
    assert "IServSession" not in serialized
    assert "IServSAT" not in serialized
    assert "mockpass" not in serialized


def test_get_homework_rejects_unknown_status() -> None:
    with pytest.raises(ValueError):
        iserv_homework.get_homework(object(), "https://example.test", status="alles")


# --- End-to-End: echter MCP-Server-Prozess (HTTP) + simuliertes iServ ------


def test_homework_end_to_end_over_local_http() -> None:
    """Startet den echten MCP-Server als lokalen Prozess (plain HTTP) und
    ein simuliertes iServ-Backend (analysis/mock_iserv) und prueft homework
    ueber echtes MCP-over-HTTP (initialize, tools/list, tools/call)."""
    import subprocess

    from analysis.mock_iserv import make_mock_server

    e2e_token = "e2e-bearer-token-for-local-test"

    iserv = make_mock_server(0)
    iserv_port = iserv.server_port
    iserv_thread = threading.Thread(target=iserv.serve_forever, daemon=True)
    iserv_thread.start()

    mcp_port = _free_port()
    env = {
        **os.environ,
        "ISERV_URL": f"http://127.0.0.1:{iserv_port}",
        "ISERV_USERNAME": "mockuser",
        "ISERV_PASSWORD": "mockpass",
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(mcp_port),
        "MCP_PATH": "/mcp",
        "MCP_API_TOKEN": e2e_token,
        "MCP_TLS_ENABLED": "false",
    }
    repo = Path(__file__).resolve().parent
    # Server-Logs in eine Datei (eine ungeöffnete PIPE wuerde den Child
    # blockieren, sobald der Puffer voll ist)
    log_file = open(repo / "analysis" / "_mcp_server_e2e.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "iserv_mcp"],
        cwd=repo,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    try:
        # warten, bis der MCP-Endpunkt antwortet
        deadline = time.time() + 30
        up = False
        while time.time() < deadline and proc.poll() is None:
            try:
                probe = requests.get(
                    f"http://127.0.0.1:{mcp_port}/mcp",
                    headers={"Authorization": f"Bearer {e2e_token}"},
                    timeout=2,
                )
                up = True
                break
            except requests.RequestException:
                time.sleep(0.2)
        assert up, "lokaler MCP-Server ist nicht gestartet"

        async def run_client() -> None:
            url = f"http://127.0.0.1:{mcp_port}/mcp"
            headers = {"Authorization": f"Bearer {e2e_token}"}
            async with streamablehttp_client(url, headers=headers) as (read, write, _):
                async with ClientSession(read, write) as mcp_session:
                    await mcp_session.initialize()

                    tools = await mcp_session.list_tools()
                    names = {t.name for t in tools.tools}
                    assert "homework" in names
                    tool = next(t for t in tools.tools if t.name == "homework")
                    assert set(tool.inputSchema["properties"]) == {
                        "status", "search", "tag", "include_details", "limit",
                    }

                    # 1) homework ohne Argumente -> alle Aufgaben, plausibel
                    # (ein Content-Block pro Listenelement)
                    result = await mcp_session.call_tool("homework", {})
                    payload = [json.loads(b.text) for b in result.content]
                    assert isinstance(payload, list) and len(payload) == 4
                    assert [e["id"] for e in payload] == [9001, 101, 202, 303]
                    for entry in payload:
                        assert isinstance(entry["id"], int)
                        assert entry["title"]
                        assert entry["status"] in ("current", "past")
                        assert entry["due_date"].endswith("Z")
                        assert entry["url"].startswith("/iserv/exercise")
                        assert isinstance(entry["tags"], list)
                    serialized = json.dumps(
                        [b.model_dump(mode="json") for b in result.content],
                        ensure_ascii=False,
                    )
                    assert e2e_token not in serialized
                    assert "IServSAT" not in serialized
                    assert "mockpass" not in serialized

                    # 2) nur vergangene Aufgaben mit Details
                    result = await mcp_session.call_tool(
                        "homework",
                        {"status": "past", "include_details": True, "limit": 1},
                    )
                    payload = [json.loads(b.text) for b in result.content]
                    assert len(payload) == 1
                    entry = payload[0]
                    assert entry["id"] == 101
                    assert entry["created_by"] == "Herr Muster"
                    assert "unit 4" in entry["description"]
                    assert entry["attachments"][0]["filename"] == "unit4.pdf"
                    assert entry["feedback_files"][0]["filename"] == "loesungen.pdf"
                    assert entry["submission"]

                    # 3) Tag-Filter ueber echtes MCP
                    result = await mcp_session.call_tool(
                        "homework", {"status": "past", "tag": "Englisch"}
                    )
                    payload = [json.loads(b.text) for b in result.content]
                    assert [e["id"] for e in payload] == [101]

                    # 4) Suche ueber echtes MCP
                    result = await mcp_session.call_tool(
                        "homework", {"search": "Aufsatz"}
                    )
                    payload = [json.loads(b.text) for b in result.content]
                    assert [e["id"] for e in payload] == [303]

                    # 5) ungueliger Status -> strukturierter Fehler
                    result = await mcp_session.call_tool(
                        "homework", {"status": "alles"}
                    )
                    assert (
                        json.loads(result.content[0].text)["error"]["code"]
                        == "invalid_status"
                    )

                    # 6) unbekannter Tag -> invalid_tag
                    result = await mcp_session.call_tool(
                        "homework", {"tag": "Unbekannt"}
                    )
                    assert (
                        json.loads(result.content[0].text)["error"]["code"]
                        == "invalid_tag"
                    )

        asyncio.run(run_client())
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log_file.close()
        iserv.shutdown()
        iserv.server_close()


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
# Issue #22: Displayname-Cache (TTL) + gebündelte Lookups
# (POST /iserv/messenger/api/lookup/account)
# ---------------------------------------------------------------------------

from urllib.parse import unquote  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_displayname_cache():
    """Modul-weiten Displayname-Cache zwischen Tests leeren."""
    iserv_messenger_rooms.clear_displayname_cache()
    yield
    iserv_messenger_rooms.clear_displayname_cache()


class _FakeLookupResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeLookupSession:
    """requests.Session-Ersatz: protokolliert nur das Lookup-POST."""

    def __init__(self, accounts: dict[str, dict | None] | None = None) -> None:
        # accounts: user_id -> account dict; None = Account ohne displayName
        self.accounts = accounts or {}
        self.post_calls: list[list[str]] = []

    def post(self, url, json=None, headers=None, timeout=None):  # noqa: A002
        assert url.endswith("/iserv/messenger/api/lookup/account")
        identifiers = sorted((json or {}).get("identifiers", []))
        self.post_calls.append(identifiers)
        accounts: dict[str, dict] = {}
        for uid in identifiers:
            if uid in self.accounts:
                account = self.accounts[uid]
                if account is not None:
                    accounts[uid] = account
            else:
                accounts[uid] = {"displayName": f"Name-{uid}"}
        return _FakeLookupResponse({"accounts": accounts})


def test_resolve_display_names_caches_results() -> None:
    lookup = _FakeLookupSession()
    ids = {"@a:server", "@b:server"}
    first = iserv_messenger_rooms.resolve_display_names(lookup, "https://matrix", ids)
    second = iserv_messenger_rooms.resolve_display_names(lookup, "https://matrix", ids)
    assert first == {"@a:server": "Name-@a:server", "@b:server": "Name-@b:server"}
    assert second == first
    # Cache-Hit: kein erneuter Lookup, erster POST enthielt die gebündelten IDs
    assert lookup.post_calls == [["@a:server", "@b:server"]]


def test_resolve_display_names_fetches_only_missing_ids() -> None:
    lookup = _FakeLookupSession()
    iserv_messenger_rooms.resolve_display_names(lookup, "https://matrix", {"@a:server"})
    result = iserv_messenger_rooms.resolve_display_names(
        lookup, "https://matrix", {"@a:server", "@c:server"}
    )
    assert len(lookup.post_calls) == 2
    assert lookup.post_calls[1] == ["@c:server"]  # nur die fehlende ID
    assert result == {"@a:server": "Name-@a:server", "@c:server": "Name-@c:server"}


def test_resolve_display_names_cache_is_keyed_by_base_url() -> None:
    lookup = _FakeLookupSession()
    iserv_messenger_rooms.resolve_display_names(lookup, "https://matrix", {"@a:server"})
    iserv_messenger_rooms.resolve_display_names(lookup, "https://other", {"@a:server"})
    assert len(lookup.post_calls) == 2


def test_resolve_display_names_cache_disabled_with_ttl_zero(monkeypatch) -> None:
    monkeypatch.setenv("ISERV_DISPLAYNAME_CACHE_TTL", "0")
    lookup = _FakeLookupSession()
    iserv_messenger_rooms.resolve_display_names(lookup, "https://matrix", {"@a:server"})
    iserv_messenger_rooms.resolve_display_names(lookup, "https://matrix", {"@a:server"})
    assert len(lookup.post_calls) == 2


def test_resolve_display_names_cache_expires_after_ttl(monkeypatch) -> None:
    monkeypatch.setenv("ISERV_DISPLAYNAME_CACHE_TTL", "60")
    lookup = _FakeLookupSession()
    iserv_messenger_rooms.resolve_display_names(lookup, "https://matrix", {"@a:server"})
    assert len(lookup.post_calls) == 1
    base = time.monotonic()

    class _FakeTime:
        @staticmethod
        def monotonic() -> float:
            return base + 120.0  # TTL abgelaufen

    monkeypatch.setattr(iserv_messenger_rooms, "time", _FakeTime)
    iserv_messenger_rooms.resolve_display_names(lookup, "https://matrix", {"@a:server"})
    assert len(lookup.post_calls) == 2


def test_resolve_display_names_caches_missing_displaynames_negatively() -> None:
    lookup = _FakeLookupSession(accounts={"@x:server": None})  # kein displayName
    ids = {"@x:server"}
    first = iserv_messenger_rooms.resolve_display_names(lookup, "https://matrix", ids)
    second = iserv_messenger_rooms.resolve_display_names(lookup, "https://matrix", ids)
    assert first == {} and second == {}
    assert lookup.post_calls == [["@x:server"]]  # negativer Cache-Hit


def _member_event(user_id: str) -> dict[str, Any]:
    return {
        "type": "m.room.member",
        "state_key": user_id,
        "content": {"membership": "join"},
    }


def test_get_unread_messages_bundles_all_lookups_into_one_post(monkeypatch) -> None:
    """2 unread-Räume (einer ungenannt, einer mit Reply) -> genau 1 Lookup-POST."""
    e_orig = _event("$a0", NOW - timedelta(hours=3), sender="@carol:server", body="Original")
    e1 = _event("$a1", NOW - timedelta(hours=2), sender="@alice:server", body="eins")
    e2 = _event(
        "$a2",
        NOW - timedelta(hours=1),
        sender="@bob:server",
        body="zwei",
        content_extra={"m.relates_to": {"m.in_reply_to": {"event_id": "$a0"}}},
    )
    e3 = _event("$b1", NOW - timedelta(minutes=30), sender="@alice:server", body="drei")
    sync = {
        "rooms": {
            "join": {
                "!a:server": {
                    "unread_notifications": {"notification_count": 2},
                    "state": {
                        "events": [
                            _member_event("@me:server"),
                            _member_event("@alice:server"),
                            _member_event("@bob:server"),
                        ]
                    },
                    "timeline": {"events": [e1, e2]},
                    "account_data": {"events": []},
                },
                "!b:server": _sync_room("Raum B", [e3], 1),
            }
        }
    }
    events_by_id = {"$a0": e_orig}
    paths: list[str] = []

    def fake_matrix_get(session, base_url, auth, path, **kwargs):
        paths.append(path)
        if path == "/_matrix/client/v3/sync":
            return sync
        if "/event/" in path:
            return events_by_id[unquote(path.rsplit("/", 1)[1])]
        if path.endswith("/members"):
            return {"chunk": []}
        raise AssertionError(f"unerwarteter matrix_get-Pfad: {path}")

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)
    lookup = _FakeLookupSession()
    auth = {"user_id": "@me:server"}

    rooms = iserv_messenger_rooms.get_unread_messages(
        lookup, auth, "https://matrix", now=NOW
    )

    # genau EIN gebündelter Lookup-POST mit der vereinten ID-Menge
    assert lookup.post_calls == [["@alice:server", "@bob:server", "@carol:server"]]
    assert [r["room_id"] for r in rooms] == ["!b:server", "!a:server"]
    room_b, room_a = rooms
    assert room_b["room_name"] == "Raum B"
    assert room_b["messages"][0]["sender"] == "Name-@alice:server"
    assert room_a["room_name"] == "Name-@alice:server, Name-@bob:server"
    assert {m["sender"] for m in room_a["messages"]} == {
        "Name-@alice:server",
        "Name-@bob:server",
    }
    reply = next(m for m in room_a["messages"] if m["body"] == "zwei")["reply_to"]
    assert reply["event_id"] == "$a0"
    assert reply["sender"] == "Name-@carol:server"
    assert reply["body"] == "Original"

    # wiederholter Aufruf: Cache-Hit, kein erneuter Lookup, gleiches Ergebnis
    rooms2 = iserv_messenger_rooms.get_unread_messages(
        lookup, auth, "https://matrix", now=NOW
    )
    assert lookup.post_calls == [["@alice:server", "@bob:server", "@carol:server"]]
    assert rooms2 == rooms


def test_get_last_messages_bundles_sender_and_reply_lookup_into_one_post(
    monkeypatch,
) -> None:
    parent = _event("$p", NOW - timedelta(hours=2), sender="@carol:server", body="Original")
    child = _event(
        "$c",
        NOW - timedelta(hours=1),
        sender="@alice:server",
        body="Antwort",
        content_extra={"m.relates_to": {"m.in_reply_to": {"event_id": "$p"}}},
    )
    chunks = [{"chunk": [child, parent], "end": None}]
    paths: list[str] = []

    def fake_matrix_get(session, base_url, auth, path, **kwargs):
        paths.append(path)
        if "/event/" in path:
            return parent
        index = sum(1 for p in paths if p.endswith("/messages")) - 1
        return chunks[index] if index < len(chunks) else {"chunk": [], "end": None}

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)
    lookup = _FakeLookupSession()

    messages = iserv_messenger_rooms.get_last_messages(
        lookup, {}, "https://matrix", ("Raum", "!r:server"), now=NOW
    )

    # Sender + Reply-Absender in EINEM Lookup-POST gebündelt
    assert lookup.post_calls == [["@alice:server", "@carol:server"]]
    by_body = {m["body"]: m for m in messages}
    assert by_body["Antwort"]["sender"] == "Name-@alice:server"
    assert by_body["Antwort"]["reply_to"]["sender"] == "Name-@carol:server"
    assert by_body["Antwort"]["reply_to"]["event_id"] == "$p"
    assert by_body["Original"]["event_id"] == "$p"

# --- resolve_replies: gebündelte Reply-Auflösung (Issue #18) ---------------


def test_resolve_replies_resolves_known_events_without_upstream_requests(
    monkeypatch,
) -> None:
    """Reply-Ziele aus known_events (z. B. paginierte Seiten) kosten 0 GETs."""
    parent = _event("$p", NOW - timedelta(hours=2), sender="@alice:server", body="Original")
    child = _event(
        "$c",
        NOW - timedelta(hours=1),
        sender="@bob:server",
        body="> <@alice:server> Original\n\nAntwort",
        content_extra={"m.relates_to": {"m.in_reply_to": {"event_id": "$p"}}},
    )
    messages = [iserv_messenger_rooms.message_from_event(child)]
    calls: list[str] = []

    def fake_matrix_get(session, base_url, auth, path, **kwargs):
        calls.append(path)
        raise AssertionError(f"unerwarteter Upstream-Request: {path}")

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)
    monkeypatch.setattr(
        iserv_messenger_rooms,
        "resolve_display_names",
        lambda session, base_url, ids: {"@alice:server": "Alice"},
    )

    iserv_messenger_rooms.resolve_replies(
        None,
        "https://matrix",
        {},
        messages,
        ("Raum", "!r:server"),
        known_events={"$p": parent},
    )

    assert calls == []  # kein /event/-GET, nur der gebündelte Lookup (gepatcht)
    reply = messages[0]["reply_to"]
    assert reply["event_id"] == "$p"  # Struktur bleibt abwärtskompatibel
    assert reply["sender"] == "Alice"
    assert reply["body"] == "Original"
    assert reply["sent_at"] == "2026-11-19T10:00:00Z"


def test_resolve_replies_fetches_only_missing_events_and_tolerates_failures(
    monkeypatch,
) -> None:
    """Nur nicht lokal vorhandene Ziele werden per /event/ geholt (parallel);
    ein fehlschlagender Fetch ändert nichts an den übrigen replies."""
    from urllib.parse import unquote

    ok = _event("$ok", NOW - timedelta(hours=3), sender="@alice:server", body="Original OK")
    local = _event("$local", NOW - timedelta(hours=4), sender="@carol:server", body="Lokal")
    messages = [
        iserv_messenger_rooms.message_from_event(
            _event(
                "$c1",
                NOW - timedelta(hours=1),
                body="> <@a> x\n\nAntwort 1",
                content_extra={"m.relates_to": {"m.in_reply_to": {"event_id": "$ok"}}},
            )
        ),
        iserv_messenger_rooms.message_from_event(
            _event(
                "$c2",
                NOW - timedelta(hours=1),
                body="> <@b> y\n\nAntwort 2",
                content_extra={"m.relates_to": {"m.in_reply_to": {"event_id": "$err"}}},
            )
        ),
        iserv_messenger_rooms.message_from_event(
            _event(
                "$c3",
                NOW,
                body="> <@c> z\n\nAntwort 3",
                content_extra={"m.relates_to": {"m.in_reply_to": {"event_id": "$local"}}},
            )
        ),
    ]
    calls: list[str] = []

    def fake_matrix_get(session, base_url, auth, path, **kwargs):
        calls.append(path)
        if "/event/" in path:
            event_id = unquote(path.rsplit("/", 1)[1])
            if event_id == "$err":
                raise requests.HTTPError("500 Server Error")
            if event_id == "$ok":
                return ok
            raise requests.HTTPError("404 Not Found")
        raise AssertionError(f"unerwarteter Upstream-Request: {path}")

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)
    monkeypatch.setattr(
        iserv_messenger_rooms, "resolve_display_names", lambda *a, **k: {}
    )

    iserv_messenger_rooms.resolve_replies(
        None,
        "https://matrix",
        {},
        messages,
        ("Raum", "!r:server"),
        known_events={"$local": local},
    )

    event_gets = [unquote(p.rsplit("/", 1)[1]) for p in calls if "/event/" in p]
    assert sorted(event_gets) == ["$err", "$ok"]  # $local kam ohne Request aus
    by_body = {m["body"]: m for m in messages}
    assert by_body["Antwort 1"]["reply_to"]["event_id"] == "$ok"
    assert by_body["Antwort 1"]["reply_to"]["body"] == "Original OK"
    assert by_body["Antwort 2"]["reply_to"] == {"event_id": "$err"}  # Fehler toleriert
    assert by_body["Antwort 3"]["reply_to"]["event_id"] == "$local"
    assert by_body["Antwort 3"]["reply_to"]["body"] == "Lokal"


def test_get_last_messages_resolves_replies_from_fetched_pages_without_event_gets(
    monkeypatch,
) -> None:
    """Replies, deren Ziel in den paginierten Seiten liegt, kosten 0 GETs."""
    parent = _event("$p", NOW - timedelta(hours=2), sender="@alice:server", body="Original")
    child = _event(
        "$c",
        NOW - timedelta(hours=1),
        sender="@bob:server",
        body="> <@alice:server> Original\n\nAntwort",
        content_extra={"m.relates_to": {"m.in_reply_to": {"event_id": "$p"}}},
    )
    calls: list[str] = []

    def fake_matrix_get(session, base_url, auth, path, **kwargs):
        calls.append(path)
        if "/messages" in path:
            return {"chunk": [child, parent], "end": None}
        raise AssertionError(f"unerwarteter Upstream-Request: {path}")

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)
    monkeypatch.setattr(
        iserv_messenger_rooms, "resolve_display_names", lambda *a, **k: {}
    )

    messages = iserv_messenger_rooms.get_last_messages(
        None, {}, "https://matrix", ("Raum", "!r:server"), window_hours=0, now=NOW
    )

    assert not any("/event/" in path for path in calls)
    by_body = {m["body"]: m for m in messages}
    reply = by_body["Antwort"]["reply_to"]
    assert reply["event_id"] == "$p"
    assert reply["body"] == "Original"
    assert reply["sent_at"] == "2026-11-19T10:00:00Z"
    assert by_body["Original"]["event_id"] == "$p"


def test_get_last_messages_fetches_reply_targets_outside_fetched_pages(
    monkeypatch,
) -> None:
    """ Ziele außerhalb der geholten Seiten werden genau einmal (parallel) nachgeladen."""
    from urllib.parse import unquote

    ancient = _event("$ancient", NOW - timedelta(days=10), sender="@alice:server", body="Uralt")
    child = _event(
        "$c",
        NOW - timedelta(minutes=10),
        body="> <@alice:server> Uralt\n\nAntwort",
        content_extra={"m.relates_to": {"m.in_reply_to": {"event_id": "$ancient"}}},
    )
    old = _event("$old", NOW - timedelta(hours=5), body="alt")
    calls: list[str] = []

    def fake_matrix_get(session, base_url, auth, path, **kwargs):
        calls.append(path)
        if "/messages" in path:
            return {"chunk": [child, old], "end": "t2"}
        if "/event/" in path:
            event_id = unquote(path.rsplit("/", 1)[1])
            assert event_id == "$ancient"
            return ancient
        raise AssertionError(f"unerwarteter Upstream-Request: {path}")

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)
    monkeypatch.setattr(
        iserv_messenger_rooms, "resolve_display_names", lambda *a, **k: {}
    )

    messages = iserv_messenger_rooms.get_last_messages(
        None,
        {},
        "https://matrix",
        ("Raum", "!r:server"),
        since=NOW - timedelta(minutes=30),
        now=NOW,
    )

    event_gets = [p for p in calls if "/event/" in p]
    assert len(event_gets) == 1  # nur das fehlende Ziel, nicht pro Reply skalierend
    assert len(messages) == 1
    reply = messages[0]["reply_to"]
    assert reply["event_id"] == "$ancient"
    assert reply["body"] == "Uralt"


def test_get_unread_messages_resolves_replies_from_sync_timeline_without_event_gets(
    monkeypatch,
) -> None:
    """Unread-Replies lösen sich aus der Sync-Timeline ohne /event/-GETs."""
    parent = _event("$p", NOW - timedelta(hours=2), sender="@alice:server", body="Original")
    child = _event(
        "$c",
        NOW - timedelta(hours=1),
        sender="@bob:server",
        body="> <@alice:server> Original\n\nAntwort",
        content_extra={"m.relates_to": {"m.in_reply_to": {"event_id": "$p"}}},
    )
    sync = {"rooms": {"join": {"!a:server": _sync_room("Raum A", [parent, child], 2)}}}
    calls: list[str] = []

    def fake_matrix_get(session, base_url, auth, path, **kwargs):
        calls.append(path)
        if path.endswith("/sync"):
            return sync
        raise AssertionError(f"unerwarteter Upstream-Request: {path}")

    monkeypatch.setattr(iserv_messenger_rooms, "matrix_get", fake_matrix_get)
    monkeypatch.setattr(
        iserv_messenger_rooms, "resolve_display_names", lambda *a, **k: {}
    )

    rooms = iserv_messenger_rooms.get_unread_messages(
        None, {"user_id": "@me:server"}, "https://matrix", now=NOW
    )

    assert not any("/event/" in path for path in calls)
    assert len(rooms) == 1
    by_body = {m["body"]: m for m in rooms[0]["messages"]}
    reply = by_body["Antwort"]["reply_to"]
    assert reply["event_id"] == "$p"
    assert reply["body"] == "Original"




# ---------------------------------------------------------------------------
# Issue #24: Timeouts senken + Retry mit Backoff (iserv_http)
# ---------------------------------------------------------------------------

import iserv_mcp.http as iserv_http  # noqa: E402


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


class _FlakyWebResponse:
    def __init__(self, text: str, status_code: int) -> None:
        self.text = text
        self.status_code = status_code
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)


class _FlakyWebSession:
    """Listenseiten liefern die geplanten Statuscodes (500/401/...), dann 200."""

    def __init__(self, planned_statuses: list[int]) -> None:
        self.planned = list(planned_statuses)
        self.statuses: list[int] = []
        self.headers: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> _FlakyWebResponse:
        from urllib.parse import urlparse

        self.requests.append({"url": url, **kwargs})
        path = urlparse(url).path
        params = kwargs.get("params") or {}
        if path == "/iserv/exercise":
            status = self.planned.pop(0) if self.planned else 200
            self.statuses.append(status)
            return _FlakyWebResponse(
                list_page_html(_apply_filters(CURRENT_EXERCISES, params), "/c.csv"),
                status,
            )
        if path == "/iserv/exercise/past/exercise":
            status = self.planned.pop(0) if self.planned else 200
            self.statuses.append(status)
            return _FlakyWebResponse(
                list_page_html(_apply_filters(PAST_EXERCISES, params), "/p.csv"),
                status,
            )
        return _FlakyWebResponse("not found", 404)

    def close(self) -> None:
        pass


def test_homework_retries_transient_5xx_and_then_succeeds(monkeypatch) -> None:
    monkeypatch.setattr(iserv_http, "_sleep", lambda _s: None)
    session = _FlakyWebSession([500, 500])  # aktuelle Liste: 500, 500, dann 200
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({})
    assert [e["id"] for e in payload] == [9001, 101, 202, 303]
    assert session.statuses == [500, 500, 200, 200]  # Retry nur bei 5xx


def test_homework_does_not_retry_4xx(monkeypatch) -> None:
    # Stack-Semantik (Kontrakt B): die Transportschicht retried 4xx nie;
    # bei finaler 401-Antwort gibt es genau einmal Re-Auth + genau 1 Replay.
    # Der Mock antwortet deshalb dauerhaft 401 -> nach initial + Replay ist
    # Schluss mit upstream_error und genau 2 Requests.
    monkeypatch.setattr(iserv_http, "_sleep", lambda _s: None)
    session = _FlakyWebSession([401, 401])
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework_error({})
    assert payload["error"]["code"] == "upstream_error"
    assert session.statuses == [401, 401]  # initial + genau 1 Replay, kein Transport-Retry bei 4xx


class _DetailConnErrorSession(_FakeWebSession):
    def get(self, url: str, **kwargs: Any) -> _FakeWebResponse:
        from urllib.parse import urlparse

        if "/show/" in urlparse(url).path:
            self.requests.append({"url": url, **kwargs})
            raise requests.ConnectionError("Detail-Endpunkt kaputt")
        return super().get(url, **kwargs)


def test_homework_detail_connection_error_is_retried_then_skipped_per_entry(
    monkeypatch,
) -> None:
    monkeypatch.setattr(iserv_http, "_sleep", lambda _s: None)
    session = _DetailConnErrorSession()
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({"status": "past", "include_details": True})
    assert isinstance(payload, list) and len(payload) == 3
    assert all("description" not in e for e in payload)
    show_requests = [r for r in session.requests if "/show/" in r["url"]]
    # 3 Detailseiten x 3 Versuche (1 + 2 Retries), dann pro Eintrag uebersprungen
    assert len(show_requests) == 9
