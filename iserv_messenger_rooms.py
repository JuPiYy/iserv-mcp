"""Internal iServ Messenger client used by the Flask REST API."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
from urllib.parse import quote, urljoin, urlparse

import requests


# Default time window (in hours) applied by the messenger tools when the
# caller passes neither an explicit "since" nor "until" parameter.
# 0 (or a negative value) disables the default window.
DEFAULT_MESSAGE_WINDOW_HOURS = 24.0

# Timeline limit for the lightweight unread-count sync used by the
# ``context`` tool (see ``get_unread_count``): one event per room is enough
# to apply the lower time bound of the window, while the unread number
# itself comes from ``unread_notifications``. This keeps the sync payload
# small instead of pulling up to 1000 timeline events per room.
UNREAD_COUNT_TIMELINE_LIMIT = 1


def format_utc_timestamp(value: datetime) -> str:
    """Format a datetime as ISO-8601 in UTC with a "Z" suffix.

    Example: "2026-11-19T08:14:14Z". All timestamps in tool outputs use
    this format.
    """
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def resolve_time_window(
    since: datetime | None,
    until: datetime | None,
    window_hours: float = DEFAULT_MESSAGE_WINDOW_HOURS,
    *,
    now: datetime | None = None,
) -> tuple[datetime | None, datetime | None]:
    """Validate the time window and apply the default window if needed.

    The default window (the last ``window_hours`` hours) is applied ONLY
    when neither ``since`` nor ``until`` was given explicitly; any explicit
    bound overrides the default completely and no additional default is
    applied. ``window_hours <= 0`` disables the default window.
    """
    if isinstance(window_hours, bool) or not isinstance(
        window_hours, (int, float)
    ):
        raise ValueError("'window_hours' muss eine Zahl sein.")
    if window_hours < 0:
        raise ValueError("'window_hours' darf nicht negativ sein.")
    if since is not None and since.tzinfo is None:
        raise ValueError("'since' muss eine Zeitzone enthalten.")
    if until is not None and until.tzinfo is None:
        raise ValueError("'until' muss eine Zeitzone enthalten.")
    if since is not None and until is not None and since >= until:
        raise ValueError("'since' muss vor 'until' liegen.")
    if since is None and until is None and window_hours > 0:
        reference = now or datetime.now(timezone.utc)
        since = reference.astimezone(timezone.utc) - timedelta(
            hours=window_hours
        )
    return since, until


def parse_iso8601(value: str, field_name: str) -> datetime:
    """Parse a timezone-aware ISO-8601 timestamp and normalize it to UTC."""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError(
            f"'{field_name}' muss ein gültiger ISO-8601-Zeitstempel sein."
        ) from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"'{field_name}' muss eine Zeitzone enthalten.")
    return parsed.astimezone(timezone.utc)


def normalize_host(value: str) -> str:
    value = value.strip()
    if not value.startswith(("http://", "https://")):
        value = "https://" + value
    parsed = urlparse(value)
    if not parsed.netloc:
        raise ValueError("Ungültige iServ-URL")
    return f"{parsed.scheme}://{parsed.netloc}"


def login(session: requests.Session, base_url: str, username: str, password: str) -> None:
    login_url = urljoin(base_url, "/iserv/auth/login")
    home_url = urljoin(base_url, "/iserv/")
    session.get(login_url, timeout=20)
    response = session.post(
        login_url,
        data={"_username": username, "_password": password},
        allow_redirects=True,
        timeout=20,
    )
    response.raise_for_status()
    if "Anmeldung fehlgeschlagen" in response.text:
        raise RuntimeError("Anmeldung fehlgeschlagen. Benutzername oder Passwort prüfen.")

    home = session.get(home_url, allow_redirects=True, timeout=20)
    home.raise_for_status()
    if "Anmeldung fehlgeschlagen" in home.text:
        raise RuntimeError("Die iServ-Sitzung wurde nicht authentifiziert.")

    refresh = re.search(r"url=([^\"'\s>]+)", home.text, re.IGNORECASE)
    if refresh:
        redirect_url = urljoin(home.url, refresh.group(1).replace("&amp;", "&"))
        redirected = session.get(redirect_url, allow_redirects=True, timeout=20)
        redirected.raise_for_status()

    if not any(
        session.cookies.get(name)
        for name in ("IServSAT", "IServSATId", "IServSession")
    ):
        raise RuntimeError(
            "Keine iServ-Sitzung erkannt. Die Schule könnte einen abweichenden "
            "Login, SSO, CAPTCHA oder 2FA verwenden."
        )


def authenticate_messenger(
    session: requests.Session, base_url: str
) -> dict[str, str]:
    response = session.post(
        urljoin(base_url, "/iserv/messenger/authenticate"),
        headers={"Origin": base_url},
        timeout=20,
    )
    response.raise_for_status()
    data = response.json()
    required = ("access_token", "user_id", "home_server")
    missing = [key for key in required if not data.get(key)]
    if missing:
        message = data.get("message", "Unvollständige Messenger-Antwort")
        raise RuntimeError(f"{message}; fehlend: {', '.join(missing)}")
    return data


def matrix_headers(auth: dict[str, str]) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {auth['access_token']}",
        "Accept": "application/json",
    }


def matrix_get(
    session: requests.Session,
    matrix_base_url: str,
    auth: dict[str, str],
    path: str,
    **kwargs: object,
) -> dict:
    response = session.get(
        urljoin(matrix_base_url, path),
        headers=matrix_headers(auth),
        timeout=30,
        **kwargs,
    )
    response.raise_for_status()
    return response.json()


def resolve_display_names(
    session: requests.Session,
    base_url: str,
    user_ids: set[str],
) -> dict[str, str]:
    if not user_ids:
        return {}
    response = session.post(
        urljoin(base_url, "/iserv/messenger/api/lookup/account"),
        json={"identifiers": sorted(user_ids)},
        headers={"Origin": base_url, "Accept": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    accounts = response.json().get("accounts", {})
    return {
        user_id: account["displayName"]
        for user_id, account in accounts.items()
        if isinstance(account, dict) and account.get("displayName")
    }


def explicit_room_name(room_data: dict) -> str | None:
    events = [
        *room_data.get("state", {}).get("events", []),
        *room_data.get("timeline", {}).get("events", []),
    ]
    for event in reversed(events):
        if event.get("type") == "m.room.name":
            name = event.get("content", {}).get("name")
            if name:
                return name
    return None


def latest_message_sent_at(room_data: dict) -> str | None:
    timestamps = [
        event.get("origin_server_ts")
        for event in room_data.get("timeline", {}).get("events", [])
        if event.get("type") == "m.room.message"
        and isinstance(event.get("origin_server_ts"), int)
    ]
    if not timestamps:
        return None
    return format_utc_timestamp(
        datetime.fromtimestamp(max(timestamps) / 1000, tz=timezone.utc)
    )


def room_member_ids(room_data: dict, own_user_id: str) -> set[str]:
    return {
        event.get("state_key")
        for event in room_data.get("state", {}).get("events", [])
        if event.get("type") == "m.room.member"
        and event.get("content", {}).get("membership") == "join"
        and event.get("state_key")
        and event.get("state_key") != own_user_id
    }


def fetch_room_member_ids(
    session: requests.Session,
    matrix_base_url: str,
    auth: dict[str, str],
    room_id: str,
) -> set[str]:
    data = matrix_get(
        session,
        matrix_base_url,
        auth,
        f"/_matrix/client/v3/rooms/{room_id}/members",
        params={"not_membership": "leave"},
    )
    return {
        event.get("state_key")
        for event in data.get("chunk", [])
        if event.get("type") == "m.room.member"
        and event.get("content", {}).get("membership") == "join"
        and event.get("state_key")
        and event.get("state_key") != auth["user_id"]
    }


def fully_read_event_id(room_data: dict) -> str | None:
    for event in room_data.get("account_data", {}).get("events", []):
        if event.get("type") == "m.fully_read":
            event_id = event.get("content", {}).get("event_id")
            if event_id:
                return event_id
    return None


def named_rooms(
    data: dict,
    auth: dict[str, str],
    session: requests.Session,
    matrix_base_url: str,
) -> list[tuple[str, str]]:
    joined = data.get("rooms", {}).get("join", {})
    member_ids_by_room: dict[str, set[str]] = {}
    for room_id, room_data in joined.items():
        member_ids = room_member_ids(room_data, auth["user_id"])
        if not explicit_room_name(room_data):
            member_ids = member_ids or fetch_room_member_ids(
                session, matrix_base_url, auth, room_id
            )
        member_ids_by_room[room_id] = member_ids
    all_member_ids = {
        member_id for member_ids in member_ids_by_room.values() for member_id in member_ids
    }
    display_names = resolve_display_names(
        session, matrix_base_url, all_member_ids
    )
    rooms: list[tuple[str, str]] = []
    for room_id, room_data in joined.items():
        name = explicit_room_name(room_data)
        if not name:
            member_names = [
                display_names.get(member_id, member_id)
                for member_id in sorted(member_ids_by_room[room_id])
            ]
            name = ", ".join(member_names) if member_names else room_id
        rooms.append((name, room_id))
    return sorted(rooms, key=lambda item: item[0].casefold())


def list_rooms(
    session: requests.Session,
    auth: dict[str, str],
    matrix_base_url: str,
) -> list[tuple[str, str]]:
    data = matrix_get(
        session,
        matrix_base_url,
        auth,
        "/_matrix/client/v3/sync",
        params={"timeout": "0"},
    )
    return named_rooms(data, auth, session, matrix_base_url)


def list_room_details(
    session: requests.Session,
    auth: dict[str, str],
    matrix_base_url: str,
) -> list[dict]:
    data = matrix_get(
        session,
        matrix_base_url,
        auth,
        "/_matrix/client/v3/sync",
        params={"timeout": "0"},
    )
    joined = data.get("rooms", {}).get("join", {})
    names = {
        room_id: name
        for name, room_id in named_rooms(
            data, auth, session, matrix_base_url
        )
    }
    details = [
        {
            "name": names[room_id],
            "room_id": room_id,
            "last_message_sent_at": latest_message_sent_at(room_data),
        }
        for room_id, room_data in joined.items()
        if room_id in names
    ]
    return sorted(
        details,
        key=lambda room: room["last_message_sent_at"] or "",
        reverse=True,
    )


def find_room_by_id(
    session: requests.Session,
    auth: dict[str, str],
    matrix_base_url: str,
    room_id: str,
) -> tuple[str, str]:
    matches = [
        room
        for room in list_rooms(session, auth, matrix_base_url)
        if room[1] == room_id
    ]
    if not matches:
        raise ValueError(f"Kein Raum gefunden: {room_id}")
    return matches[0]


def message_from_event(
    event: dict,
    display_names: dict[str, str] | None = None,
    *,
    include_event_id: bool = False,
) -> dict | None:
    """Build the slim per-message structure from a Matrix event.

    A message contains only "sender", "body" and "sent_at" (ISO-8601 UTC
    with "Z" suffix). "room_name"/"room_id" live exclusively on the room
    object of the response, never per message. "event_id" is only included
    when it is needed for reply_to referencing (``include_event_id=True``,
    e.g. for a message that is referenced by another message's reply_to).
    The "media" block is reduced to "mxc_url", "filename" and "mimetype"
    (plus optional "size" and "download_url").
    """
    if event.get("type") != "m.room.message":
        return None
    content = event.get("content", {})
    if not isinstance(content, dict):
        content = {}
    message_type = content.get("msgtype")
    relates_to = content.get("m.relates_to", {})
    relates_to = relates_to if isinstance(relates_to, dict) else {}
    reply_to = relates_to.get("m.in_reply_to", {})
    reply_to = reply_to if isinstance(reply_to, dict) else {}
    reply_event_id = reply_to.get("event_id")
    new_content = content.get("m.new_content", {})
    if not isinstance(new_content, dict):
        new_content = {}
    if message_type == "m.text":
        body = new_content.get("body", content.get("body", ""))
        if reply_event_id and not new_content:
            body = re.sub(r"^> <@[^>]+>.*?\n\n", "", body, count=1, flags=re.DOTALL)
    elif message_type:
        body = f"[{message_type}] {content.get('body', '')}".strip()
    else:
        body = "[Unbekannter Nachrichtentyp]"

    timestamp = event.get("origin_server_ts")
    sent_at = None
    if isinstance(timestamp, int):
        sent_at = format_utc_timestamp(
            datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc)
        )
    sender = event.get("sender", "(unbekannter Absender)")
    message = {
        "sender": (display_names or {}).get(sender, sender),
        "body": body,
        "sent_at": sent_at,
    }
    if include_event_id:
        message["event_id"] = event.get("event_id", "")
    media_url = content.get("url")
    if isinstance(media_url, str) and media_url.startswith("mxc://"):
        info = content.get("info")
        info = info if isinstance(info, dict) else {}
        filename = content.get("filename") or content.get("body")
        media: dict = {"mxc_url": media_url}
        if filename:
            media["filename"] = filename
        if info.get("mimetype"):
            media["mimetype"] = info["mimetype"]
        if info.get("size") is not None:
            media["size"] = info["size"]
        media["download_url"] = (
            f"/api/media/download?mxc={quote(media_url, safe='')}"
        )
        message["media"] = media
    if reply_event_id:
        message["reply_to"] = {"event_id": reply_event_id}
    return message


def resolve_replies(
    session: requests.Session,
    matrix_base_url: str,
    auth: dict[str, str],
    messages: list[dict],
    room: tuple[str, str],
) -> None:
    reply_ids = {
        message["reply_to"]["event_id"]
        for message in messages
        if message.get("reply_to", {}).get("event_id")
    }
    resolved: dict[str, dict] = {}
    sender_ids: set[str] = set()
    for event_id in reply_ids:
        try:
            event = matrix_get(
                session,
                matrix_base_url,
                auth,
                f"/_matrix/client/v3/rooms/{quote(room[1], safe='')}/event/"
                f"{quote(event_id, safe='')}",
            )
        except requests.RequestException:
            continue
        sender = event.get("sender")
        if sender:
            sender_ids.add(sender)
        resolved[event_id] = event
    display_names = resolve_display_names(session, matrix_base_url, sender_ids)
    for message in messages:
        reply = message.get("reply_to")
        event = resolved.get(reply.get("event_id")) if reply else None
        if not event:
            continue
        parsed = message_from_event(
            event, display_names, include_event_id=True
        )
        if parsed:
            message["reply_to"] = parsed


def _mark_referenced_event_ids(messages: list[tuple[str | None, dict]]) -> None:
    """Add "event_id" only to messages referenced by another reply_to."""
    referenced = {
        message.get("reply_to", {}).get("event_id")
        for _, message in messages
        if isinstance(message.get("reply_to"), dict)
    }
    for event_id, message in messages:
        if event_id and event_id in referenced:
            message["event_id"] = event_id


def _within_time_window(
    timestamp: int,
    since: datetime | None,
    until: datetime | None,
) -> bool:
    sent_at = datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc)
    if since is not None and sent_at < since.astimezone(timezone.utc):
        return False
    if until is not None and sent_at >= until.astimezone(timezone.utc):
        return False
    return True


def get_last_messages(
    session: requests.Session,
    auth: dict[str, str],
    matrix_base_url: str,
    room: tuple[str, str],
    since: datetime | None = None,
    until: datetime | None = None,
    window_hours: float = DEFAULT_MESSAGE_WINDOW_HOURS,
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Return the messages of one room, newest first, as slim dicts.

    Unless the caller passes an explicit "since" or "until", the result is
    restricted to the last "window_hours" hours (default: 24). When a lower
    bound is active, backwards pagination stops as soon as events older than
    the bound are reached, so large rooms no longer paginate back to the
    beginning of the room.
    """
    since, until = resolve_time_window(since, until, window_hours, now=now)
    messages: list[tuple[str | None, dict]] = []
    sender_ids: set[str] = set()
    pagination_token: str | None = None
    while True:
        params: dict[str, object] = {
            "limit": 100,
            "dir": "b",
        }
        if pagination_token:
            params["from"] = pagination_token
        data = matrix_get(
            session,
            matrix_base_url,
            auth,
            f"/_matrix/client/v3/rooms/{room[1]}/messages",
            params=params,
        )
        events = data.get("chunk", [])
        reached_lower_bound = False
        for event in events:
            timestamp = event.get("origin_server_ts")
            if not isinstance(timestamp, int):
                continue
            if since is not None and not _within_time_window(
                timestamp, since, None
            ):
                # dir=b returns newest first: once an event is older than
                # the lower bound, all remaining events are older, too.
                reached_lower_bound = True
                continue
            if until is not None and not _within_time_window(
                timestamp, None, until
            ):
                continue
            if parsed := message_from_event(event):
                messages.append((event.get("event_id"), parsed))
        sender_ids.update(
            event.get("sender")
            for event in events
            if event.get("type") == "m.room.message" and event.get("sender")
        )

        next_token = data.get("end")
        if (
            not events
            or not next_token
            or next_token == pagination_token
            or reached_lower_bound
        ):
            break
        pagination_token = next_token
    _mark_referenced_event_ids(messages)
    display_names = resolve_display_names(session, matrix_base_url, sender_ids)
    for _, message in messages:
        message["sender"] = display_names.get(message["sender"], message["sender"])
    resolve_replies(
        session,
        matrix_base_url,
        auth,
        [message for _, message in messages],
        room,
    )

    return sorted(
        (message for _, message in messages),
        key=lambda message: message["sent_at"] or "",
        reverse=True,
    )


def get_unread_messages(
    session: requests.Session,
    auth: dict[str, str],
    matrix_base_url: str,
    since: datetime | None = None,
    until: datetime | None = None,
    window_hours: float = DEFAULT_MESSAGE_WINDOW_HOURS,
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Return unread messages grouped per room, newest first.

    The result is a list of room objects:
    {"room_id": ..., "room_name": ..., "messages": [...]}. "room_id" and
    "room_name" appear only on the room level; each message contains only
    "sender", "body" and "sent_at" (plus "event_id" when needed for
    reply_to referencing, and optional "media" / "reply_to").

    Unless the caller passes an explicit "since" or "until", only unread
    messages of the last "window_hours" hours (default: 24) are returned.
    Rooms without messages inside the window are omitted.
    """
    since, until = resolve_time_window(since, until, window_hours, now=now)
    data = matrix_get(
        session,
        matrix_base_url,
        auth,
        "/_matrix/client/v3/sync",
        params={
            "timeout": "0",
            "filter": json.dumps(
                {
                    "room": {
                        "timeline": {"limit": 1000},
                        "state": {"lazy_load_members": True},
                    }
                },
                separators=(",", ":"),
            ),
        },
    )
    rooms: list[dict] = []
    for room_id, room_data in data.get("rooms", {}).get("join", {}).items():
        count = room_data.get("unread_notifications", {}).get("notification_count", 0)
        if not count:
            continue
        name = explicit_room_name(room_data)
        if not name:
            member_ids = room_member_ids(room_data, auth["user_id"])
            member_ids = member_ids or fetch_room_member_ids(
                session, matrix_base_url, auth, room_id
            )
            names = resolve_display_names(session, matrix_base_url, member_ids)
            name = ", ".join(
                names.get(member_id, member_id)
                for member_id in sorted(member_ids)
            ) or room_id
        room = (name, room_id)
        events = room_data.get("timeline", {}).get("events", [])

        marker = fully_read_event_id(room_data)
        if marker in {event.get("event_id") for event in events}:
            events = events[
                next(
                    index
                    for index, event in enumerate(events)
                    if event.get("event_id") == marker
                )
                + 1 :
            ]
        else:
            message_events = [
                event for event in events if event.get("type") == "m.room.message"
            ]
            events = message_events[-count:]
        messages: list[tuple[str | None, dict]] = []
        sender_ids: set[str] = set()
        for event in events:
            timestamp = event.get("origin_server_ts")
            if not isinstance(timestamp, int):
                continue
            if not _within_time_window(timestamp, since, until):
                continue
            if parsed := message_from_event(event):
                messages.append((event.get("event_id"), parsed))
            if event.get("type") == "m.room.message" and event.get("sender"):
                sender_ids.add(event.get("sender"))
        if not messages:
            continue
        _mark_referenced_event_ids(messages)
        display_names = resolve_display_names(session, matrix_base_url, sender_ids)
        for _, message in messages:
            message["sender"] = display_names.get(
                message["sender"], message["sender"]
            )
        room_messages = [message for _, message in messages]
        resolve_replies(session, matrix_base_url, auth, room_messages, room)
        rooms.append(
            {
                "room_id": room_id,
                "room_name": name,
                "messages": sorted(
                    room_messages,
                    key=lambda message: message["sent_at"] or "",
                    reverse=True,
                ),
            }
        )
    return sorted(
        rooms,
        key=lambda room: room["messages"][0]["sent_at"] or "",
        reverse=True,
    )


def get_unread_count(
    session: requests.Session,
    auth: dict[str, str],
    matrix_base_url: str,
    since: datetime | None = None,
    until: datetime | None = None,
    window_hours: float = DEFAULT_MESSAGE_WINDOW_HOURS,
    *,
    now: datetime | None = None,
) -> int:
    """Return only the NUMBER of unread messages across all joined rooms.

    Lightweight variant of :func:`get_unread_messages`, used by the
    ``context`` tool which needs nothing but the unread count: it performs
    a single ``/_matrix/client/v3/sync`` with a minimal filter
    (``timeline.limit = UNREAD_COUNT_TIMELINE_LIMIT``, lazy-loaded state)
    and evaluates only ``unread_notifications.notification_count`` per
    room — no member fetches, no display-name lookups, no reply
    resolution, no per-message parsing.

    Semantics: sum of the unread messages inside the time window. The
    default window (last ``window_hours`` hours, 24 by default) is applied
    as in :func:`get_unread_messages`; a room whose newest timeline event
    lies before the lower bound ``since`` cannot contain unread messages
    inside the window and contributes 0. Unread messages are always the
    newest messages of a room, so rooms with recent activity contribute
    their full ``notification_count``.

    Read-only: nothing is marked as read.
    """
    since, until = resolve_time_window(since, until, window_hours, now=now)
    data = matrix_get(
        session,
        matrix_base_url,
        auth,
        "/_matrix/client/v3/sync",
        params={
            "timeout": "0",
            "filter": json.dumps(
                {
                    "room": {
                        "timeline": {"limit": UNREAD_COUNT_TIMELINE_LIMIT},
                        "state": {"lazy_load_members": True},
                    }
                },
                separators=(",", ":"),
            ),
        },
    )
    total = 0
    for room_data in data.get("rooms", {}).get("join", {}).values():
        count = room_data.get("unread_notifications", {}).get(
            "notification_count", 0
        )
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            continue
        if since is not None:
            newest_ts = max(
                (
                    event.get("origin_server_ts")
                    for event in room_data.get("timeline", {}).get("events", [])
                    if isinstance(event.get("origin_server_ts"), int)
                ),
                default=None,
            )
            if newest_ts is None:
                # no timeline events at all -> nothing inside the window
                continue
            newest = datetime.fromtimestamp(newest_ts / 1000, tz=timezone.utc)
            if newest < since.astimezone(timezone.utc):
                continue
        total += count
    return total
