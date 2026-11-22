# Issue #19 — Plan: `messages` — einen Matrix-Sync für alle room_ids statt Voll-Sync pro Raum

Branch: `perf/issue-19-one-sync-for-messages` (Basis: 9b2529e)
Worktree: `C:\Users\Josef.JOSEF\Code\iserv-mcp\.sessions\issue-19`

## 1. Problem

Das `messages`-Tool in `iserv_mcp_server.py` (Schleife ab ca. Zeile 530) ruft **pro
`room_id`** `find_room_by_id(session, auth, base_url, room_id)` auf.
`find_room_by_id` (`iserv_messenger_rooms.py:342`) ruft jeweils `list_rooms()` auf,
und `list_rooms()` (`iserv_messenger_rooms.py:292`) macht **einen kompletten
`GET /_matrix/client/v3/sync`** plus (über `named_rooms`) pro unbenanntem Raum einen
`GET /rooms/{id}/members` und danach einen Displayname-Lookup
`POST /iserv/messenger/api/lookup/account`.

Gemessen laut Issue (Mock, 12 Räume, 3 unbenannt): `messages` mit 5 room_ids =
**50 Upstream-Requests** (5 syncs, 15 members, 13 lookups), 7,7 s bei 150 ms RTT.

## 2. Betroffene Code-Stellen

- `iserv_mcp_server.py:42` — Import von `find_room_by_id`
- `iserv_mcp_server.py:530-556` — Schleife im `messages`-Tool: pro `room_id`
  `find_room_by_id(...)` + `get_last_messages(...)`, `ValueError` → `invalid_room`-Eintrag
- `iserv_messenger_rooms.py:342-356` — `find_room_by_id()` (pro Aufruf ein `list_rooms()`)
- `iserv_messenger_rooms.py:292-305` — `list_rooms()` (ein `/_matrix/client/v3/sync`)
- `test_iserv_mcp_server.py:756-801` — `_mock_messenger()` patched
  `iserv_mcp_server.find_room_by_id`
- `analysis/mock_iserv.py` — Mock hat bisher nur Web-/Exercise-Endpunkte; für den
  Live-Check fehlen die Matrix-Endpunkte (`/iserv/messenger/authenticate`,
  `/_matrix/client/v3/sync`, `/rooms/{id}/members`, `/rooms/{id}/messages`,
  `/rooms/{id}/event/{eid}`, `POST /iserv/messenger/api/lookup/account`) und ein
  Request-Log.

## 3. Umsetzungsschritte

1. **`iserv_messenger_rooms.py`**: neue Funktion
   `list_rooms_by_id(session, auth, matrix_base_url) -> dict[str, tuple[str, str]]`
   — ruft `list_rooms()` **exakt einmal** auf (ein Sync) und indiziert das Ergebnis
   nach `room_id`. `find_room_by_id()` bleibt als API erhalten, wird aber auf
   `list_rooms_by_id()` delegiert (gleiche Fehlermeldung `Kein Raum gefunden: {id}`).
2. **`iserv_mcp_server.py`** (`messages`-Tool): Import von `find_room_by_id` durch
   `list_rooms_by_id` ersetzen. Innerhalb der `authenticated_session` wird **einmal**
   `rooms_by_id = list_rooms_by_id(session, auth, base_url)` aufgelöst; in der Schleife
   wird pro `room_id` nur noch `rooms_by_id.get(room_id)` gemacht. Unbekannter Raum →
   `ValueError("Kein Raum gefunden: {room_id}")` → wie bisher `invalid_room`-Eintrag
   (`room_name: None`, `messages: []`), andere Räume laufen weiter. Die `try/except
   ValueError`-Struktur pro Raum bleibt erhalten, damit das Fehlerverhalten identisch
   ist.
3. **`test_iserv_mcp_server.py`**: `_mock_messenger()` patched künftig
   `iserv_mcp_server.list_rooms_by_id` (liefert bekannte Räume außer `failing_room_ids`).
   Neuer Test: `messages` mit mehreren room_ids (inkl. unbekannter) ruft
   `list_rooms_by_id` **exakt einmal** auf und liefert pro Raum `invalid_room` ohne
   Abbruch. Außerdem Unit-Test auf Ebene `iserv_messenger_rooms`: `list_rooms_by_id`
   erzeugt genau einen `/_matrix/client/v3/sync`-Aufruf; `find_room_by_id` bleibt
   kompatibel.
4. **`analysis/mock_iserv.py`** (additiv, bestehende Routen unverändert):
   - `MockIservServer(ThreadingHTTPServer)` mit `request_log` (Liste aus
     `{method, path, t}`), `latency` (simulierte RTT pro Request, Default 0) und
     `matrix_rooms` (synthetische Matrix-Daten: 12 Räume, 3 unbenannt/DM).
   - `make_mock_server(port=0, *, latency=0.0, matrix_rooms=None)` bleibt
     abwärtskompatibel (`make_mock_server(0)` funktioniert weiter).
   - Neue Endpunkte: `POST /iserv/messenger/authenticate`,
     `POST /iserv/messenger/api/lookup/account`, `GET /_matrix/client/v3/sync`,
     `GET /_matrix/client/v3/rooms/{id}/members`, `GET /_matrix/client/v3/rooms/{id}/messages`,
     `GET /_matrix/client/v3/rooms/{id}/event/{eid}`. Jeder Request wird im
     `request_log` erfasst.
5. **`analysis/issue-19-live-check.py`** (neu, wiederverwendbar): startet Mock
   (`make_mock_server(0, latency=...)`), materialisiert die Baseline-Dateien aus
   Commit 9b2529e via `git show` nach `analysis/_baseline_repo/` (nur innerhalb des
   Worktrees), startet je Phase den MCP-Server als Subprozess
   (`ISERV_URL` → Mock, `MCP_PORT` = freier randomisierter Port,
   `MCP_TLS_ENABLED=false`) und führt echte MCP-Tool-Calls über
   `streamablehttp_client` aus: `list_rooms`, `messages` mit 5 room_ids (4 gültig +
   1 unbekannt), `unread_messages`, `context`. Misst `time.perf_counter()` pro Call
   und wertet das Mock-Request-Log aus (Anzahl syncs/members/lookups/messages/wall).

## 4. Akzeptanzkriterien (aus dem Issue) und wie sie geprüft werden

- **messages mit N room_ids erzeugt genau 1 sync (statt N) im Mock-Log** → Live-Check
  zählt `/_matrix/client/v3/sync`-Einträge im Log-Fenster des `messages`-Calls
  (Vorher: N=5, Nachher: 1) + neuer Unit-Test (list_rooms_by_id wird 1× aufgerufen).
- **Unbekannte room_id liefert weiterhin `invalid_room` pro Raum, ohne andere Räume
  abzubrechen** → Live-Check prüft den Eintrag für `!unknown:mock`
  (`error.code == "invalid_room"`, andere 4 Räume mit Nachrichten) + bestehender
  Test `test_messages_multiple_rooms_keep_per_room_errors` (angepasst) + neuer Test.
- **Ergebnisse unverändert; bestehende Tests grün** → Live-Check vergleicht die
  `messages`-Payload (room_id/room_name/messages) zwischen Baseline- und
  Branch-Phase auf Gleichheit; `pytest test_iserv_mcp_server.py -v` komplett grün.

## 5. Risiken / Mitigation

- **Test-Mock bricht**: `_mock_messenger` patched `find_room_by_id` — das Tool nutzt
  danach `list_rooms_by_id`; der Mock wird entsprechend umgestellt (gleiche
  Fehlermeldung, gleiche Assertions bleiben gültig).
- **Fehlermessage ändern**: `Kein Raum gefunden: {room_id}` wird 1:1 beibehalten
  (Test assertet Substring).
- **Mock-Erweiterung bricht bestehende Homework-Tests**: additive Routen,
  `latency=0` Default, `make_mock_server(0)`-Signatur kompatibel.
- **Nebenläufigkeit**: `request_log` wird aus Handler-Threads appendsicher via
  `list.append` (GIL) genutzt; der Live-Check liest ihn nach Abschluss des Calls.
- **Baseline-Messung**: Baseline-Code liegt als Kopie aus `git show 9b2529e:...`
  unter `analysis/_baseline_repo/` (innerhalb des Worktrees, wird nicht committed);
  der Subprozess läuft mit `cwd` auf dieser Kopie.

## 6. Testplan

1. `python -m pytest test_iserv_mcp_server.py -v` — alle Tests grün (inkl. neuer).
2. `python analysis/issue-19-live-check.py --latency 0.05` — Live-MCP-Check gegen
   Mock auf randomisierten Ports; prüft Akzeptanzkriterien und schreibt
   `analysis/issue-19-live-results.json`.
3. Vergleich Vorher (Baseline 9b2529e) vs. Nachher (Branch): Upstream-Request-Anzahl
   und Wall-Zeit pro `messages`-Tool-Call (5 room_ids, 12 Räume/3 unbenannt, latency
   0.05 s simulierte RTT).

## 7. Timing-Messung (fachlich)

- Pro Tool-Call: Wall-Zeit via `time.perf_counter()` im Live-Check; Upstream-Requests
  via Mock-`request_log` (Gesamt + aufgeschlüsselt: sync / members / lookup /
  messages / event / login-setup), jeweils für Baseline- und Branch-Phase.
- Phasen-Tracking der Arbeit (Analyse/Plan, Implementierung, Tests, Mock-Checks,
  Report) via UTC-Zeitstempel in `analysis/issue-19-report.md`.

## 8. Fehler-Loop-Log

- **Loop 1 (Live-Check, erster Lauf)**: `list_rooms` lieferte ein Fehler-Dict statt
  Raumliste (`KeyError: 'room_id'`). Root Cause: Mock-Set-Cookie hat `Path=/iserv`,
  daher senden `/_matrix/*`-Requests keine Session-Cookies; der cookie-basierte
  `_require_auth()` leitete auf die Login-Seite um (200 HTML → JSONDecodeError →
  `invalid_iserv_url`). Korrektur: Matrix-Routen VOR dem Cookie-Check platziert und
  `_require_matrix_auth()` eingeführt (akzeptiert Session-Cookies ODER
  `Authorization: Bearer ...`, wie `matrix_get` es sendet).
- **Loop 2 (Live-Check)**: `unread_messages` lieferte `[]`. Root Cause: Mock setzte
  `m.fully_read`-Marker auf genau das einzige Timeline-Event des Raums; dadurch war
  `marker in timeline event ids` wahr und der Slice `events[marker+1:]` leer.
  Korrektur: Marker auf eine synthetische ID vor der Timeline gelegt, sodass der
  Count-basierte Slice `message_events[-count:]` greift.
- **Loop 3 (Live-Check-Skript)**: `KeyError: 'messages'` in der Timing-Tabelle —
  `row()` griff für alle Tools auf den `messages`-Eintrag zu. Korrektur: `row()`
  nimmt den Tool-Namen als Parameter.
