"""Gemeinsame Fixtures und Helfer der iserv_mcp-Tests.

Fuegt das scripts/-Verzeichnis (mock_iserv & Co.) zum sys.path hinzu,
damit Tests und Hilfsskripte dieselben Mocks importieren koennen.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

import iserv_mcp.server as iserv_mcp_server
import iserv_mcp.messenger as iserv_messenger_rooms

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


NOW = datetime(2026, 11, 19, 12, 0, 0, tzinfo=timezone.utc)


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


@pytest.fixture(autouse=True)
def _reset_iserv_session_cache():
    """The upstream session cache is process-global (issue #17): reset it
    around every test so the tests stay isolated from each other."""
    iserv_mcp_server.reset_session_cache()
    yield
    iserv_mcp_server.reset_session_cache()


@pytest.fixture(autouse=True)
def _clean_displayname_cache():
    """Modul-weiten Displayname-Cache zwischen Tests leeren."""
    iserv_messenger_rooms.clear_displayname_cache()
    yield
    iserv_messenger_rooms.clear_displayname_cache()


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


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
