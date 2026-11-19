from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from mcp.server.fastmcp import FastMCP

import iserv_mcp_server
import iserv_messenger_rooms
from iserv_mcp_server import IservMcpError


NOW = datetime(2026, 11, 19, 12, 0, 0, tzinfo=timezone.utc)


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
        "iserv_context",
        "iserv_list_rooms",
        "iserv_messages",
        "iserv_unread_messages",
        "iserv_download_media",
    }
    assert tools["iserv_messages"].inputSchema["required"] == ["room_ids"]
    assert "window_hours" in tools["iserv_messages"].inputSchema["properties"]
    assert "window_hours" in tools["iserv_unread_messages"].inputSchema["properties"]
    assert not any(name.startswith(("send", "mark", "write", "delete")) for name in tools)


def test_situational_context_has_clock_and_unread_status(monkeypatch) -> None:
    monkeypatch.setattr(
        iserv_mcp_server,
        "authenticated_session",
        lambda: _context_manager(
            object(),
            {},
            "https://example.test",
            unread=[
                {
                    "room_id": "!raum:server",
                    "room_name": "Raum",
                    "messages": [
                        {
                            "sender": "Max",
                            "body": "Hallo",
                            "sent_at": "2026-11-19T10:00:00Z",
                        }
                    ],
                }
            ],
        ),
    )
    payload = _call_tool_text("iserv_context", {})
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


def test_messages_rejects_invalid_window_hours() -> None:
    assert (
        "invalid_window_hours"
        in _call_tool_text(
            "iserv_messages", {"room_ids": ["!ok:server"], "window_hours": -5}
        )
    )


def test_unread_messages_rejects_invalid_timestamps_and_window() -> None:
    assert (
        "invalid_timestamp"
        in _call_tool_text("iserv_unread_messages", {"since": "garbage"})
    )
    assert (
        "invalid_timestamp"
        in _call_tool_text("iserv_unread_messages", {"until": "2026-01-01T00:00:00"})
    )
    assert (
        "invalid_timestamp_range"
        in _call_tool_text(
            "iserv_unread_messages",
            {
                "since": "2026-01-02T00:00:00Z",
                "until": "2026-01-01T00:00:00Z",
            },
        )
    )
    assert (
        "invalid_window_hours"
        in _call_tool_text("iserv_unread_messages", {"window_hours": -1})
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
    payload = _call_tool_list("iserv_messages", {"room_ids": ["!raum:server"]})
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
        "iserv_messages",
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
    assert captured["window_hours"] == 24.0


def test_messages_without_time_params_passes_default_window(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    _mock_messenger(monkeypatch, captured=captured)
    payload = _call_tool("iserv_messages", {"room_ids": ["!raum:server"]})
    assert "invalid" not in json.dumps(payload)
    # ohne explizite since/until: Default-Fenster (24h) wird im Backend angewendet
    assert captured["since"] is None
    assert captured["until"] is None
    assert captured["window_hours"] == 24.0


def test_messages_custom_window_hours_is_passed_through(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    _mock_messenger(monkeypatch, captured=captured)
    _call_tool(
        "iserv_messages", {"room_ids": ["!raum:server"], "window_hours": 2}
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

    payload = _call_tool_list("iserv_unread_messages", {})
    assert captured == {"since": None, "until": None, "window_hours": 24.0}
    assert payload[0]["room_id"] == "!a:server"
    assert payload[0]["room_name"] == "Raum A"
    assert set(payload[0]["messages"][0]) == {"sender", "body", "sent_at"}

    payload = _call_tool_list(
        "iserv_unread_messages",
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
