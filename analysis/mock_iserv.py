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

MOCK_USER_ID = "@mockuser:server"
MOCK_ACCESS_TOKEN = "mock-matrix-access-token"

DISPLAY_NAMES = {
    "@mockuser:server": "Mock User",
    "@anna:server": "Anna Beispiel",
    "@ben:server": "Ben Muster",
}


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


class MockIservHandler(BaseHTTPRequestHandler):
    server_version = "MockIServ/1.0"
    protocol_version = "HTTP/1.1"

    # -- helpers ----------------------------------------------------------
    def log_message(self, *args):  # keep test output quiet
        pass

    def _log_request(self, body_bytes: int = 0) -> None:
        """Append one entry per incoming request to server.request_log."""
        log = getattr(self.server, "request_log", None)
        if log is None:
            return
        parsed = urlparse(self.path)
        entry = {
            "method": self.command,
            "path": parsed.path,
            "query": parsed.query,
            "request_bytes": body_bytes,
            "status": 0,
            "response_bytes": 0,
        }
        log.append(entry)
        self._current_log_entry = entry

    def _send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8",
              headers: list[tuple[str, str]] | None = None) -> None:
        entry = getattr(self, "_current_log_entry", None)
        if entry is not None:
            entry["status"] = status
            entry["response_bytes"] = len(body)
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
        cookies = self._cookies()
        return any(cookies.get(n) for n in ("IServSession", "IServSAT", "IServSATId"))

    def _require_auth(self) -> bool:
        # Matrix client API is authorized by the Bearer access token (the web
        # session cookies are scoped to Path=/iserv and not sent here)
        if urlparse(self.path).path.startswith("/_matrix/"):
            if self.headers.get("Authorization", "") == f"Bearer {MOCK_ACCESS_TOKEN}":
                return True
            self._send(401, b'{"errcode":"M_UNKNOWN_TOKEN","error":"bad token"}',
                       "application/json")
            return False
        if self._authenticated():
            return True
        self._redirect("/iserv/auth/login")
        return False

    # -- routing ----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        self._log_request()
        parsed = urlparse(self.path)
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
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8", "replace")
        self._log_request(body_bytes=length)
        form = parse_qs(body)
        port = self.server.server_port  # type: ignore[attr-defined]

        if parsed.path == "/iserv/messenger/authenticate":
            self._send(200, json.dumps({
                "access_token": MOCK_ACCESS_TOKEN,
                "user_id": MOCK_USER_ID,
                "home_server": "server",
            }).encode(), "application/json")
            return

        if parsed.path == "/iserv/messenger/api/lookup/account":
            try:
                payload = json.loads(body) if body else {}
            except ValueError:
                payload = {}
            identifiers = payload.get("identifiers") or []
            accounts = {
                uid: {"displayName": DISPLAY_NAMES[uid]}
                for uid in identifiers
                if uid in DISPLAY_NAMES
            }
            self._send(200, json.dumps({"accounts": accounts}).encode(),
                       "application/json")
            return

        if parsed.path == "/iserv/auth/login":
            user = form.get("_username", [""])[0]
            password = form.get("_password", [""])[0]
            if user != "mockuser" or password != "mockpass":
                self._send(200, "<html><body>Anmeldung fehlgeschlagen</body></html>".encode())
                return
            target = (parse_qs(parsed.query).get("_target_path") or [_authorize_query()])[0]
            target = target.replace("HOST:PORT", f"{HOST}:{port}")
            headers = [
                ("Set-Cookie", f"IServAuthSession=mock-authsession-{port}; path=/iserv/auth; httponly; samesite=lax"),
            ]
            if form.get("_remember_me"):
                headers.append(("Set-Cookie", f"IServAuthRemember=mock-remember-{port}; Max-Age=2678400; path=/iserv/auth; httponly; samesite=lax"))
            self._redirect(target, headers)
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


def make_mock_server(port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((HOST, port), MockIservHandler)
    # request log for performance measurements: one entry per incoming
    # request with method/path/query and request/response byte counts
    server.request_log = []  # type: ignore[attr-defined]
    return server


if __name__ == "__main__":
    server = make_mock_server(8765)
    print(f"mock iServ on http://{HOST}:{server.server_port}/iserv/")
    server.serve_forever()
