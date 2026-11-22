# Issue #20 — Plan: `context` verschlanken (volle unread-Auflösung nur für eine Zahl)

Branch: `perf/issue-20-lightweight-context` (Basis: 9b2529e)
Start: 2026-11-22T01:36:54+01:00

## 1. Problem

`context` (`iserv_mcp_server.py`, Tool-Definition ab ca. Zeile 390, Aufruf in
Zeile ~405-406) ruft für die reine unread-Zahl `get_unread_messages(session, auth,
base_url)` auf. Das ist die **volle** unread-Auflösung:

- kompletter Login-Handshake + `POST /iserv/messenger/authenticate`
  (`authenticated_session()` in `iserv_mcp_server.py`)
- `GET /_matrix/client/v3/sync` mit Filter `room.timeline.limit = 1000`
  (große Payload pro Raum) in `get_unread_messages`
  (`iserv_messenger_rooms.py` ab ca. Zeile 589, Sync-Request ca. Zeile 620-640)
- pro unbenanntem unread-Raum: `GET /rooms/{id}/members`
  (`fetch_room_member_ids`) + `POST /iserv/messenger/api/lookup/account`
  (`resolve_display_names`) für den Raumnamen
- pro unread-Raum: weiterer Lookup-POST für Sender-Displaynames +
  `resolve_replies()` (1 GET pro reply-Event + Lookup)

Gemessen laut Issue (Mock): **16 Upstream-Requests, 2,5 s bei 150 ms RTT** — nur
um `unread_count` zu liefern.

## 2. Betroffene Code-Stellen

| Datei | Stelle | Änderung |
|---|---|---|
| `iserv_messenger_rooms.py` | `get_unread_messages` (ca. Zeile 589-700) | bleibt unverändert (volle Auflösung für das `unread_messages`-Tool) |
| `iserv_messenger_rooms.py` | neu: `get_unread_count()` | **neue** leichtgewichtige Funktion: 1 Sync mit Filter `timeline.limit = 1` + `state.lazy_load_members`, Auswertung nur über `unread_notifications.notification_count`; kein Member-Fetch, kein Lookup, keine Reply-Auflösung |
| `iserv_mcp_server.py` | Import (Zeile ~44) | `get_unread_count` importieren |
| `iserv_mcp_server.py` | `context()` (ca. Zeile 390-412) | statt `get_unread_messages(...)` → `get_unread_count(session, auth, base_url)`; unread_count = die Zahl direkt; Fehlerfall unverändert (Clock-Felder + `unread_available: null`, `unread_count: null`, `error`-Objekt) |
| `iserv_mcp_server.py` | `context()`-Docstring | Hinweis auf leichten unread-Check (nur Zahl, keine Nachrichtenauflösung) |
| `analysis/mock_iserv.py` | Mock-Server | Matrix-Endpunkte hinzufügen (`POST /iserv/messenger/authenticate`, `GET /_matrix/client/v3/sync` mit Filter-Auswertung + Payload-Größen-Messung, `POST /iserv/messenger/api/lookup/account`, `GET /rooms/{id}/members`, `GET /rooms/{id}/event/{eid}`, `GET /rooms/{id}/messages`) + serverseitiges **Request-Log** (`server.request_log`) |
| `test_iserv_mcp_server.py` | `test_situational_context_has_clock_and_unread_status` + `_context_manager` | Test patcht künftig `get_unread_count` statt `get_unread_messages`; `_context_manager` um `count=`-Kwarg erweitern |
| `test_iserv_mcp_server.py` | neu | Unit-Tests für `get_unread_count` (1 Sync, timeline.limit=1, keine Lookups/Member/Replies, Window-Semantik) + `context`-Fehlerfall (Clock + error-Objekt, kein harter Fehler) |
| `analysis/issue-20-live-check.py` | neu | wiederverwendbares Live-Check-Skript (s.u.) |

## 3. Semantik von `unread_count` (Akzeptanzkriterium 1)

Bisher: `unread_count = Σ len(room["messages"])` aus `get_unread_messages` mit
Default-Fenster (24 h) — also Summe der unread messages **im Zeitfenster**.

Neu (`get_unread_count`): ein Sync mit `timeline.limit = 1` liefert pro Raum
`unread_notifications.notification_count` (server-seitige unread-Zahl) und das
neueste Timeline-Event. Daraus:

- count = Σ `notification_count` über alle joined rooms,
- **Zeitfenster**: liegt das neueste Event eines Raums vor `since` (untere
  Fenstergrenze, Default: now − 24 h), liegt kein unread message im Fenster →
  Beitrag 0. (Ungelesene Nachrichten sind stets die neuesten Nachrichten eines
  Raums; liegt das neueste Event im Fenster, tragen die unread messages des Raums
  zur Fenster-Summe bei.)

Damit bleibt `unread_available`/`unread_count` korrekt (Summe der unread messages
im Zeitfenster) für den Normalfall; exakt bleibt die Semantik insbesondere, wenn
alle unread messages innerhalb des Fensters liegen (Regelfall) oder der ganze Raum
außerhalb liegt.

## 4. Konkrete Umsetzungsschritte

1. Branch anlegen (erledigt), Base-Snapshot der 3 Python-Dateien nach
   `analysis/_base_snapshot/` für die Vorher-Messung (erledigt).
2. `analysis/mock_iserv.py` erweitern:
   - `make_mock_server(port)` hängt `server.request_log = []` an; jeder
     Request wird als `{"method", "path", "query", "body_bytes",
     "response_bytes"}` geloggt.
   - `POST /iserv/messenger/authenticate` → JSON `{access_token, user_id,
     home_server}` (Dummy-Werte).
   - `GET /_matrix/client/v3/sync` → synthetische Räume (2 Räume mit unread
     counts, Timeline-Events inkl. `origin_server_ts` relativ zu `now`,
     `m.fully_read` in account_data, `m.room.name` in state). Der `filter`
     -Query-Parameter wird geparst und `timeline.limit` angewendet
     (Events werden entsprechend gekürzt), damit die Payload-Größe des Sync
     messbar vom Filter abhängt.
   - `POST /iserv/messenger/api/lookup/account` → Displaynames.
   - `GET /_matrix/client/v3/rooms/{roomId}/members`,
     `/rooms/{roomId}/event/{eventId}`, `/rooms/{roomId}/messages` (Pagination
     via `from`/`limit`/`dir=b`) für `messages`/`unread_messages` im Live-Check.
   - Die bestehenden Web-Endpunkte (Login, Exercise) bleiben unverändert, damit
     die bestehenden E2E-Tests (homework) weiterlaufen.
3. `iserv_messenger_rooms.py`: `get_unread_count()` implementieren (siehe §3),
   Konstante `UNREAD_COUNT_TIMELINE_LIMIT = 1`.
4. `iserv_mcp_server.py`: Import + `context()` umstellen + Docstring anpassen.
5. Tests: bestehenden context-Test auf `get_unread_count` umstellen, neue Tests
   (s.o.).
6. `analysis/issue-20-live-check.py`: startet `make_mock_server(0)` (Port 0 =
   randomisiert) + MCP-Server als Subprozess (eigenes randomisiertes `MCP_PORT`,
   `MCP_TLS_ENABLED=false`, `ISERV_URL` auf Mock), führt echte MCP-Tool-Calls über
   `streamablehttp_client` aus (`context`, `unread_messages`, `messages`,
   `homework`), misst pro Call: Wall-Zeit (`time.perf_counter`) + Anzahl Requests
   im Mock-Log + Sync-Payload-Größe.Modes: `--server-dir` (REPO = Branch bzw.
   `analysis/_base_snapshot` = Base 9b2529e) für Vorher/Nachher-Vergleich.
7. pytest + Live-Checks (vorher/nachher), Fehler-Loop falls nötig.
8. Report `analysis/issue-20-report.md`.

## 5. Risiken

- **Semantik-Drift**: `notification_count` ist die server-seitige unread-Zahl
  (nicht fenstergefiltert). Bei unread messages, die älter als das 24-h-Fenster
  sind, kann die Zahl vom bisherigen fenstergefilterten Wert abweichen. Gegenmaßnahme:
  `since`-Prüfung über das neueste Timeline-Event (limit=1) — Räume komplett
  außerhalb des Fensters tragen 0 bei. Restrisiko: unread-Spanne, die die
  Fenstergrenze schneidet (Randfall) — dokumentiert im Report.
- **Bestehender Test patcht `get_unread_messages`**: muss auf `get_unread_count`
  umgestellt werden (Test-Anpassung, Verhalten bleibt abgedeckt).
- **Mock-Erweiterung** könnte bestehende E2E-Tests (homework) stören — additive
  Endpunkte, bestehende bleiben unangetastet; wird durch pytest verifiziert.
- **Test-Snapshot** `analysis/_base_snapshot/` darf nicht committet werden
  (nur Arbeitskopie für Messung) — landet nicht im Commit.

## 6. Testplan

- `python -m pytest test_iserv_mcp_server.py -v` — alle Tests grün (inkl. angepasstem
  context-Test und neuen Unit-Tests).
- Live: `python analysis/issue-20-live-check.py` (Branch) und
  `python analysis/issue-20-live-check.py --server-dir analysis/_base_snapshot`
  (Base) — Vergleich:
  - `context`: unread_available/unread_count identisch & plausibel (Mock: 2 Räume,
    counts z. B. 3 + 2 → 5), Request-Anzahl im Mock-Log: vorher 8 Setup + 1 Sync
    (limit=1000) + Members/Lookups/Replies; nachher 8 Setup + 1 Sync (limit=1),
    **keine** Lookup-/Member-/Reply-Requests.
  - Sync-Payload-Größe vorher vs. nachher (aus Mock-Log `response_bytes` des
    `/sync`-Requests).
  - Fehlerfall: MCP-Server mit `ISERV_URL` auf einen toten Port → `context`
    liefert Clock-Felder + `unread_available: null`, `unread_count: null` +
    `error`-Objekt (kein harter Fehler).
  - `unread_messages` und `messages` weiterhin plausible Ergebnisse (volle
    Auflösung unverändert).
- Timing: `time.perf_counter()`-Phasen (Analyse/Plan, Implementierung, Tests,
  Mock-Checks) + fachliche Messung (Upstream-Requests + Wall-Zeit pro Tool-Call
  vorher/nachher) kommen in den Report.

## 7. Timing-Messung (fachlich)

Pro Tool-Call (`context`, plus `unread_messages`/`messages` als Referenz):
- Anzahl Upstream-Requests: aus `server.request_log` des Mocks (Diff pro Call).
- Wall-Zeit: `time.perf_counter()` um den MCP-`call_tool`.
- Sync-Payload: `response_bytes` des `/sync`-Requests im Mock-Log.
Vorher = Base 9b2529e (Snapshot), nachher = Branch. Lockale RTT (kein 150 ms
Delay nötig; Request-Anzahl ist der harte Messwert, Wall-Zeit skaliert lokal
proportional).

## 8. Fehler-Loop / Root-Cause-Analysen (nach Umsetzung ergänzt)

1. **Mock-Sync lieferte 302 statt JSON** — Root Cause: die Web-Session-Cookies
   sind `Path=/iserv` und werden an `/_matrix/...` nicht gesendet; der Mock
   prüfte nur Cookies. Korrektur: `/_matrix/*` wird im Mock über den
   `Authorization: Bearer <token>`-Header authentifiziert (wie beim echten
   Homeserver, der Matrix-Token statt Cookie nutzt).
2. **`reply_to` wurde im Live-Check nicht aufgelöst** — Root Cause: der Client
   sendet `quote(room_id, safe='')`/`quote(event_id, safe='')`, also
   `/%21alpha%3Aserver/event/%24a3`; der Mock matchte die Roh-Pfadsegmente und
   fand `$a3` nicht (404 → `resolve_replies` fängt RequestException und lässt
   reply_to unverändert). Korrektur: Mock dekodiert Pfadsegmente mit `unquote`.
3. **Live-Check-Prüfung `messages` schlug fehl** — Root Cause: bei genau einem
   Raum wird das Listen-Ergebnis als ein Dict-Content-Block serialisiert, nicht
   als Liste. Korrektur: Check akzeptiert beides.
4. **Base-Lauf meldet 4 "FAIL"** — erwartet: das sind genau die neuen
   Issue-20-Checks (leichtgewichtiger context), die der Base nicht erfüllt;
   alle übrigen 25 Checks (Semantik unread_count=5, Fehlerfall, andere Tools)
   sind im Base-Lauf grün.

## 9. Ist-Messwerte (nach Umsetzung, Mock mit 4 Räumen, !alpha mit 400
    gelesenen + 3 ungelesenen Nachrichten, !beta 2 ungelesen, !delta 2 ungelesen
    aber 30 h alt, !gamma 0)

| Call | Base 9b2529e | Branch |
|---|---|---|
| `context` Requests | 15 (8 Setup + 1 Sync + 4 Lookups + 1 Members + 1 Reply-Event) | **9** (8 Setup + 1 Sync) |
| `context` Sync-Payload | 79.165 B (timeline.limit=1000) | **2.056 B** (timeline.limit=1) |
| `context` unread_count | 5 | **5** (identisch) |
| `context` Wall (lokal) | 0,074 s | 0,059 s |
| `unread_messages` Requests | 15 | 15 (unverändert, volle Auflösung) |
| Fehlerfall (iServ down) | Clock + nulls + error | Clock + nulls + error (unverändert) |

