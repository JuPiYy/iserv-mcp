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

    def _log_request(self, path: str) -> None:
        server = self.server  # type: ignore[attr-defined]
        if hasattr(server, "request_log"):
            self._log_entry = {"method": self.command, "path": path, "status": None}
            server.request_log.append(self._log_entry)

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
        entry = getattr(self, "_log_entry", None)
        if entry is not None and entry.get("status") is None:
            entry["status"] = status
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers or []:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client already timed out (hang tests)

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
        if self._authenticated():
            return True
        self._redirect("/iserv/auth/login")
        return False

    # -- routing ----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)
        port = self.server.server_port  # type: ignore[attr-defined]
        self._log_request(path)
        if self._inject_faults(path):
            return

        # --- Matrix media + client API (bearer-token auth) ---
        if path.startswith("/_matrix/"):
            if not self._matrix_authorized():
                self._send(401, b'{"error":"unauthorized"}', "application/json")
                return
            m = re.fullmatch(r"/_matrix/media/v3/download/([^/]+)/(.+)", path)
            if m:
                self._send(200, MOCK_MEDIA_BYTES, "application/octet-stream", headers=[
                    ("Content-Disposition", 'attachment; filename="mock.bin"'),
                ])
                return
            if path == "/_matrix/client/v3/sync":
                self._send(200, json.dumps(matrix_sync_payload()).encode(),
                           "application/json")
                return
            m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/messages", path)
            if m:
                self._send(200, json.dumps(matrix_room_messages(m.group(1))).encode(),
                           "application/json")
                return
            m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/members", path)
            if m:
                self._send(200, json.dumps(matrix_room_members(m.group(1))).encode(),
                           "application/json")
                return
            m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/event/([^/]+)", path)
            if m:
                event = _find_matrix_event(m.group(1), m.group(2))
                if event is None:
                    self._send(404, b'{"error":"not found"}', "application/json")
                else:
                    self._send(200, json.dumps(event).encode(), "application/json")
                return
            self._send(404, b'{"error":"not found"}', "application/json")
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
        path = unquote(parsed.path)
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8", "replace")
        form = parse_qs(body)
        port = self.server.server_port  # type: ignore[attr-defined]
        self._log_request(path)
        if self._inject_faults(path):
            return

        if path == "/iserv/messenger/authenticate":
            if not self._require_auth():
                return
            self._send(200, json.dumps({
                "access_token": MOCK_ACCESS_TOKEN,
                "user_id": MOCK_USER_ID,
                "home_server": f"http://{HOST}:{port}",
            }).encode(), "application/json")
            return

        if path == "/iserv/messenger/api/lookup/account":
            if not self._require_auth():
                return
            try:
                identifiers = json.loads(body or "{}").get("identifiers", [])
            except ValueError:
                identifiers = []
            accounts = {
                identifier: {"displayName": DISPLAY_NAMES.get(identifier, identifier)}
                for identifier in identifiers
            }
            self._send(200, json.dumps({"accounts": accounts}).encode(),
                       "application/json")
            return

        if path == "/iserv/auth/login":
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


class MockIservServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with issue-24 test hooks.

    Attributes:
        request_log:   list of {"method", "path", "status"} per upstream
                       request (status filled when the response is sent).
        request_delay: artificial latency (seconds) applied to every request.
        fail_plan:     {path-substring: [status, ...]} — the listed status
                       codes are returned (one per request) before the path
                       is served normally again (transient 5xx testing).
        hang_paths:    set of path-substrings that sleep ``hang_seconds``
                       before answering (hanging-upstream testing).
        hang_seconds:  sleep duration for hang_paths (default 120 s; the
                       client is expected to time out long before).
    """

    daemon_threads = True

    def __init__(self, server_address, handler_class=MockIservHandler) -> None:
        super().__init__(server_address, handler_class)
        self.request_log: list[dict] = []
        self.request_delay = 0.0
        self.fail_plan: dict[str, list[int]] = {}
        self.hang_paths: set[str] = set()
        self.hang_seconds = 120.0

    def count_requests(self, path_substring: str) -> int:
        return sum(
            1 for entry in self.request_log if path_substring in entry["path"]
        )


def make_mock_server(port: int = 0) -> MockIservServer:
    return MockIservServer((HOST, port), MockIservHandler)


if __name__ == "__main__":
    server = make_mock_server(8765)
    print(f"mock iServ on http://{HOST}:{server.server_port}/iserv/")
    server.serve_forever()
