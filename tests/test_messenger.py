from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import requests

import iserv_mcp.server as iserv_mcp_server
import iserv_mcp.messenger as iserv_messenger_rooms
from urllib.parse import unquote

from conftest import NOW, _event, _call_tool, _call_tool_list, _mock_messenger, _context_manager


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

# ---------------------------------------------------------------------------
# Issue #22: Displayname-Cache (TTL) + gebündelte Lookups
# (POST /iserv/messenger/api/lookup/account)
# ---------------------------------------------------------------------------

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
