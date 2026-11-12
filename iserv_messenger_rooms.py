"""Internal iServ Messenger client used by the Flask REST API."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from urllib.parse import quote, urljoin, urlparse

import requests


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
    return datetime.fromtimestamp(
        max(timestamps) / 1000, tz=timezone.utc
    ).astimezone().isoformat(timespec="seconds")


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
    room: tuple[str, str],
    display_names: dict[str, str] | None = None,
) -> dict | None:
    if event.get("type") != "m.room.message":
        return None
    content = event.get("content", {})
    message_type = content.get("msgtype")
    relates_to = content.get("m.relates_to", {})
    reply_to = relates_to.get("m.in_reply_to", {})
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
    sent_at = "unbekannte Zeit"
    if timestamp:
        sent_at = datetime.fromtimestamp(
            timestamp / 1000, tz=timezone.utc
        ).astimezone().isoformat(timespec="seconds")
    sender = event.get("sender", "(unbekannter Absender)")
    message = {
        "room_name": room[0],
        "room_id": room[1],
        "sender": (display_names or {}).get(sender, sender),
        "body": body,
        "sent_at": sent_at,
        "event_id": event.get("event_id", ""),
    }
    media_url = content.get("url")
    if isinstance(media_url, str) and media_url.startswith("mxc://"):
        info = content.get("info")
        info = info if isinstance(info, dict) else {}
        filename = content.get("filename") or content.get("body")
        media = {"mxc_url": media_url}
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
        parsed = message_from_event(event, room, display_names)
        if parsed:
            message["reply_to"] = parsed


def get_last_messages(
    session: requests.Session,
    auth: dict[str, str],
    matrix_base_url: str,
    room: tuple[str, str],
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[dict]:
    if since is not None and since.tzinfo is None:
        raise ValueError("'since' muss eine Zeitzone enthalten.")
    if until is not None and until.tzinfo is None:
        raise ValueError("'until' muss eine Zeitzone enthalten.")
    if since is not None and until is not None and since >= until:
        raise ValueError("'since' muss vor 'until' liegen.")
    messages: list[dict] = []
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
        for event in events:
            timestamp = event.get("origin_server_ts")
            if not isinstance(timestamp, int):
                continue
            sent_at = datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc)
            if since is not None and sent_at < since.astimezone(timezone.utc):
                continue
            if until is not None and sent_at >= until.astimezone(timezone.utc):
                continue
            if parsed := message_from_event(event, room):
                messages.append(parsed)
        sender_ids.update(
            event.get("sender")
            for event in events
            if event.get("type") == "m.room.message" and event.get("sender")
        )
        next_token = data.get("end")
        if not events or not next_token or next_token == pagination_token:
            break
        pagination_token = next_token
    display_names = resolve_display_names(session, matrix_base_url, sender_ids)
    for message in messages:
        message["sender"] = display_names.get(message["sender"], message["sender"])
    resolve_replies(session, matrix_base_url, auth, messages, room)
    return sorted(
        messages,
        key=lambda message: message["sent_at"],
        reverse=True,
    )


def get_unread_messages(
    session: requests.Session,
    auth: dict[str, str],
    matrix_base_url: str,
) -> list[dict]:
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
    unread: list[dict] = []
    sender_ids: set[str] = set()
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
        unread.extend(
            parsed
            for event in events
            if (parsed := message_from_event(event, room)) is not None
        )
        sender_ids.update(
            event.get("sender")
            for event in room_data.get("timeline", {}).get("events", [])
            if event.get("type") == "m.room.message" and event.get("sender")
        )
    display_names = resolve_display_names(session, matrix_base_url, sender_ids)
    for message in unread:
        message["sender"] = display_names.get(message["sender"], message["sender"])
    for room_id, room_messages in _messages_by_room(unread):
        resolve_replies(
            session,
            matrix_base_url,
            auth,
            room_messages,
            (room_messages[0]["room_name"], room_id),
        )
    return sorted(unread, key=lambda message: message["sent_at"], reverse=True)


def _messages_by_room(messages: list[dict]) -> list[tuple[str, list[dict]]]:
    grouped: dict[str, list[dict]] = {}
    for message in messages:
        grouped.setdefault(message["room_id"], []).append(message)
    return list(grouped.items())


def print_messages(messages: list[dict]) -> None:
    if not messages:
        print("Keine passenden Nachrichten gefunden.")
        return
    for message in messages:
        print(
            f"[{message['sent_at']}] {message['room_name']} | "
            f"{message['sender']}: {message['body']}"
        )
