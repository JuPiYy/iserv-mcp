#!/usr/bin/env python3
"""Mock iServ server + synthetic HTML fixtures for validating
``docs/iserv-web-api.md``.

The mock implements EXACTLY the behaviour documented in
docs/iserv-web-api.md:

* auth handshake: GET/POST /iserv/auth/login -> 302 /iserv/auth/auth ->
  200 meta-refresh page -> GET /iserv/app/authentication/redirect ->
  302 /iserv/ with Set-Cookie IServSession/IServSAT/IServSATId
* exercise module: /iserv/exercise/enter, /iserv/exercise,
  /iserv/exercise/past/exercise, .../show/{id}, CSV export links,
  /iserv/fs/download/exercise-dl/{fileId}/{name}
* the list/detail HTML uses the same DOM structure as the real pages
  captured in the HAR (table#crud-table, td.iserv-admin-list-field-*,
  span.timeAgo[data-date], h3.panel-title panels, a.exercise-tag, ...)

All data is synthetic (no real user data). Only used for local tests;
the server binds to 127.0.0.1.
"""

from __future__ import annotations

import html
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HOST = "127.0.0.1"

CLIENT_ID = "4ccb5a7e-1155-4d4e-94a0-3187ecf27f67"
NONCE = "459f0e87-4d9b-40db-a5ef-c8975e6207ac"
STATE = (
    "eyJ0eXAiOiJKV1QiLCJhbGciOiJFUzI1NiIsImtpZCI6IjEifQ."
    "eyJyZWRpcmVjdF91cmwiOiJodHRwczovL21vY2svaXNlcnYvIiwibm9uY2UiOi"
    + NONCE
    + "fQ.mock-signature"
)
CODE = "mock-code:abc123"

# Synthetic exercise data -------------------------------------------------

TAGS = {"3": "Englisch", "7": "Mathematik"}

CURRENT_EXERCISES = [
    {
        "id": 9001,
        "title": "Mathe: Ableitungen üben",
        "due": "2026-11-25T08:00:00+01:00",
        "due_display": "25.11.2026 08:00",
        "due_sort": "20261125080000",
        "state_title": "Aktuell",
        "feedback": "keine",
        "tags": ["Mathematik"],
        "show_path": "/iserv/exercise/show/9001",
    }
]

PAST_EXERCISES = [
    {
        "id": 101,
        "title": "Englisch: Vokabeln Unit 4",
        "due": "2026-11-18T14:10:00+01:00",
        "due_display": "18.11.2026 14:10",
        "due_sort": "20261118141000",
        "state_title": "Vergangen",
        "feedback": "1 Rückmeldung",
        "tags": ["Englisch"],
        "show_path": "/iserv/exercise/past/exercise/show/101",
    },
    {
        "id": 202,
        "title": "Physik: Übungsblatt 3",
        "due": "2026-11-10T23:59:00+01:00",
        "due_display": "10.11.2026 23:59",
        "due_sort": "20261110235900",
        "state_title": "Vergangen",
        "feedback": "keine",
        "tags": [],
        "show_path": "/iserv/exercise/past/exercise/show/202",
    },
    {
        "id": 303,
        "title": "Deutsch: Aufsatz „Der Sandmann“",
        "due": "2026-11-05T12:00:00+01:00",
        "due_display": "05.11.2026 12:00",
        "due_sort": "20261105120000",
        "state_title": "Vergangen",
        "feedback": "keine",
        "tags": [],
        "show_path": "/iserv/exercise/past/exercise/show/303",
    },
]

DETAILS = {
    9001: {
        "title": "Mathe: Ableitungen üben",
        "status_alert": "Die Aufgabe ist noch offen.",
        "description_html": (
            "<p>Bearbeite <strong>Seite 42, Nr. 1–5</strong>.</p>"
            "<p>Abgabe bis Dienstag.</p>"
        ),
        "created_by": "Frau Beispiel",
        "start": "2026-11-20T08:15:00+01:00",
        "start_display": "20.11.2026 08:15",
        "due": "2026-11-25T08:00:00+01:00",
        "due_display": "25.11.2026 08:00",
        "tags": ["Mathematik"],
        "tag_descriptions": {"Mathematik": "Für Aufgaben im Fach Mathematik"},
        "attachments": [
            {
                "file_id": 5501,
                "filename": "uebungsblatt.pdf",
                "size": "120.00 KB",
            }
        ],
        "feedback_files": [],
        "feedback_groups": [],
        "submission": "Sie haben noch nichts eingereicht.",
    },
    101: {
        "title": "Englisch: Vokabeln Unit 4",
        "status_alert": "Die Aufgabe ist beendet.",
        "description_html": "<p>Learn the vocabulary of <strong>unit 4</strong>.</p>",
        "created_by": "Herr Muster",
        "start": "2026-11-17T08:15:00+01:00",
        "start_display": "17.11.2026 08:15",
        "due": "2026-11-18T14:10:00+01:00",
        "due_display": "18.11.2026 14:10",
        "tags": ["Englisch"],
        "tag_descriptions": {"Englisch": "Für Aufgaben im Fach Englisch"},
        "attachments": [
            {
                "file_id": 4675,
                "filename": "unit4.pdf",
                "size": "447.65 KB",
            }
        ],
        "feedback_files": [
            {
                "file_id": 4676,
                "filename": "loesungen.pdf",
                "size": "90.58 KB",
            }
        ],
        "feedback_groups": ["Musterlösungen"],
        "submission": "Sie hatten Ihre Abgabe als erledigt markiert.",
    },
    202: {
        "title": "Physik: Übungsblatt 3",
        "status_alert": "Die Aufgabe ist beendet.",
        "description_html": "<p>Aufgaben 1 bis 3 auf Blatt 3.</p>",
        "created_by": "Frau Beispiel",
        "start": "2026-11-03T10:00:00+01:00",
        "start_display": "03.11.2026 10:00",
        "due": "2026-11-10T23:59:00+01:00",
        "due_display": "10.11.2026 23:59",
        "tags": [],
        "tag_descriptions": {},
        "attachments": [],
        "feedback_files": [],
        "feedback_groups": [],
        "submission": "Sie hatten Ihre Abgabe nicht als erledigt markiert und keinen Inhalt eingereicht.",
    },
    303: {
        "title": "Deutsch: Aufsatz „Der Sandmann“",
        "status_alert": "Die Aufgabe ist beendet.",
        "description_html": "<p>Schreibe einen Aufsatz (ca. 1 Seite).</p>",
        "created_by": "Herr Muster",
        "start": "2026-10-29T09:00:00+02:00",
        "start_display": "29.10.2026 09:00",
        "due": "2026-11-05T12:00:00+01:00",
        "due_display": "05.11.2026 12:00",
        "tags": [],
        "tag_descriptions": {},
        "attachments": [],
        "feedback_files": [],
        "feedback_groups": [],
        "submission": "Sie hatten Ihre Abgabe als erledigt markiert.",
    },
}


# Messenger / Matrix mock --------------------------------------------------
# Synthetic Matrix data so the messenger tools (context, list_rooms,
# messages, unread_messages, download_media) can run against this mock.
# Timestamps are computed per request so the default 24h window always
# contains the messages.

MOCK_USER_ID = "@mockuser:mock-server"
MOCK_HOME_SERVER = "mock-server"
DISPLAY_NAMES = {
    MOCK_USER_ID: "Mockuser",
    "@teacher:mock-server": "Lehrer Test",
}
MEDIA_CONTENT = b"MOCK-MEDIA-CONTENT"
MEDIA_MXC = "mxc://mock-server/mockmedia1"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _msg(event_id: str, sender: str, body: str, minutes_ago: float, **extra) -> dict:
    content = {"msgtype": "m.text", "body": body}
    content.update(extra)
    return {
        "type": "m.room.message",
        "event_id": event_id,
        "sender": sender,
        "origin_server_ts": _now_ms() - int(minutes_ago * 60_000),
        "content": content,
    }


def _mock_rooms() -> dict[str, dict]:
    return {
        "!alpha:mock-server": {
            "name": "Alpha",
            "members": [MOCK_USER_ID, "@teacher:mock-server"],
            "messages": [
                _msg("$a3", "@teacher:mock-server", "Datei angehängt", 10,
                     msgtype="m.image", url=MEDIA_MXC, filename="mock.bin",
                     info={"mimetype": "application/octet-stream", "size": len(MEDIA_CONTENT)}),
                _msg("$a2", "@teacher:mock-server", "Zweite Nachricht", 30),
                _msg("$a1", MOCK_USER_ID, "Erste Nachricht", 90),
            ],
        },
        "!beta:mock-server": {
            "name": "Beta",
            "members": [MOCK_USER_ID, "@teacher:mock-server"],
            "messages": [
                _msg("$b1", "@teacher:mock-server", "Nur in Beta", 45),
            ],
            "unread": 0,
        },
    }


def _member_event(room_id: str, user_id: str) -> dict:
    return {
        "type": "m.room.member",
        "state_key": user_id,
        "event_id": f"$member-{room_id}-{user_id}",
        "sender": user_id,
        "origin_server_ts": _now_ms(),
        "content": {"membership": "join"},
    }


def sync_payload() -> dict:
    join = {}
    for room_id, room in _mock_rooms().items():
        # timeline is chronological (oldest first), like a real sync
        events = sorted(
            room["messages"], key=lambda e: e["origin_server_ts"]
        )
        oldest = events[0]["event_id"] if events else ""
        join[room_id] = {
            "state": {
                "events": [
                    {
                        "type": "m.room.name",
                        "state_key": "",
                        "event_id": f"$name-{room_id}",
                        "sender": MOCK_USER_ID,
                        "origin_server_ts": _now_ms(),
                        "content": {"name": room["name"]},
                    },
                    *[_member_event(room_id, uid) for uid in room["members"]],
                ]
            },
            "timeline": {"events": events, "limited": False, "prev_batch": "t0"},
            "unread_notifications": {
                "notification_count": room.get("unread", 2)
            },
            "account_data": {
                "events": [{"type": "m.fully_read", "content": {"event_id": oldest}}]
            },
        }
    return {"next_batch": "s1", "rooms": {"join": join}}


def messages_payload(room_id: str, paginated: bool) -> dict:
    if paginated:
        # second and later pages are empty -> client stops paginating
        return {"chunk": [], "start": "t0", "end": "t-end"}
    room = _mock_rooms().get(room_id)
    if room is None:
        return {"chunk": [], "start": "t0", "end": "t-end"}
    events = sorted(
        room["messages"], key=lambda e: e["origin_server_ts"], reverse=True
    )
    return {"chunk": events, "start": "t0", "end": "t-end"}


def members_payload(room_id: str) -> dict:
    room = _mock_rooms().get(room_id)
    if room is None:
        return {"chunk": []}
    return {"chunk": [_member_event(room_id, uid) for uid in room["members"]]}


def event_payload(event_id: str) -> dict | None:
    for room in _mock_rooms().values():
        for event in room["messages"]:
            if event["event_id"] == event_id:
                return event
    return None


# HTML fixtures -----------------------------------------------------------


def _tag_options_html() -> str:
    options = "".join(
        f'<option value="{tid}">{html.escape(name)}</option>'
        for tid, name in TAGS.items()
    )
    return (
        f'{options}<option value="__any">[Mit Tags]</option>'
        f'<option value="__none">[Ohne Tags]</option>'
    )


def _filter_form_html(csv_href: str) -> str:
    return f"""
<form method="get">
  <select name="filter[tag][]" multiple>{_tag_options_html()}</select>
  <input class="form-control" type="text" name="filter[search]" placeholder="Titel" title="In Titel suchen" value="">
  <button type="submit" class="btn btn-primary">Filtern</button>
</form>
<div class="list-actions"><ul class="list-inline">
  <li><a class="btn btn-default" href="{html.escape(csv_href)}">Exportieren</a></li>
</ul></div>
"""


def _row_html(ex: dict) -> str:
    tags = ", ".join(ex["tags"]) if ex["tags"] else "<i>keine</i>"
    feedback = ex["feedback"] if ex["feedback"] == "keine" else html.escape(ex["feedback"])
    if ex["feedback"] == "keine":
        feedback = "<i>keine</i>"
    return f"""
<tr class="text-muted">
  <td class="iserv-admin-list-field iserv-admin-list-field-text" data-sort="D">
    <span class="text-center text-large" title="{html.escape(ex['state_title'])}"><span class="fal fa-folder-closed"></span></span>
  </td>
  <td class="iserv-admin-list-field iserv-admin-list-field-textarea">
    <a href="http://{HOST}:PORT{ex['show_path']}">{html.escape(ex['title'])}</a>
  </td>
  <td class="iserv-admin-list-field iserv-admin-list-field-date" data-sort="{ex['due_sort']}">
    <ul class="list-unstyled deadline-width mb-0">
      <li>{ex['due_display']}</li>
      <li class="text-small text-secondary"><span class="timeAgo" data-date="{ex['due']}">{ex['due_display']}</span></li>
    </ul>
  </td>
  <td class="iserv-admin-list-field iserv-admin-list-field-text" data-sort="1">{feedback}</td>
  <td class="iserv-admin-list-field iserv-admin-list-field-text"><div class="tags-width">{tags}</div></td>
  <td></td>
</tr>"""


def list_page_html(exercises: list[dict], csv_href: str, table_id: str = "crud-table") -> str:
    rows = "".join(_row_html(ex) for ex in exercises)
    empty_class = " table-empty" if not exercises else ""
    return f"""<!doctype html><html><head><title>Aufgaben</title></head><body>
<main>
<h1>Aufgaben</h1>
{_filter_form_html(csv_href)}
<div class="panel-body panel-crud-index-body p-0">
<table id="{table_id}" class="table table-striped table-hover b-none dt-responsive{empty_class}" data-table="false">
<thead><tr>
  <th class="list-header list-nosort all"></th>
  <th class="list-header all">Aufgabe</th>
  <th class="list-header list-order all" data-order-dir="desc" data-order-inverse>Abgabetermin</th>
  <th class="list-header">Rückmeldungen</th>
  <th class="list-header">Tags</th>
  <th></th>
</tr></thead>
<tbody>{rows}
</tbody>
</table>
</div>
</main></body></html>"""


def _file_rows(files: list[dict], groups: list[str]) -> str:
    out = []
    for group in groups:
        out.append(f'<tr class="group info"><td colspan="3">{html.escape(group)}</td></tr>')
    for f in files:
        name = html.escape(f["filename"])
        open_href = f"/iserv/fs/file/exercise-dl/{f['file_id']}/{f['filename']}"
        dl_href = f"/iserv/fs/download/exercise-dl/{f['file_id']}/{f['filename']}"
        out.append(f"""
<tr>
  <td><a href="{open_href}" target="_blank" class="text-break-word">{name}</a></td>
  <td><span class="text-muted">{f['size']}</span></td>
  <td class="pl0"><div class="dropdown">
    <ul class="dropdown-menu dropdown-menu-right">
      <li><a href="{open_href}" target="_blank">Öffnen</a></li>
      <li><a href="{dl_href}" download>Herunterladen</a></li>
    </ul>
  </div></td>
</tr>""")
    return "".join(out)


def detail_page_html(ex_id: int) -> str:
    d = DETAILS[ex_id]
    tags_html = "".join(
        f'<a tabindex="0" role="button" class="label label-info exercise-tag" '
        f'title="Beschreibung" data-content="{html.escape(desc)}" '
        f'style="background-color: #737373; color: #ffffff">'
        f'<span class="fal fa-tag"></span>{html.escape(name)}</a>'
        for name, desc in d["tag_descriptions"].items()
    ) or "<i>keine</i>"
    feedback_table = f"""
<table class="table table-condensed mt0 mb0">
<thead><tr><th>Name</th><th>Größe</th><th></th></tr></thead>
<tbody>{_file_rows(d['feedback_files'], d['feedback_groups'])}</tbody>
</table>"""
    attachments_table = f"""
<table class="table table-condensed mt0 mb0">
<thead><tr><th>Name</th><th>Größe</th><th></th></tr></thead>
<tbody>{_file_rows(d['attachments'], [])}</tbody>
</table>"""
    return f"""<!doctype html><html><head><title>{html.escape(d['title'])} - Aufgaben</title></head><body>
<main>
<a href="/iserv/exercise/past/exercise">Zurück zur Liste</a>
<div class="panel panel-default">
  <div class="panel-heading"><h3 class="panel-title">Rückmeldungen der Lehrkraft</h3></div>
  <div class="panel-body">{feedback_table}</div>
</div>
<div class="panel panel-default">
  <div class="panel-heading"><h3 class="panel-title">Aufgabe - {html.escape(d['title'])}</h3></div>
  <div class="panel-body pb-0">
    <div class="alert alert-info" role="alert">{html.escape(d['status_alert'])}</div>
    <div><div class="text-break-word pb-0">{d['description_html']}</div></div>
    <hr>
    <table class="table table-condensed b0 mb-0">
      <thead><tr><th class="pl-0">Erstellt von</th><th>Starttermin</th><th>Abgabetermin</th></tr></thead>
      <tbody><tr>
        <td class="bt0 pt-0 pl-0"><img class="legacy-icon" alt="" src="/iserv/img/default/16/act-user.png">{html.escape(d['created_by'])}</td>
        <td class="bt0 pt-0"><span class="timeAgo" data-date="{d['start']}">{d['start_display']}</span></td>
        <td class="bt0 pt-0"><ul class="list-unstyled">
          <li>{d['due_display']}</li>
          <li class="text-small text-secondary"><span class="timeAgo" data-date="{d['due']}">{d['due_display']}</span></li>
        </ul></td>
      </tr></tbody>
    </table>
    <h3 class="mt0 mb-1">Tags</h3>
    <div>{tags_html}</div>
  </div>
  <div class="panel-body">{attachments_table}</div>
</div>
<div class="panel panel-default">
  <div class="panel-heading"><h3 class="panel-title">Abgabe</h3></div>
  <div class="panel-body"><div class="alert alert-warning" role="alert">{html.escape(d['submission'])}</div></div>
</div>
</main></body></html>"""


def login_page_html(target_path: str) -> str:
    return f"""<!doctype html><html><head><title>IServ - Anmeldung</title></head><body>
<form id="login-form" class="login-form" method="post" action="/iserv/auth/login?_target_path={html.escape(target_path, quote=True)}">
  <input class="form-control" type="text" name="_username" required autofocus>
  <input class="form-control" type="password" name="_password" required>
  <input type="checkbox" name="_remember_me">
  <button type="submit">Anmelden</button>
</form></body></html>"""


def auth_page_html(redirect_uri: str) -> str:
    # plain "&" here; html.escape(quote=True) turns it into "&amp;" in the markup
    url = f"{redirect_uri}?state={STATE}&code={CODE}"
    return f"""<!doctype html><html><head>
<meta http-equiv="refresh" content="0;url={html.escape(url, quote=True)}">
<title>IServ</title></head><body><p>Weiterleitung … <a href="{html.escape(url, quote=True)}">klicken Sie hier</a></p></body></html>"""


# Matrix mock (synthetic messenger data) ------------------------------------
#
# Additive extension used by the live MCP checks (e.g. issue-18-live-check.py):
# the mock additionally serves the Matrix client API endpoints the MCP server
# uses after the web login, plus a per-server request log so tests can count
# upstream requests (e.g. reply-event GETs).

MOCK_USER_ID = "@mockuser:mock"
MOCK_ACCESS_TOKEN = "mock-matrix-access-token"
MOCK_HOME_SERVER = "mock"
MOCK_ROOM_ID = "!mockroom:mock"
MOCK_ROOM_NAME = "Mockraum"
MOCK_SENDERS = ["@alice:mock", "@bob:mock", "@carol:mock"]
MOCK_DISPLAY_NAMES = {
    MOCK_USER_ID: "Mock User",
    "@alice:mock": "Alice Beispiel",
    "@bob:mock": "Bob Beispiel",
    "@carol:mock": "Carol Beispiel",
}


class RequestLogEntry(tuple):
    """One logged request.

    Behaves like the ``(method, path, status)`` tuple consumed by the
    issue-#17 live checks (``for m, p, s in log`` / ``s == 401``) and also
    supports the dict-style access used by the issue-#18+ live checks
    (``entry["method"]`` / ``entry["path"]`` / ``entry["query"]``).
    """

    def __new__(cls, method: str, path: str, status: int, query: str = ""):
        self = super().__new__(cls, (method, path, status))
        self.query = query
        self.t = time.time()
        return self

    def __getitem__(self, key):
        if isinstance(key, str):
            if key == "query":
                return self.query
            if key == "t":
                return self.t
            return tuple.__getitem__(self, {"method": 0, "path": 1, "status": 2}[key])
        return tuple.__getitem__(self, key)


def make_matrix_events(
    num_messages: int = 500,
    num_replies: int = 100,
    ghost_replies: int = 1,
) -> list[dict]:
    """Synthetic room history, oldest first (event_id ``$m<i>``).

    ``num_replies`` messages are replies (``m.in_reply_to``) to an earlier
    message of the same room, so the reply targets are part of the room
    history and can be resolved from the paginated /messages chunks.
    ``ghost_replies`` replies point to an event id that does not exist
    (the /event/ endpoint answers 404 for it).
    """
    now_ms = int(time.time() * 1000)
    reply_indices = {
        min(num_messages - 1, (i + 1) * num_messages // (num_replies + 1))
        for i in range(num_replies)
    }
    reply_indices.add(num_messages - 1)  # newest message is always a reply
    ghost_indices = set()
    if ghost_replies > 0 and reply_indices:
        # some replies point to an event id that exists nowhere (the /event/
        # endpoint answers 404 for it) to exercise the fetch-fallback path
        ghost_indices = {
            sorted(reply_indices)[i % len(reply_indices)]
            for i in range(ghost_replies)
        }
    events: list[dict] = []
    for i in range(num_messages):
        sender = MOCK_SENDERS[i % len(MOCK_SENDERS)]
        content: dict = {"msgtype": "m.text", "body": f"Nachricht {i}"}
        if i in reply_indices:
            if i in ghost_indices:
                target = "$ghost-event"
            else:
                target = f"$m{max(0, i - 1)}"
            content = {
                "msgtype": "m.text",
                "body": f"> <{MOCK_SENDERS[max(0, i - 1) % len(MOCK_SENDERS)]}> "
                f"Nachricht {max(0, i - 1)}\n\nAntwort {i}",
                "m.relates_to": {"m.in_reply_to": {"event_id": target}},
            }
        events.append(
            {
                "type": "m.room.message",
                "event_id": f"$m{i}",
                "sender": sender,
                "origin_server_ts": now_ms - (num_messages - 1 - i) * 60_000,
                "content": content,
            }
        )
    return events


# Synthetic Matrix messenger data ------------------------------------------
# Used by the live MCP checks (e.g. issue-19-live-check.py). Mirrors the
# real iServ behaviour relevant for the messenger tools:
#   * GET /_matrix/client/v3/sync returns all joined rooms; named rooms
#     carry m.room.name in state, UNNAMED (DM) rooms carry NO member state
#     (lazy loading) -> the client must fetch /rooms/{id}/members.
#   * POST /iserv/messenger/authenticate issues a Matrix access token.
#   * POST /iserv/messenger/api/lookup/account resolves display names.
#   * GET /_matrix/client/v3/rooms/{id}/messages returns the (single-page)
#     history, newest first.
#   * GET /_matrix/client/v3/rooms/{id}/event/{eid} returns one event.

MOCK_MATRIX_SERVER = "mock"
MOCK_MATRIX_USER_ID = f"@mockuser:{MOCK_MATRIX_SERVER}"
MOCK_MATRIX_TOKEN = "mock-matrix-access-token"


def _matrix_events(
    room_id: str, count: int, *, with_reply: bool, now_ms: int
) -> list[dict]:
    slug = room_id.strip("!").replace(":", "_")
    events: list[dict] = []
    for i in range(count):
        sender = f"@user{(i % 3) + 1}:{MOCK_MATRIX_SERVER}"
        events.append(
            {
                "type": "m.room.message",
                "event_id": f"${slug}_m{i}",
                "sender": sender,
                "origin_server_ts": now_ms - (i + 1) * 3_600_000,
                "content": {
                    "msgtype": "m.text",
                    "body": f"Nachricht {i + 1} in {room_id}",
                },
            }
        )
    if with_reply and events:
        parent = events[0]
        events.append(
            {
                "type": "m.room.message",
                "event_id": f"${slug}_reply",
                "sender": f"@user2:{MOCK_MATRIX_SERVER}",
                "origin_server_ts": now_ms - 1_800_000,
                "content": {
                    "msgtype": "m.text",
                    "body": (
                        f"> <{parent['sender']}> {parent['content']['body']}\n\n"
                        f"Antwort in {room_id}"
                    ),
                    "m.relates_to": {
                        "m.in_reply_to": {"event_id": parent["event_id"]}
                    },
                },
            }
        )
    return events


def _matrix_member_event(user_id: str, ts: int) -> dict:
    return {
        "type": "m.room.member",
        "state_key": user_id,
        "event_id": f"$member-{user_id}",
        "sender": user_id,
        "origin_server_ts": ts,
        "content": {
            "membership": "join",
            "displayname": MOCK_DISPLAY_NAMES.get(user_id, user_id),
        },
    }


def build_matrix_rooms(
    room_count: int = 12,
    unnamed_count: int = 3,
    now_ms: int | None = None,
) -> dict[str, dict]:
    """Build {room_id: {"name", "members", "events", "unread"}} fixtures."""
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    rooms: dict[str, dict] = {}
    for i in range(1, room_count + 1):
        room_id = f"!room{i:02d}:{MOCK_MATRIX_SERVER}"
        members = [MOCK_MATRIX_USER_ID] + [
            f"@user{j}:{MOCK_MATRIX_SERVER}" for j in range(1, 4)
        ]
        rooms[room_id] = {
            "name": f"Raum {i:02d}" if i > unnamed_count else None,
            "members": members,
            "events": _matrix_events(
                room_id, 3, with_reply=(i == 1), now_ms=now_ms
            ),
            "unread": 2 if i in (1, 4) else 0,
        }
    return rooms


def matrix_sync_payload(rooms: dict[str, dict], now_ms: int) -> dict:
    join: dict[str, dict] = {}
    for room_id, spec in rooms.items():
        state_events: list[dict] = []
        if spec["name"] is not None:
            state_events.append(
                {
                    "type": "m.room.name",
                    "state_key": "",
                    "event_id": f"$name_{room_id}",
                    "sender": f"@user1:{MOCK_MATRIX_SERVER}",
                    "origin_server_ts": now_ms - 86_400_000,
                    "content": {"name": spec["name"]},
                }
            )
        account_events: list[dict] = []
        if spec["unread"]:
            # marker points BEFORE the timeline events, so the unread slice
            # is derived from the notification count (message_events[-count:])
            account_events.append(
                {
                    "type": "m.fully_read",
                    "content": {"event_id": f"$fully_read_{room_id}"},
                }
            )
        join[room_id] = {
            "state": {"events": state_events},
            "timeline": {"events": spec["events"][:1]},
            "unread_notifications": {"notification_count": spec["unread"]},
            "account_data": {"events": account_events},
        }
    return {
        "next_batch": "mock-sync-batch",
        "rooms": {"join": join},
        "account_data": {"events": []},
    }


# Mock server -------------------------------------------------------------


def _authorize_query() -> str:
    from urllib.parse import quote

    return (
        "/iserv/auth/auth?_iserv_app_url=/iserv/"
        f"&client_id={CLIENT_ID}&nonce={NONCE}"
        f"&redirect_uri={quote('http://HOST:PORT/iserv/app/authentication/redirect', safe='')}"
        "&response_type=code"
        "&scope=openid%20uuid%20iserv%3Asession-id%20iserv%3Aweb-ui"
        f"&state={STATE}"
    )


class MockIservHandler(BaseHTTPRequestHandler):
    server_version = "MockIServ/1.0"
    protocol_version = "HTTP/1.1"

    # -- helpers ----------------------------------------------------------
    def log_message(self, *args):  # keep test output quiet
        pass

    def _send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8",
              headers: list[tuple[str, str]] | None = None) -> None:
        # request log: one entry per response; RequestLogEntry is a
        # (method, path, status) tuple that also supports dict-style access
        log = getattr(self.server, "request_log", None)
        if log is not None:
            parsed = urlparse(self.path)
            lock = getattr(self.server, "request_lock", None) or threading.Lock()
            with lock:
                log.append(
                    RequestLogEntry(self.command, parsed.path, status, parsed.query)
                )
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers or []:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location: str, headers: list[tuple[str, str]] | None = None) -> None:
        self._send(302, b"", "text/html; charset=utf-8",
                   [("Location", location), *(headers or [])])

    def _cookies(self) -> dict[str, str]:
        raw = self.headers.get("Cookie", "")
        return {p.split("=", 1)[0].strip(): p.split("=", 1)[1].strip() for p in raw.split(";") if "=" in p}

    def _authenticated(self) -> bool:
        if getattr(self.server, "web_expire", False):
            # simulates an expired web session server-side (cookies ignored)
            return False
        cookies = self._cookies()
        return any(cookies.get(n) for n in ("IServSession", "IServSAT", "IServSATId"))

    def _require_auth(self) -> bool:
        if self._authenticated():
            return True
        if getattr(self.server, "web_expire", False):
            # expired session -> hard 401 (lets us test the re-auth-on-401 path)
            self._send(401, json.dumps({"error": "session expired"}).encode(),
                       "application/json")
            return False
        self._redirect("/iserv/auth/login")
        return False

    def _matrix_token_valid(self) -> bool:
        if getattr(self.server, "expire_tokens", False):
            # simulates an expired/invalidated Matrix access token
            return False
        header = self.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        return (
            scheme.casefold() == "bearer"
            and bool(token)
            and token == f"mock-access-token-{getattr(self.server, 'token_epoch', 0)}"
        )

    def _require_matrix_token(self) -> bool:
        if self._matrix_token_valid():
            return True
        self._send(401, json.dumps({
            "errcode": "M_UNKNOWN_TOKEN",
            "error": "Access token expired or invalid",
        }).encode(), "application/json")
        return False
    def _matrix_authorized(self) -> bool:
        """Matrix client API endpoints authenticate via Bearer token (the web
        session cookies have Path=/iserv and are not sent to /_matrix/...)."""
        header = self.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        return (
            scheme.casefold() == "bearer"
            and token
            in {
                MOCK_ACCESS_TOKEN,
                f"mock-access-token-{getattr(self.server, 'token_epoch', 0)}",
            }
        )

    def _log_request(self, method: str, parsed) -> None:
        """Simulate network latency (RTT) once per request: the largest of
        server.latency_ms (issue #18), server.rtt_ms (issue #17) and
        server.latency in seconds (issue #19). The request-log entry itself
        is appended by _send (one entry per response, guarded by
        request_lock), so tuple-style and dict-style readers both work."""
        delay = max(
            float(getattr(self.server, "latency_ms", 0.0) or 0.0) / 1000.0,
            float(getattr(self.server, "rtt_ms", 0) or 0) / 1000.0,
            float(getattr(self.server, "latency", 0.0) or 0.0),
        )
        if delay > 0:
            time.sleep(delay)

    def _send_json(self, status: int, payload: dict) -> None:
        self._send(
            status, json.dumps(payload).encode("utf-8"), "application/json"
        )

    # -- Matrix mock routes -------------------------------------------------
    def _require_matrix_auth(self) -> bool:
        # session cookies are scoped to Path=/iserv, so /_matrix/* requests
        # carry no cookies; they authenticate via the Bearer token instead
        # (kept from issue #19; the router uses the stricter
        # _require_matrix_token because it also implements the 401 sim)
        if self._authenticated():
            return True
        if (self.headers.get("Authorization") or "").startswith("Bearer "):
            return True
        self._send(401, b'{"error":"unauthorized"}', "application/json")
        return False

    def _matrix_room_spec(self, room_id: str) -> dict | None:
        """Room fixture: multi-room ``server.matrix_rooms`` (issue #19) or
        the single-room ``server.matrix_events`` history (issue #18)."""
        rooms = getattr(self.server, "matrix_rooms", None) or {}
        if room_id in rooms:
            return rooms[room_id]
        events = getattr(self.server, "matrix_events", None)
        if room_id == MOCK_ROOM_ID and events:
            return {
                "name": MOCK_ROOM_NAME,
                "members": [MOCK_USER_ID, *MOCK_SENDERS],
                "events": list(events),
                "unread": 3,
            }
        return None

    def _matrix_sync(self, query: dict) -> None:
        override = getattr(self.server, "matrix_sync", None)
        if override is not None:
            self._send_json(200, override)
            return
        now_ms = int(time.time() * 1000)
        rooms = dict(getattr(self.server, "matrix_rooms", None) or {})
        if getattr(self.server, "matrix_events", None):
            rooms[MOCK_ROOM_ID] = {
                "name": MOCK_ROOM_NAME,
                "members": [MOCK_USER_ID, *MOCK_SENDERS],
                "events": list(self.server.matrix_events),  # type: ignore[attr-defined]
                "unread": 3,
            }
        payload = matrix_sync_payload(rooms, now_ms)
        payload["rooms"].setdefault("invite", {})
        payload["rooms"].setdefault("leave", {})
        self._send_json(200, payload)

    def _matrix_messages(self, room_id: str, query: dict) -> None:
        spec = self._matrix_room_spec(room_id)
        if spec is None:
            self._send_json(404, {"errcode": "M_NOT_FOUND", "error": "Room not found"})
            return
        events = list(spec["events"])
        limit = max(1, int((query.get("limit") or ["100"])[0]))
        frm = (query.get("from") or [None])[0]
        # dir=b: events are returned newest first; the "from" token is the
        # index (from the end) of the next page position
        pos = len(events) if frm is None else max(0, int(frm))
        start = max(0, pos - limit)
        chunk = list(reversed(events[start:pos]))
        end = str(start) if start > 0 else None  # None stops pagination
        self._send_json(200, {"chunk": chunk, "start": str(pos), "end": end})

    def _matrix_event(self, room_id: str, event_id: str) -> None:
        event = None
        spec = self._matrix_room_spec(room_id)
        if spec is not None:
            event = next(
                (e for e in spec["events"] if e.get("event_id") == event_id), None
            )
        if event is None:
            by_id = getattr(self.server, "matrix_events_by_id", {})
            event = by_id.get(event_id)
        if event is None:
            self._send_json(404, {"errcode": "M_NOT_FOUND", "error": "Event not found"})
            return
        self._send_json(200, event)

    def _matrix_members(self, room_id: str, query: dict) -> None:
        spec = self._matrix_room_spec(room_id)
        if spec is None:
            self._send_json(404, {"errcode": "M_NOT_FOUND", "error": "Room not found"})
            return
        now_ms = int(time.time() * 1000)
        members = spec.get("members") or [MOCK_USER_ID, *MOCK_SENDERS]
        chunk = [_matrix_member_event(uid, now_ms) for uid in members]
        self._send_json(200, {"chunk": chunk})

    # -- routing ----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        self._log_request("GET", parsed)
        path = parsed.path
        query = parse_qs(parsed.query)
        port = self.server.server_port  # type: ignore[attr-defined]

        if path == "/iserv/auth/login":
            target = query.get("_target_path", [_authorize_query().replace("HOST:PORT", f"{HOST}:{port}")])
            self._send(200, login_page_html(target[0]).encode())
            return

        if path == "/iserv/auth/auth":
            # like the real server: a code is only issued for an
            # authenticated auth-session (IServAuthSession from the POST)
            if not self._cookies().get("IServAuthSession"):
                self._redirect("/iserv/auth/login")
                return
            redirect_uri = f"http://{HOST}:{port}/iserv/app/authentication/redirect"
            self._send(200, auth_page_html(redirect_uri).encode(), headers=[
                ("Set-Cookie", f"IServAuthSID=mock-sid-{port}; path=/iserv/auth; httponly; samesite=lax"),
            ])
            return

        if path == "/iserv/app/authentication/redirect":
            if not query.get("code") or not query.get("state"):
                self._send(400, b"missing code/state")
                return
            self._redirect(f"http://{HOST}:{port}/iserv/", headers=[
                ("Set-Cookie", f"IServSession=mock-session-{port}; Path=/iserv; HttpOnly; SameSite=None"),
                ("Set-Cookie", f"IServSAT=mock-sat-{port}; Path=/iserv; HttpOnly; SameSite=None"),
                ("Set-Cookie", f"IServSATId=mock-satid-{port}; Path=/iserv; HttpOnly; SameSite=None"),
            ])
            return

        if path == "/iserv/" and not self._authenticated():
            # the portal bounces to the authorize endpoint, which itself
            # only issues a code for an authenticated auth-session
            # (IServAuthSession cookie, path=/iserv/auth) and otherwise
            # redirects back to the login page
            self._redirect(_authorize_query().replace("HOST:PORT", f"{HOST}:{port}"))
            return

        if path.startswith("/_matrix/"):
            # Matrix endpoints authenticate via Bearer token only (the web
            # cookies have Path=/iserv and are not sent here), like the real
            # homeserver API. _require_matrix_token also implements the 401
            # simulation of issue #17 (expire_tokens / token_epoch).
            if not self._require_matrix_token():
                return
            if path == "/_matrix/client/v3/sync":
                self._matrix_sync(query)
                return
            m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/messages", path)
            if m:
                self._matrix_messages(unquote(m.group(1)), query)
                return
            m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/event/([^/]+)", path)
            if m:
                self._matrix_event(unquote(m.group(1)), unquote(m.group(2)))
                return
            m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/members", path)
            if m:
                self._matrix_members(unquote(m.group(1)), query)
                return
            m = re.fullmatch(r"/_matrix/media/v3/download/([^/]+)/(.+)", path)
            if m:
                self._send(200, MEDIA_CONTENT, "application/octet-stream",
                           [("Content-Disposition", 'attachment; filename="mock.bin"')])
                return
            self._send_json(404, {"errcode": "M_UNRECOGNIZED", "error": "Unknown matrix endpoint"})
            return
            return

        if not self._require_auth():
            return

        if path == "/iserv/":
            self._send(200, b"<html><body><h1>Portal</h1></body></html>")
            return

        if path == "/iserv/exercise/enter":
            self._redirect("/iserv/exercise")
            return

        if path == "/iserv/exercise":
            exercises = _filter(CURRENT_EXERCISES, query)
            self._send(200, list_page_html(
                exercises,
                "/iserv/exercise.csv?sort%5Bby%5D=submissionStatus&sort%5Bdir%5D=ASC",
            ).replace("HOST:PORT", f"{HOST}:{port}").encode())
            return

        if path == "/iserv/exercise/past/exercise":
            exercises = _filter(PAST_EXERCISES, query)
            self._send(200, list_page_html(
                exercises,
                "/iserv/exercise/past/exercise.csv?sort%5Bby%5D=enddate&sort%5Bdir%5D=DESC",
            ).replace("HOST:PORT", f"{HOST}:{port}").encode())
            return

        m = re.fullmatch(r"/iserv/exercise/(?:past/exercise/)?show/(\d+)", path)
        if m and int(m.group(1)) in DETAILS:
            self._send(200, detail_page_html(int(m.group(1))).encode())
            return

        if path.endswith(".csv"):
            self._send(200, b"id;title\n", content_type="text/csv; charset=utf-8")
            return

        m = re.fullmatch(r"/iserv/fs/download/exercise-dl/(\d+)/(.+)", path)
        if m:
            self._send(200, b"mock-file-content", content_type="application/octet-stream")
            return

        self._send(404, b"not found")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        self._log_request("POST", parsed)
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8", "replace")
        form = parse_qs(body)
        port = self.server.server_port  # type: ignore[attr-defined]

        if parsed.path == "/iserv/messenger/api/lookup/account":
            if not self._authenticated():
                self._send_json(401, {"error": "unauthorized"})
                return
            try:
                payload = json.loads(body or "{}")
            except ValueError:
                payload = {}
            identifiers = payload.get("identifiers") or []
            accounts = {
                uid: {"displayName": MOCK_DISPLAY_NAMES.get(uid, uid)}
                for uid in identifiers
                if isinstance(uid, str)
            }
            self._send_json(200, {"accounts": accounts})
            return

        if parsed.path == "/iserv/auth/login":
            user = form.get("_username", [""])[0]
            password = form.get("_password", [""])[0]
            if user != "mockuser" or password != "mockpass":
                self._send(200, "<html><body>Anmeldung fehlgeschlagen</body></html>".encode())
                return
            # a fresh login issues fresh session cookies
            self.server.web_expire = False
            target = (parse_qs(parsed.query).get("_target_path") or [_authorize_query()])[0]
            target = target.replace("HOST:PORT", f"{HOST}:{port}")
            headers = [
                ("Set-Cookie", f"IServAuthSession=mock-authsession-{port}; path=/iserv/auth; httponly; samesite=lax"),
            ]
            if form.get("_remember_me"):
                headers.append(("Set-Cookie", f"IServAuthRemember=mock-remember-{port}; Max-Age=2678400; path=/iserv/auth; httponly; samesite=lax"))
            self._redirect(target, headers)
            return

        if parsed.path == "/iserv/messenger/authenticate":
            if not self._authenticated():
                self._send_json(401, {
                    "errcode": "M_UNKNOWN_TOKEN",
                    "error": "Missing or invalid session",
                })
                return
            # every authenticate call issues a fresh token epoch; the mock's
            # _require_matrix_token accepts exactly this token unless
            # expire_tokens is set (401 simulation, issue #17)
            self.server.token_epoch = getattr(self.server, "token_epoch", 0) + 1
            self.server.expire_tokens = False
            token = f"mock-access-token-{self.server.token_epoch}"
            self._send_json(200, {
                "access_token": token,
                "user_id": MOCK_USER_ID,
                "home_server": MOCK_HOME_SERVER,
            })
            return

        self._send(404, b"not found")


def _filter(exercises: list[dict], query: dict) -> list[dict]:
    result = exercises
    search = (query.get("filter[search]") or [""])[0].strip().casefold()
    if search:
        result = [e for e in result if search in e["title"].casefold()]
    tag_ids = query.get("filter[tag][]", [])
    if tag_ids and tag_ids != [""]:
        wanted = {TAGS.get(t, t) for t in tag_ids}
        if "__any" in wanted:
            result = [e for e in result if e["tags"]]
        elif "__none" in wanted:
            result = [e for e in result if not e["tags"]]
        else:
            result = [e for e in result if wanted.intersection(e["tags"])]
    return result


class MockIservServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a request log, optional per-request latency
    (simulated RTT, for performance measurements) and the synthetic Matrix
    messenger state (union of the issue #17/#18/#19 mock extensions)."""

    daemon_threads = True

    def __init__(
        self,
        server_address,
        handler_class=MockIservHandler,
        *,
        num_messages: int = 500,
        num_replies: int = 100,
        latency_ms: float = 0.0,
        latency: float = 0.0,
        matrix_rooms: dict | None = None,
        room_count: int = 12,
        unnamed_count: int = 3,
    ) -> None:
        super().__init__(server_address, handler_class)
        # observability + fault injection for the perf live checks:
        #   request_log: one RequestLogEntry per response (tuple + dict access)
        #   request_lock: lock guarding request_log
        #   rtt_ms / latency_ms / latency: artificial per-request latency
        #   token_epoch / expire_tokens: invalidate the Matrix token (401)
        #   web_expire: invalidate the web session cookies (401)
        self.request_log: list = []
        self.request_lock = threading.Lock()
        self.rtt_ms = 0
        self.latency = float(latency)
        self.latency_ms = max(float(latency_ms), float(latency))
        self.token_epoch = 0
        self.expire_tokens = False
        self.web_expire = False
        # single-room event history (issue #18 live checks)
        self.matrix_events = make_matrix_events(
            num_messages=num_messages, num_replies=num_replies
        )
        self.matrix_events_by_id = {
            event["event_id"]: event for event in self.matrix_events
        }
        # multi-room fixtures (issue #19 live checks)
        self.matrix_rooms = (
            matrix_rooms
            if matrix_rooms is not None
            else build_matrix_rooms(room_count=room_count, unnamed_count=unnamed_count)
        )
        # optional explicit /sync payload override (issue #19)
        self.matrix_sync = None


def make_mock_server(
    port: int = 0,
    *,
    num_messages: int = 500,
    num_replies: int = 100,
    latency_ms: float = 0.0,
    latency: float = 0.0,
    matrix_rooms: dict | None = None,
    room_count: int = 12,
    unnamed_count: int = 3,
) -> MockIservServer:
    """Mock iServ server (web login + exercise module + Matrix client API).

    ``port=0`` picks a random free port. The returned server exposes:
      - ``server_port``: the bound port
      - ``request_log``: one RequestLogEntry per response; tuple
        ``(method, path, status)`` with extra dict-style keys ``method`` /
        ``path`` / ``status`` / ``query``
      - ``request_lock``: lock guarding ``request_log``
      - ``matrix_events`` / ``matrix_events_by_id``: single-room history (#18)
      - ``matrix_rooms`` / ``matrix_sync``: multi-room fixtures (#19)
      - ``latency_ms`` / ``latency`` / ``rtt_ms``: artificial per-request RTT
      - ``token_epoch`` / ``expire_tokens`` / ``web_expire``: 401 simulation
    """
    return MockIservServer(
        (HOST, port),
        MockIservHandler,
        num_messages=num_messages,
        num_replies=num_replies,
        latency_ms=latency_ms,
        latency=latency,
        matrix_rooms=matrix_rooms,
        room_count=room_count,
        unnamed_count=unnamed_count,
    )


if __name__ == "__main__":
    server = make_mock_server(8765)
    print(f"mock iServ on http://{HOST}:{server.server_port}/iserv/")
    server.serve_forever()
