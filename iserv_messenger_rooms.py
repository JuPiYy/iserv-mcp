"""Internal iServ Messenger client used by the Flask REST API."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import re
import threading
import time
from urllib.parse import quote, urljoin, urlparse

import requests

import iserv_http


# Default time window (in hours) applied by the messenger tools when the
# caller passes neither an explicit "since" nor "until" parameter.
# 0 (or a negative value) disables the default window.
DEFAULT_MESSAGE_WINDOW_HOURS = 24.0

# Maximum number of parallel GETs used to fetch reply events that are not
# already available locally (bounded thread pool, Issue #18).
REPLY_FETCH_MAX_WORKERS = 8


# ---------------------------------------------------------------------------
# Displayname cache (performance: Issue #22)
#
# POST /iserv/messenger/api/lookup/account is comparatively expensive, so
# resolved user_id -> displayName pairs are cached per process with a short
# TTL. The TTL (seconds) can be configured via the environment variable
# ISERV_DISPLAYNAME_CACHE_TTL (default: 300; a value <= 0 disables the
# cache). Accounts without a displayName are cached as None (negative
# caching) so repeated lookups for them do not hit the upstream again.
# ---------------------------------------------------------------------------

DEFAULT_DISPLAYNAME_CACHE_TTL_SECONDS = 300.0
DISPLAYNAME_CACHE_MAX_ENTRIES = 10_000

# (base_url, user_id) -> (expires_at_monotonic, display_name | None)
_displayname_cache: dict[tuple[str, str], tuple[float, str | None]] = {}
_displayname_cache_lock = threading.Lock()
# Single-flight lock: at most one lookup POST in flight per process.
_displayname_lookup_lock = threading.Lock()


def displayname_cache_ttl() -> float:
    """TTL of the displayname cache in seconds (env-overridable)."""
    raw = os.environ.get("ISERV_DISPLAYNAME_CACHE_TTL")
    if raw is None or not raw.strip():
        return DEFAULT_DISPLAYNAME_CACHE_TTL_SECONDS
    try:
        return float(raw)
    except (TypeError, ValueError):
        return DEFAULT_DISPLAYNAME_CACHE_TTL_SECONDS


def clear_displayname_cache() -> None:
    """Drop all cached displayname entries (used by tests)."""
    with _displayname_cache_lock:
        _displayname_cache.clear()


def _cached_display_names(
    base_url: str, user_ids: set[str]
) -> tuple[dict[str, str], set[str]]:
    """Split user_ids into (cached positive names, ids needing a lookup)."""
    now = time.monotonic()
    cached: dict[str, str] = {}
    missing: set[str] = set()
    with _displayname_cache_lock:
        for user_id in user_ids:
            entry = _displayname_cache.get((base_url, user_id))
            if entry is None or now >= entry[0]:
                missing.add(user_id)
            elif entry[1] is not None:
                cached[user_id] = entry[1]
    return cached, missing


def _store_display_names(base_url: str, names: dict[str, str | None]) -> None:
    """Store lookup results (a value of None = account has no displayName)."""
    ttl = displayname_cache_ttl()
    if ttl <= 0 or not names:
        return
    expires_at = time.monotonic() + ttl
    with _displayname_cache_lock:
        if len(_displayname_cache) + len(names) > DISPLAYNAME_CACHE_MAX_ENTRIES:
            # evict expired entries first; if still too large, start fresh
            now = time.monotonic()
            for key in [k for k, (exp, _) in _displayname_cache.items() if now >= exp]:
                del _displayname_cache[key]
            if len(_displayname_cache) + len(names) > DISPLAYNAME_CACHE_MAX_ENTRIES:
                _displayname_cache.clear()
        for user_id, name in names.items():
            _displayname_cache[(base_url, user_id)] = (expires_at, name)
# Timeline limit for the lightweight unread-count sync used by the
# ``context`` tool (see ``get_unread_count``): one event per room is enough
# to apply the lower time bound of the window, while the unread number
# itself comes from ``unread_notifications``. This keeps the sync payload
# small instead of pulling up to 1000 timeline events per room.
UNREAD_COUNT_TIMELINE_LIMIT = 1
# Page size for backwards pagination of /_matrix/client/v3/rooms/{id}/messages
# (issue #23). Pages are strictly sequential — the "from" token of page N+1
# is the opaque "end" token of page N — so the number of serial requests for
# a full room history is ceil(history_events / MESSAGES_PAGE_LIMIT). With
# 1000 events per request a 5000-message room needs 5 data requests instead
# of 50 (limit=100). If a server ever rejects the larger page size with
# HTTP 400, get_last_messages() falls back to LEGACY_MESSAGES_PAGE_LIMIT.
MESSAGES_PAGE_LIMIT = 1000
LEGACY_MESSAGES_PAGE_LIMIT = 100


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
    iserv_http.get(session, login_url)
    response = iserv_http.post(
        session,
        login_url,
        data={"_username": username, "_password": password},
        allow_redirects=True,
    )
    response.raise_for_status()
    if "Anmeldung fehlgeschlagen" in response.text:
        raise RuntimeError("Anmeldung fehlgeschlagen. Benutzername oder Passwort prüfen.")

    home = iserv_http.get(session, home_url, allow_redirects=True)
    home.raise_for_status()
    if "Anmeldung fehlgeschlagen" in home.text:
        raise RuntimeError("Die iServ-Sitzung wurde nicht authentifiziert.")

    refresh = re.search(r"url=([^\"'\s>]+)", home.text, re.IGNORECASE)
    if refresh:
        redirect_url = urljoin(home.url, refresh.group(1).replace("&amp;", "&"))
        redirected = iserv_http.get(session, redirect_url, allow_redirects=True)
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
    response = iserv_http.post(
        session,
        urljoin(base_url, "/iserv/messenger/authenticate"),
        headers={"Origin": base_url},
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
    response = iserv_http.get(
        session,
        urljoin(matrix_base_url, path),
        headers=matrix_headers(auth),
        **kwargs,
    )
    response.raise_for_status()
    return response.json()


def resolve_display_names(
    session: requests.Session,
    base_url: str,
    user_ids: set[str],
) -> dict[str, str]:
    """Resolve user_ids to display names with ONE batched lookup POST.

    Results are cached per process with a short TTL
    (ISERV_DISPLAYNAME_CACHE_TTL, default 300 s): repeated calls with the
    same user_ids do not trigger another upstream request (cache hit).
    Only accounts that actually have a displayName are returned; callers
    fall back to the raw user_id for the rest (unchanged behaviour).
    """
    if not user_ids:
        return {}
    cached, missing = _cached_display_names(base_url, set(user_ids))
    if missing:
        # single-flight: at most one lookup POST in flight per process
        with _displayname_lookup_lock:
            still_cached, missing = _cached_display_names(base_url, missing)
            cached.update(still_cached)
            if missing:
                response = iserv_http.post(
                    session,
                    urljoin(base_url, "/iserv/messenger/api/lookup/account"),
                    json={"identifiers": sorted(missing)},
                    headers={"Origin": base_url, "Accept": "application/json"},
                )
                response.raise_for_status()
                accounts = response.json().get("accounts", {})
                resolved = {
                    user_id: account["displayName"]
                    for user_id, account in accounts.items()
                    if isinstance(account, dict) and account.get("displayName")
                }
                _store_display_names(
                    base_url,
                    {user_id: resolved.get(user_id) for user_id in missing},
                )
                cached.update(resolved)
    return {user_id: name for user_id, name in cached.items() if user_id in user_ids}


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
    # Independent member fetches (one per unnamed room) run on a bounded
    # thread pool instead of sequentially (issue #24).
    rooms_needing_fetch: list[str] = []
    for room_id, room_data in joined.items():
        member_ids = room_member_ids(room_data, auth["user_id"])
        if not explicit_room_name(room_data) and not member_ids:
            rooms_needing_fetch.append(room_id)
        member_ids_by_room[room_id] = member_ids
    fetched = iserv_http.run_parallel(
        lambda room_id: fetch_room_member_ids(session, matrix_base_url, auth, room_id),
        rooms_needing_fetch,
    )
    for room_id, member_ids in zip(rooms_needing_fetch, fetched):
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


def list_rooms_by_id(
    session: requests.Session,
    auth: dict[str, str],
    matrix_base_url: str,
) -> dict[str, tuple[str, str]]:
    """Index all joined rooms by room_id with exactly ONE Matrix sync.

    ``list_rooms()`` performs a full ``/_matrix/client/v3/sync`` (plus member
    fetches for unnamed rooms and one display-name lookup). Calling it once
    per requested room — as ``find_room_by_id()`` did historically — costs
    one full sync per room. This helper resolves the room list exactly once
    per call so that N requested room_ids cause exactly 1 sync instead of N.
    """
    return {
        room[1]: room for room in list_rooms(session, auth, matrix_base_url)
    }


def find_room_by_id(
    session: requests.Session,
    auth: dict[str, str],
    matrix_base_url: str,
    room_id: str,
) -> tuple[str, str]:
    room = list_rooms_by_id(session, auth, matrix_base_url).get(room_id)
    if room is None:
        raise ValueError(f"Kein Raum gefunden: {room_id}")
    return room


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


def collect_reply_ids(messages: list[dict]) -> set[str]:
    """Collect the event_ids referenced by reply_to of the given messages."""
    return {
        message["reply_to"]["event_id"]
        for message in messages
        if message.get("reply_to", {}).get("event_id")
    }


def fetch_reply_events(
    session: requests.Session,
    matrix_base_url: str,
    auth: dict[str, str],
    reply_ids: set[str],
    room_id: str,
) -> tuple[dict[str, dict], set[str]]:
    """Fetch referenced reply events (one GET per event) with a bounded
    thread pool (at most REPLY_FETCH_MAX_WORKERS in parallel, Issue #18).

    Events that cannot be fetched are skipped (unchanged behaviour).
    Returns (resolved event_id -> event, sender ids of the reply events) so
    callers can bundle all sender ids into a single displayname lookup.
    """
    resolved: dict[str, dict] = {}
    sender_ids: set[str] = set()
    ids = sorted(reply_ids)
    if not ids:
        return resolved, sender_ids

    def _fetch(event_id: str) -> tuple[str, dict | None]:
        try:
            return event_id, matrix_get(
                session,
                matrix_base_url,
                auth,
                f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/event/"
                f"{quote(event_id, safe='')}",
            )
        except requests.RequestException:
            return event_id, None

    # Independent reply-event fetches run on a bounded thread pool via
    # iserv_http.run_parallel (issue #24 transport) with the issue #18 bound
    # REPLY_FETCH_MAX_WORKERS; pool.map preserves the input order.
    for event_id, event in iserv_http.run_parallel(
        _fetch, ids, max_workers=REPLY_FETCH_MAX_WORKERS
    ):
        if event is None:
            continue
        sender = event.get("sender")
        if sender:
            sender_ids.add(sender)
        resolved[event_id] = event
    return resolved, sender_ids


def apply_resolved_replies(
    messages: list[dict],
    resolved: dict[str, dict],
    display_names: dict[str, str],
) -> None:
    """Replace reply_to references of the given messages with the parsed event."""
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


def resolve_replies(
    session: requests.Session,
    matrix_base_url: str,
    auth: dict[str, str],
    messages: list[dict],
    room: tuple[str, str],
    known_events: dict[str, dict] | None = None,
) -> None:
    """Resolve the ``reply_to`` references of the given messages in place.

    Reply targets that are already available locally (``known_events``, e.g.
    the events fetched while paginating the room or the sync timeline) are
    resolved WITHOUT any upstream request (Issue #18). Only the remaining
    targets are fetched - in parallel with a bounded thread pool
    (REPLY_FETCH_MAX_WORKERS) - via
    ``GET /_matrix/client/v3/rooms/{roomId}/event/{eventId}``. A failing
    fetch of a single event is skipped and leaves that message's
    ``reply_to`` unchanged (``{"event_id": ...}``). All sender ids are then
    passed ONCE to resolve_display_names (Issue #22 TTL cache makes this
    O(1) Lookup-POSTs per tool call) before apply_resolved_replies runs.
    """
    reply_ids = collect_reply_ids(messages)
    if not reply_ids:
        return
    known_events = known_events or {}
    resolved: dict[str, dict] = {}
    sender_ids: set[str] = set()
    missing_ids: set[str] = set()
    for event_id in reply_ids:
        event = known_events.get(event_id)
        if event is not None:
            resolved[event_id] = event
            if isinstance(event.get("sender"), str):
                sender_ids.add(event["sender"])
        else:
            missing_ids.add(event_id)
    if missing_ids:
        fetched, fetched_senders = fetch_reply_events(
            session, matrix_base_url, auth, missing_ids, room[1]
        )
        resolved.update(fetched)
        sender_ids |= fetched_senders
    display_names = resolve_display_names(session, matrix_base_url, sender_ids)
    apply_resolved_replies(messages, resolved, display_names)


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

    Pagination requests up to ``MESSAGES_PAGE_LIMIT`` events per call
    (instead of the legacy 100), which reduces the number of serial
    /messages requests for a full room history by the same factor; pages
    stay sequential because each "from" token is the previous page's
    opaque "end" token.
    """
    since, until = resolve_time_window(since, until, window_hours, now=now)
    messages: list[tuple[str | None, dict]] = []
    sender_ids: set[str] = set()
    events_by_id: dict[str, dict] = {}
    pagination_token: str | None = None
    page_limit = MESSAGES_PAGE_LIMIT
    while True:
        params: dict[str, object] = {
            "limit": page_limit,
            "dir": "b",
        }
        if pagination_token:
            params["from"] = pagination_token
        try:
            data = matrix_get(
                session,
                matrix_base_url,
                auth,
                f"/_matrix/client/v3/rooms/{room[1]}/messages",
                params=params,
            )
        except requests.HTTPError as error:
            # Defensive fallback: if the server rejects the large page size
            # with 400 Bad Request, retry the first page once with the
            # legacy limit. Later pages are never retried — their "from"
            # token already belongs to a page size the server accepted.
            response = getattr(error, "response", None)
            if (
                pagination_token is None
                and page_limit != LEGACY_MESSAGES_PAGE_LIMIT
                and response is not None
                and getattr(response, "status_code", None) == 400
            ):
                page_limit = LEGACY_MESSAGES_PAGE_LIMIT
                continue
            raise
        events = data.get("chunk", [])
        reached_lower_bound = False
        for event in events:
            event_id = event.get("event_id")
            if isinstance(event_id, str) and event_id:
                # keep every fetched event so reply targets inside the
                # fetched pages can be resolved without extra requests
                events_by_id[event_id] = event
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
    room_messages = [message for _, message in messages]
    # Bundle message senders and reply senders into ONE displayname lookup
    # (the cache makes repeated ids across calls free, see Issue #22).
    # Reply senders of targets inside the fetched pages come from
    # events_by_id (no extra requests); only truly missing reply targets
    # are fetched once via the bounded pool (Issue #18) and added to the
    # same lookup set, so the Lookup-POST stays O(1) per call.
    reply_ids = collect_reply_ids(room_messages)
    reply_sender_ids = {
        event["sender"]
        for reply_id in reply_ids
        if (event := events_by_id.get(reply_id)) is not None
        and isinstance(event.get("sender"), str)
    }
    missing_reply_ids = reply_ids - set(events_by_id)
    if missing_reply_ids:
        fetched, fetched_senders = fetch_reply_events(
            session, matrix_base_url, auth, missing_reply_ids, room[1]
        )
        events_by_id.update(fetched)
        reply_sender_ids |= fetched_senders
    display_names = resolve_display_names(
        session, matrix_base_url, sender_ids | reply_sender_ids
    )
    for _, message in messages:
        message["sender"] = display_names.get(message["sender"], message["sender"])
    resolve_replies(
        session,
        matrix_base_url,
        auth,
        room_messages,
        room,
        known_events=events_by_id,
    )

    return sorted(
        room_messages,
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
    # Phase 1: parse all rooms and collect every user_id that needs a
    # displayname lookup (room members, message senders, reply senders), so
    # that a SINGLE batched lookup POST is enough for all rooms (O(1)
    # instead of O(rooms), see Issue #22).
    pending: list[dict] = []
    lookup_ids: set[str] = set()
    for room_id, room_data in data.get("rooms", {}).get("join", {}).items():
        count = room_data.get("unread_notifications", {}).get("notification_count", 0)
        if not count:
            continue
        name = explicit_room_name(room_data)
        member_ids: set[str] | None = None
        if not name:
            member_ids = room_member_ids(room_data, auth["user_id"])
            member_ids = member_ids or fetch_room_member_ids(
                session, matrix_base_url, auth, room_id
            )
            lookup_ids.update(member_ids)
        events = room_data.get("timeline", {}).get("events", [])
        known_events = {
            event.get("event_id"): event
            for event in events
            if isinstance(event.get("event_id"), str) and event.get("event_id")
        }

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
        room_messages = [message for _, message in messages]
        lookup_ids.update(sender_ids)
        # Reply senders of targets already present in the sync timeline join
        # the single batched lookup POST without any request; only truly
        # missing reply targets are fetched once (bounded pool, Issue #18).
        reply_ids = collect_reply_ids(room_messages)
        for reply_id in reply_ids:
            event = known_events.get(reply_id)
            if event is not None and isinstance(event.get("sender"), str):
                lookup_ids.add(event["sender"])
        missing_reply_ids = reply_ids - set(known_events)
        if missing_reply_ids:
            fetched, fetched_senders = fetch_reply_events(
                session, matrix_base_url, auth, missing_reply_ids, room_id
            )
            known_events.update(fetched)
            lookup_ids.update(fetched_senders)
        pending.append(
            {
                "room_id": room_id,
                "name": name,
                "member_ids": member_ids,
                "messages": messages,
                "known_events": known_events,
            }
        )

    # ONE batched lookup for all rooms (Issue #22); repeated calls within
    # the TTL are served from the cache without any upstream request.
    display_names = resolve_display_names(session, matrix_base_url, lookup_ids)

    # Phase 2: build room names, apply display names, resolve replies.
    rooms: list[dict] = []
    for entry in pending:
        room_id = entry["room_id"]
        name = entry["name"]
        if not name:
            member_ids = entry["member_ids"] or set()
            name = ", ".join(
                display_names.get(member_id, member_id)
                for member_id in sorted(member_ids)
            ) or room_id
        room_messages = [message for _, message in entry["messages"]]
        for _, message in entry["messages"]:
            message["sender"] = display_names.get(
                message["sender"], message["sender"]
            )
        resolve_replies(
            session,
            matrix_base_url,
            auth,
            room_messages,
            (name, room_id),
            known_events=entry["known_events"],
        )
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
