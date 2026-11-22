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
from urllib.parse import parse_qs, quote, unquote, urlparse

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

# --- Messenger/Matrix fixtures (for the issue-24 live checks) --------------

MOCK_ACCESS_TOKEN = "mock-matrix-access-token"
MOCK_USER_ID = "@mockuser:mock"

DISPLAY_NAMES = {
    "@mockuser:mock": "Mock User",
    "@anna:mock": "Anna Beispiel",
    "@ben:mock": "Ben Muster",
    "@caro:mock": "Caro Test",
    "@david:mock": "David Probe",
    "@emil:mock": "Emil Demo",
}

# Rooms of the synthetic Matrix sync. Named rooms carry m.room.name in
# state; unnamed rooms have NO member events in state (lazy loading), so
# the client must fetch /rooms/{id}/members per room.
MATRIX_ROOMS: dict[str, dict] = {
    "!klasse:mock": {
        "name": "Klasse 10a",
        "members": ["@anna:mock", "@ben:mock"],
        "unread": 2,
        "messages": [
            {"sender": "@anna:mock", "body": "Hat jemand die Aufgabe 3?", "minutes_ago": 30},
            {"sender": "@ben:mock", "body": "Ja, ich schicke sie dir", "minutes_ago": 25,
             "reply_to": "first"},
        ],
    },
    "!dm-anna:mock": {
        "name": None,
        "members": ["@anna:mock"],
        "unread": 1,
        "messages": [{"sender": "@anna:mock", "body": "Bis später!", "minutes_ago": 10}],
    },
    "!dm-ben:mock": {
        "name": None,
        "members": ["@ben:mock"],
        "unread": 0,
        "messages": [{"sender": "@ben:mock", "body": "Alte Nachricht", "minutes_ago": 300}],
    },
    "!dm-caro:mock": {
        "name": None,
        "members": ["@caro:mock"],
        "unread": 1,
        "messages": [{"sender": "@caro:mock", "body": "Ping", "minutes_ago": 5}],
    },
    "!dm-david:mock": {
        "name": None,
        "members": ["@david:mock"],
        "unread": 0,
        "messages": [],
    },
    "!dm-emil:mock": {
        "name": None,
        "members": ["@emil:mock"],
        "unread": 0,
        "messages": [],
    },
}

MOCK_MEDIA_BYTES = b"mock-media-content-for-issue-24"


def _matrix_message_event(room_id: str, index: int, spec: dict, now_ms: int) -> dict:
    event_id = f"$msg-{room_id}-{index}"
    content: dict = {"msgtype": "m.text", "body": spec["body"]}
    if spec.get("reply_to") == "first" and index > 0:
        first_id = f"$msg-{room_id}-0"
        content["m.relates_to"] = {"m.in_reply_to": {"event_id": first_id}}
        content["body"] = f"> <{spec['sender']}> {spec['body']}\n\nAntwort {index}"
    return {
        "type": "m.room.message",
        "event_id": event_id,
        "sender": spec["sender"],
        "origin_server_ts": now_ms - spec["minutes_ago"] * 60_000,
        "content": content,
        "room_id": room_id,
    }


def _matrix_room_state(room_id: str, spec: dict, now_ms: int) -> dict:
    state_events = []
    if spec.get("name"):
        state_events.append({
            "type": "m.room.name",
            "state_key": "",
            "sender": MOCK_USER_ID,
            "origin_server_ts": now_ms - 86_400_000,
            "event_id": f"$name-{room_id}",
            "content": {"name": spec["name"]},
        })
    return {"events": state_events}


def matrix_sync_payload() -> dict:
    now_ms = int(time.time() * 1000)
    join: dict[str, dict] = {}
    for room_id, spec in MATRIX_ROOMS.items():
        join[room_id] = {
            "state": _matrix_room_state(room_id, spec, now_ms),
            "timeline": {
                "events": [
                    _matrix_message_event(room_id, i, m, now_ms)
                    for i, m in enumerate(spec["messages"])
                ],
                "limited": False,
                "prev_batch": "t0",
            },
            "account_data": {"events": []},
            "unread_notifications": {"notification_count": spec["unread"]},
        }
    return {
        "next_batch": "s1",
        "rooms": {"join": join, "invite": {}, "leave": {}},
        "presence": {"events": []},
    }


def matrix_room_messages(room_id: str) -> dict:
    now_ms = int(time.time() * 1000)
    spec = MATRIX_ROOMS.get(room_id, {"messages": []})
    chunk = [
        _matrix_message_event(room_id, i, m, now_ms)
        for i, m in enumerate(spec["messages"])
    ]
    chunk.reverse()  # dir=b: newest first
    return {"chunk": chunk, "start": "s0", "end": None}


def matrix_room_members(room_id: str) -> dict:
    spec = MATRIX_ROOMS.get(room_id, {"members": []})
    now_ms = int(time.time() * 1000)
    chunk = [
        {
            "type": "m.room.member",
            "state_key": member,
            "sender": member,
            "origin_server_ts": now_ms - 86_400_000,
            "event_id": f"$member-{room_id}-{member}",
            "content": {"membership": "join", "displayname": DISPLAY_NAMES.get(member)},
        }
        for member in spec["members"]
    ]
    return {"chunk": chunk}


def _find_matrix_event(room_id: str, event_id: str) -> dict | None:
    now_ms = int(time.time() * 1000)
    spec = MATRIX_ROOMS.get(room_id, {"messages": []})
    for i, message in enumerate(spec["messages"]):
        event = _matrix_message_event(room_id, i, message, now_ms)
        if event["event_id"] == event_id:
            return event
    return None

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
        self.response_bytes = 0
        self.request_bytes = 0
        return self

    def __getitem__(self, key):
        if isinstance(key, str):
            if key == "query":
                return self.query
            if key == "t":
                return self.t
            if key == "response_bytes":
                return self.response_bytes
            if key == "request_bytes":
                return self.request_bytes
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


# Synthetic Matrix messenger data ------------------------------------------
#
# All timestamps are generated relative to "now" at request time so the
# default 24 h window of the messenger tools behaves realistically:
#   !alpha:server  named "Klasse 8a", notification_count=3, fully_read marker
#                  set, 3 unread messages inside the window (one is a reply)
#   !beta:server   unnamed (no m.room.name, lazy state -> member fetch needed
#                  in the FULL resolution), notification_count=2, both unread
#                  inside the window
#   !gamma:server  named, notification_count=0
#   !delta:server  named, notification_count=2 but newest message 30 h old
#                  -> contributes 0 to the windowed unread count


def _msg_event(event_id: str, minutes_ago: float, sender: str, body: str,
               content_extra: dict | None = None) -> dict:
    content = {"msgtype": "m.text", "body": body}
    if content_extra:
        content.update(content_extra)
    return {
        "type": "m.room.message",
        "event_id": event_id,
        "sender": sender,
        "origin_server_ts": int((time.time() - minutes_ago * 60) * 1000),
        "content": content,
    }


def _matrix_rooms() -> dict:
    # alpha carries 400 old READ filler messages so that a full sync
    # (timeline.limit=1000) has a measurably larger payload than the
    # lightweight sync (timeline.limit=1) used by the `context` tool
    alpha_fillers = [
        _msg_event(
            f"$f{i}",
            31 * 60 + i,  # 31..~37.7 h ago -> all read and outside the 24 h window
            "@anna:server" if i % 2 else "@ben:server",
            f"alte gelesene Fueller-Nachricht {i}",
        )
        for i in range(400)
    ]
    alpha_events = [
        *alpha_fillers,
        _msg_event("$a1", 30 * 60, "@anna:server", "alte gelesene nachricht 1"),
        _msg_event("$a2", 25 * 60, "@ben:server", "alte gelesene nachricht 2"),
        _msg_event("$a3", 120, "@anna:server", "ungelesen eins"),
        _msg_event(
            "$a4", 60, "@ben:server",
            "> <@anna:server> ungelesen eins\n\nAntwort auf ungelesen eins",
            {"m.relates_to": {"m.in_reply_to": {"event_id": "$a3"}}},
        ),
        _msg_event("$a5", 30, "@anna:server", "ungelesen zwei"),
    ]
    beta_events = [
        _msg_event("$b1", 180, "@ben:server", "beta ungelesen 1"),
        _msg_event("$b2", 60, "@anna:server", "beta ungelesen 2"),
    ]
    delta_events = [
        _msg_event("$d1", 31 * 60, "@anna:server", "delta alt 1"),
        _msg_event("$d2", 30 * 60, "@ben:server", "delta alt 2"),
    ]
    return {
        "!alpha:server": {
            "unread_notifications": {"notification_count": 3, "highlight_count": 0},
            "state": {"events": [
                {"type": "m.room.name", "state_key": "", "content": {"name": "Klasse 8a"}},
                {"type": "m.room.member", "state_key": "@anna:server",
                 "content": {"membership": "join"}},
                {"type": "m.room.member", "state_key": "@ben:server",
                 "content": {"membership": "join"}},
            ]},
            "timeline": {"events": alpha_events, "limited": False, "prev_batch": "t0"},
            "account_data": {"events": [
                {"type": "m.fully_read", "content": {"event_id": "$a2"}},
            ]},
        },
        "!beta:server": {
            # unnamed + lazy-loaded state: no m.room.name and no member events,
            # so the full resolution must fetch /members + lookup
            "unread_notifications": {"notification_count": 2, "highlight_count": 0},
            "state": {"events": []},
            "timeline": {"events": beta_events, "limited": False, "prev_batch": "t0"},
            "account_data": {"events": []},
        },
        "!gamma:server": {
            "unread_notifications": {"notification_count": 0, "highlight_count": 0},
            "state": {"events": [
                {"type": "m.room.name", "state_key": "", "content": {"name": "Gamma"}},
            ]},
            "timeline": {"events": [_msg_event("$g1", 10, "@ben:server", "gamma gelesen")],
                         "limited": False, "prev_batch": "t0"},
            "account_data": {"events": []},
        },
        "!delta:server": {
            "unread_notifications": {"notification_count": 2, "highlight_count": 0},
            "state": {"events": [
                {"type": "m.room.name", "state_key": "", "content": {"name": "Delta"}},
            ]},
            "timeline": {"events": delta_events, "limited": False, "prev_batch": "t0"},
            "account_data": {"events": []},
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


def _all_events() -> dict:
    events: dict[str, dict] = {}
    for room in _matrix_rooms().values():
        for event in room["timeline"]["events"]:
            events[event["event_id"]] = event
    return events


def _sync_response(query: dict) -> dict:
    """Build a /_matrix/client/v3/sync response, honouring filter timeline.limit."""
    limit = 1000
    raw_filter = (query.get("filter") or [""])[0]
    if raw_filter:
        try:
            parsed = json.loads(raw_filter)
            value = parsed.get("room", {}).get("timeline", {}).get("limit")
            if isinstance(value, int) and value >= 0:
                limit = value
        except (ValueError, TypeError):
            pass
    rooms = _matrix_rooms()
    for room_data in rooms.values():
        events = room_data["timeline"]["events"]
        # timeline events are chronological (oldest first); a limit keeps the
        # NEWEST `limit` events, exactly like a real homeserver
        room_data["timeline"]["events"] = events[-limit:] if limit else []
    return {
        "next_batch": "mock-sync-token",
        "rooms": {"join": rooms},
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


# Matrix messenger fixtures ---------------------------------------------------
# Synthetic Matrix rooms + endpoints emulating the messenger backend that the
# MCP server talks to via /_matrix/client/v3/* (bearer token) and
# /iserv/messenger/* (web session). Used by the live checks to count upstream
# requests (server.request_log) and to simulate RTT (server.request_delay).

MATRIX_ACCESS_TOKEN = "mock-matrix-access-token"
MATRIX_USER_ID = "@mockuser:mock"
MATRIX_HOME_SERVER = "mock"
# Generous server-side cap for the "limit" param of /messages (Synapse does
# not cap below this either); the requested raw value is kept in the log.
MOCK_MATRIX_MAX_LIMIT = 10000

BIG_ROOM_ID = "!big:mock"
SMALL_ROOM_ID = "!small:mock"
BIG_ROOM_MESSAGE_COUNT = 5000
BIG_ROOM_SPAN_MS = 30 * 24 * 3600 * 1000  # 30 days


def _matrix_message_event(
    event_id: str,
    ts_ms: int,
    sender: str,
    body: str,
    content_extra: dict | None = None,
) -> dict:
    content = {"msgtype": "m.text", "body": body}
    if content_extra:
        content.update(content_extra)
    return {
        "type": "m.room.message",
        "event_id": event_id,
        "sender": sender,
        "origin_server_ts": ts_ms,
        "content": content,
    }


def _member_event23(user_id: str) -> dict:
    return {
        "type": "m.room.member",
        "state_key": user_id,
        "sender": user_id,
        "content": {"membership": "join", "displayname": user_id.split(":")[0].lstrip("@")},
    }


def build_matrix_rooms23(now_ms: int | None = None) -> dict[str, dict]:
    """Synthetic rooms (issue #23): one big room (5000 messages over 30 days,
    newest = now) and one small room (3 recent messages incl. one reply).

    Events are stored oldest-first. Pagination tokens are index-based:
    "t{i}" denotes the boundary right before event i, so dir=b&from=t{k}
    returns the events with index < k (newest first), like Synapse.
    """
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    step = BIG_ROOM_SPAN_MS // BIG_ROOM_MESSAGE_COUNT
    big_events = [
        _matrix_message_event(
            f"$big{i}",
            now_ms - (BIG_ROOM_MESSAGE_COUNT - 1 - i) * step,
            "@alice:mock" if i % 2 == 0 else "@bob:mock",
            f"Nachricht {i} im großen Raum",
        )
        for i in range(BIG_ROOM_MESSAGE_COUNT)
    ]
    small_bodies = [
        "Hallo im kleinen Raum",
        "> <@alice:mock> Hallo im kleinen Raum\n\nAntwort darauf",
        "Zweite Nachricht",
    ]
    small_events = [
        _matrix_message_event(
            f"$small{i}",
            now_ms - (3 - i) * 3600 * 1000,
            "@bob:mock" if i == 1 else "@alice:mock",
            small_bodies[i],
            {"m.relates_to": {"m.in_reply_to": {"event_id": "$small0"}}}
            if i == 1
            else None,
        )
        for i in range(3)
    ]
    return {
        BIG_ROOM_ID: {
            "name": "Großer Raum",
            "events": big_events,
            "members": [MATRIX_USER_ID, "@alice:mock", "@bob:mock"],
            "unread_count": 0,
            "fully_read_event_id": "$big100",
        },
        SMALL_ROOM_ID: {
            "name": "Kleiner Raum",
            "events": small_events,
            "members": [MATRIX_USER_ID, "@alice:mock", "@bob:mock"],
            "unread_count": 2,
            "fully_read_event_id": None,
        },
    }


def _sync_payload(rooms: dict[str, dict]) -> dict:
    join: dict[str, dict] = {}
    for room_id, room in rooms.items():
        events = room["events"]
        n = len(events)
        timeline_from = max(n - 20, 0)
        state = [
            {
                "type": "m.room.name",
                "state_key": "",
                "sender": MATRIX_USER_ID,
                "content": {"name": room["name"]},
            },
            *[_member_event23(member) for member in room["members"]],
        ]
        account = (
            [
                {
                    "type": "m.fully_read",
                    "content": {"event_id": room["fully_read_event_id"]},
                }
            ]
            if room["fully_read_event_id"]
            else []
        )
        join[room_id] = {
            "state": {"events": state},
            "timeline": {
                "events": events[timeline_from:],
                "prev_batch": f"t{timeline_from}",
                "limited": False,
            },
            "unread_notifications": {"notification_count": room["unread_count"]},
            "account_data": {"events": account},
        }
    return {"next_batch": "s1", "rooms": {"join": join}}


class MockIservHandler(BaseHTTPRequestHandler):
    server_version = "MockIServ/1.0"
    protocol_version = "HTTP/1.1"

    # -- helpers ----------------------------------------------------------
    def log_message(self, *args):  # keep test output quiet
        pass

    def _inject_faults(self, path: str) -> bool:
        """Issue-24 test hooks: hang / transient-failure injection / latency.

        Returns True when a fault response was already sent (hang paths
        answer only after the client gave up; transient failures answer
        immediately with the planned status code).
        """
        server = self.server  # type: ignore[attr-defined]
        for substr in getattr(server, "hang_paths", ()):
            if substr and substr in path:
                time.sleep(getattr(server, "hang_seconds", 120))
                self._send(200, b"hung-too-late")
                return True
        for substr, statuses in list(getattr(server, "fail_plan", {}).items()):
            if substr and substr in path and statuses:
                self._send(statuses.pop(0), b"mock injected transient failure")
                return True
        delay = getattr(server, "request_delay", 0.0)
        if delay:
            time.sleep(delay)
        return False

    def _matrix_authorized(self) -> bool:
        return self.headers.get("Authorization", "") == f"Bearer {MOCK_ACCESS_TOKEN}"

    def _send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8",
              headers: list[tuple[str, str]] | None = None) -> None:
        # request log: one entry per response; RequestLogEntry is a
        # (method, path, status) tuple that also supports dict-style access
        log = getattr(self.server, "request_log", None)
        if log is not None:
            parsed = urlparse(self.path)
            entry = RequestLogEntry(self.command, parsed.path, status, parsed.query)
            entry.response_bytes = len(body)  # used by the issue-#20 live check
            lock = getattr(self.server, "request_lock", None) or threading.Lock()
            with lock:
                log.append(entry)
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers or []:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client already timed out (hang tests, issue #24)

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
        # web session cookies (Path=/iserv); matrix endpoints are routed
        # earlier in do_GET and authenticate via Bearer token instead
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
            float(getattr(self.server, "request_delay", 0.0) or 0.0),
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
        # honour the sync filter's timeline.limit (issue #20: the lightweight
        # context sync asks for limit=1, a full sync for limit=1000); a real
        # homeserver keeps the NEWEST `limit` events of the timeline
        limit = 1000
        raw_filter = (query.get("filter") or [""])[0]
        if raw_filter:
            try:
                value = (
                    json.loads(raw_filter)
                    .get("room", {})
                    .get("timeline", {})
                    .get("limit")
                )
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    limit = value
            except (ValueError, TypeError):
                pass
        payload = matrix_sync_payload(rooms, now_ms)
        for room_id, room_data in payload["rooms"]["join"].items():
            events = rooms[room_id]["events"]
            room_data["timeline"]["events"] = events[-limit:] if limit else []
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
        if self._inject_faults(path):
            return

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

        # -- Matrix client API (messenger) --------------------------------
        if path == "/_matrix/client/v3/sync":
            self._send(200, json.dumps(_sync_response(query)).encode(),
                       "application/json")
            return

        m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/members", path)
        if m:
            room_id = unquote(m.group(1))
            chunk = [
                {"type": "m.room.member", "state_key": uid,
                 "content": {"membership": "join", "displayname": name}}
                for uid, name in DISPLAY_NAMES.items()
                if uid != MOCK_USER_ID
            ]
            self._send(200, json.dumps({"chunk": chunk}).encode(),
                       "application/json")
            return

        m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/event/([^/]+)", path)
        if m:
            event = _all_events().get(unquote(m.group(2)))
            if event is None:
                self._send(404, b'{"errcode":"M_NOT_FOUND"}', "application/json")
            else:
                self._send(200, json.dumps(event).encode(), "application/json")
            return

        m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/messages", path)
        if m:
            room = _matrix_rooms().get(unquote(m.group(1)))
            if room is None:
                self._send(404, b'{"errcode":"M_NOT_FOUND"}', "application/json")
                return
            events = list(reversed(room["timeline"]["events"]))  # dir=b: newest first
            try:
                limit = int((query.get("limit") or ["100"])[0])
            except ValueError:
                limit = 100
            frm = (query.get("from") or [None])[0]
            start = int(frm[1:]) if frm and frm.startswith("t") and frm[1:].isdigit() else 0
            chunk = events[start:start + limit]
            end = f"t{start + limit}" if start + limit < len(events) else None
            self._send(200, json.dumps({"chunk": chunk, "start": frm or "t0", "end": end}).encode(),
                       "application/json")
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
        if self._inject_faults(parsed.path):
            return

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
        self.request_delay = 0.0  # issue #21: per-request RTT in seconds
        # issue #24 fault injection (retry/timeout/hang live checks)
        self.hang_paths: tuple = ()       # substrings that hang for hang_seconds
        self.hang_seconds = 120.0
        self.fail_plan: dict = {}         # substring -> list of status codes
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
        # multi-room fixtures (issue #19 live checks) + the issue #20
        # alpha/beta/gamma/delta rooms (lightweight-sync measurement)
        if matrix_rooms is not None:
            self.matrix_rooms = matrix_rooms
        else:
            self.matrix_rooms = build_matrix_rooms(
                room_count=room_count, unnamed_count=unnamed_count
            )
            for room_id, room_data in _matrix_rooms().items():
                if room_id not in self.matrix_rooms:
                    self.matrix_rooms[room_id] = _spec_from_sync_room(room_id, room_data)
            # issue #23: big room (5000 msgs) + small room for pagination
            for room_id, room in build_matrix_rooms23().items():
                if room_id not in self.matrix_rooms:
                    self.matrix_rooms[room_id] = {
                        "name": room["name"],
                        "members": room["members"],
                        "events": room["events"],
                        "unread": room.get("unread_count", 0),
                    }
        # optional explicit /sync payload override (issue #19)
        self.matrix_sync = None


def _spec_from_sync_room(room_id: str, room_data: dict) -> dict:
    """Convert a raw /sync room entry (issue #20 fixtures) into the
    {"name", "members", "events", "unread"} spec format used by
    matrix_sync_payload()."""
    name = None
    members: list[str] = []
    for event in room_data.get("state", {}).get("events", []):
        if event.get("type") == "m.room.name":
            name = (event.get("content") or {}).get("name")
        elif event.get("type") == "m.room.member":
            members.append(event.get("state_key"))
    return {
        "name": name,
        "members": members or [MOCK_USER_ID],
        "events": list(room_data.get("timeline", {}).get("events", [])),
        "unread": room_data.get("unread_notifications", {}).get(
            "notification_count", 0
        ),
    }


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
    request_delay: float = 0.0,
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
    server = MockIservServer(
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
    # request_delay is applied in _log_request via the attribute below
    server.request_delay = request_delay  # type: ignore[attr-defined]
    return server


if __name__ == "__main__":
    server = make_mock_server(8765)
    print(f"mock iServ on http://{HOST}:{server.server_port}/iserv/")
    server.serve_forever()
