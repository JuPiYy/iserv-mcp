# Issue #19 — Abschlussbericht

**Titel:** Performance: `messages` — einen Matrix-Sync für alle room_ids statt Voll-Sync pro Raum
**Branch:** `perf/issue-19-one-sync-for-messages` (Basis: `9b2529e`, 3 Commits: `e056338` Plan, `594ba16` Fix, `288ce3c` Live-Check/Mock)
**Worktree:** `C:\Users\Josef.JOSEF\Code\iserv-mcp\.sessions\issue-19`
**Plan:** `analysis/issue-19-plan.md` · **Live-Check:** `analysis/issue-19-live-check.py` · **Rohdaten:** `analysis/issue-19-live-results.json` (50 ms RTT), `analysis/issue-19-live-results-150ms.json` (150 ms RTT), `analysis/issue-19-live-run-50ms.txt`

## 1. Zusammenfassung

Das `messages`-Tool löste bisher pro `room_id` über `find_room_by_id()` eine komplette
Raumliste via `/_matrix/client/v3/sync` (+ `/members`-GETs für unbenannte Räume + einen
Displayname-Lookup-POST). Jetzt wird die Raumliste **einmal pro Tool-Call** über die neue
Funktion `list_rooms_by_id()` (`iserv_messenger_rooms.py`) aufgelöst und alle `room_ids`
wird gegen diesen Index gematcht. Ergebnis im Live-Mock (12 Räume, 3 unbenannt,
`messages` mit 5 room_ids): **syncs 5 → 1, Upstream-Requests gesamt 43 → 23**,
Wall-Zeit bei 150 ms simulierter RTT **6,62 s → 3,56 s** (Speedup 1,86×). Unbekannte
`room_id` liefert weiterhin pro Raum `invalid_room`, ohne die anderen Räume abzubrechen;
die `messages`-Payload ist byte-identisch zur Baseline; alle 86 pytest-Tests grün.

## 2. Geänderte Dateien

| Datei | Änderung |
|---|---|
| `iserv_messenger_rooms.py` | Neu: `list_rooms_by_id()` — exakt **ein** `list_rooms()` (ein Sync), Ergebnis nach `room_id` indiziert. `find_room_by_id()` bleibt erhalten und delegiert (gleiche ValueError-Meldung `Kein Raum gefunden: {room_id}`). |
| `iserv_mcp_server.py` | `messages`-Tool: Import `find_room_by_id` → `list_rooms_by_id`; innerhalb der Session **einmal** `rooms_by_id = list_rooms_by_id(...)`; Schleife matcht per `rooms_by_id.get(room_id)`, unbekannt → `ValueError("Kein Raum gefunden: …")` → `invalid_room`-Eintrag wie zuvor. Tool-Schema/Docstring unverändert. |
| `test_iserv_mcp_server.py` | `_mock_messenger()` patched jetzt `iserv_mcp_server.list_rooms_by_id` (bekannte Räume außer `failing_room_ids`). Neu: `test_messages_resolves_room_list_once_for_all_room_ids` (1 Auflösung für 3 room_ids inkl. unbekannter, `invalid_room` ohne Abbruch), `test_list_rooms_by_id_performs_exactly_one_sync`, `test_find_room_by_id_stays_compatible_with_single_sync`. |
| `analysis/mock_iserv.py` | Additiv: Matrix-Endpunkte (`/_matrix/client/v3/sync`, `/rooms/{id}/members`, `/rooms/{id}/messages`, `/rooms/{id}/event/{eid}`, `POST /iserv/messenger/authenticate`, `POST /iserv/messenger/api/lookup/account`), synthetische Matrix-Daten (12 Räume, 3 unbenannt, 1 Reply), `MockIservServer` mit `request_log` + optionaler `latency`, `make_mock_server(port, latency=…, matrix_rooms=…)` bleibt kompatibel. |
| `analysis/issue-19-live-check.py` | Neu: wiederverwendbarer Live-Check (2 Phasen: Baseline `9b2529e` via `git show` nach `analysis/_baseline_repo/`, Branch aus dem Worktree; MCP-Server als Subprozess auf randomisierten freien Ports, `MCP_TLS_ENABLED=false`; echte MCP-Calls via `streamablehttp_client`; Request-Log-Kategorisierung + Wall-Timing + AC-Assertions + JSON-Output). |
| `analysis/issue-19-plan.md` | Plan inkl. Fehler-Loop-Log (s. §3). |

## 3. Plan-Abweichungen + Root-Cause-Analysen der Fehler-Loops

Keine fachlichen Abweichungen vom Plan; die Umsetzung folgte exakt den Schritten 1–5.
Drei Fehler-Loops beim Live-Check (alle im Plan in §8 protokolliert):

1. **`list_rooms` lieferte Fehler-Dict statt Raumliste** — Root Cause: Mock-Set-Cookie
   hat `Path=/iserv`; `/_matrix/*`-Requests tragen daher keine Session-Cookies, der
   cookie-basierte `_require_auth()` leitete auf die Login-Seite um (200/HTML →
   `JSONDecodeError` → `invalid_iserv_url`). Korrektur: Matrix-Routen vor dem
   Cookie-Check, `_require_matrix_auth()` akzeptiert Bearer-Token (wie `matrix_get` sendet).
2. **`unread_messages` lieferte `[]`** — Root Cause: `m.fully_read`-Marker zeigte auf das
   einzige Timeline-Event des Raums, daher war der Marker-Slice leer. Korrektur: Marker
   auf synthetische ID vor der Timeline; Count-Slice `message_events[-count:]` greift.
3. **Skript-Crash `KeyError: 'messages'` in der Timing-Tabelle** — `row()` griff für alle
   Tools auf den `messages`-Eintrag zu. Korrektur: Tool-Name als Parameter.

## 4. Testergebnisse

- `python -m pytest test_iserv_mcp_server.py -v` (final, 2026-11-22T00:48:45Z):
  **86 passed, 2 warnings in 7.38s** (0 failed). Darin die 3 neuen Tests
  (`test_messages_resolves_room_list_once_for_all_room_ids`,
  `test_list_rooms_by_id_performs_exactly_one_sync`,
  `test_find_room_by_id_stays_compatible_with_single_sync`) — alle PASSED.
- Live-Check `python analysis/issue-19-live-check.py --latency 0.05` **und** `--latency 0.15`:
  **12/12 checks passed** in beiden Läufen (randomisierte Ports, z. B. Mock 60686/63698,
  MCP 60857/63748).

## 5. Live MCP-Mock-Abfragen + Roh-Ergebnisse (Branch-Phase, 50 ms RTT)

Setup: Mock `make_mock_server(0, latency=0.05)` (12 Räume, 3 unbenannt, Request-Log),
MCP-Server-Subprozess mit `ISERV_URL` → Mock, `MCP_PORT` = freier Port,
`MCP_TLS_ENABLED=false`; Client via `mcp.client.streamable_http.streamablehttp_client`.

- `list_rooms` → 12 Räume mit `name`/`room_id`/`last_message_sent_at` (13 Requests: 8 Login-Setup + 1 sync + 3 members + 1 lookup; identisch in Baseline und Branch).
- `messages` mit `["!room01:mock", "!room02:mock", "!room03:mock", "!room04:mock", "!unknown:mock"]`:
  - 5 Einträge in Request-Reihenfolge; `!room01..03` (unbenannt) mit
    `room_name = "Anzeigename @user1:mock, Anzeigename @user2:mock, Anzeigename @user3:mock"`,
    `!room04:mock` mit `room_name = "Raum 04"`, je 3–4 Nachrichten
    (`sender`/`body`/`sent_at` mit `Z`, Reply in room01 aufgelöst inkl. `reply_to`-Vollstruktur
    und `event_id`-Markierung der referenzierten Nachricht).
  - Unbekannter Raum (Rohdaten):
    `{"room_id": "!unknown:mock", "room_name": null, "messages": [], "error": {"code": "invalid_room", "message": "Kein Raum gefunden: !unknown:mock"}}`
  - **Payload byte-identisch zur Baseline-Phase** (AC3); keine Credentials/Tokens im Ergebnis.
- `unread_messages` → 2 Raum-Objekte (`!room01:mock`, `!room04:mock`) mit je 1 ungelesener Nachricht.
- `context` → `{"current_date": "2026-11-22", "current_time": "01:48:09", "weekday": "Sunday", "timezone": "Mitteleuropäische Zeit", "timezone_offset": "+0100", "unread_available": true, "unread_count": 2}` — `unread_count` == Summe aus `unread_messages`.

## 6. Timing-Tabelle

### 6a. Fachliche Messung: `messages` mit 5 room_ids (Mock: 12 Räume, 3 unbenannt, 1 Reply)

| Phase | Wall-Zeit @50 ms RTT | Wall-Zeit @150 ms RTT | Requests gesamt | sync | members | lookup | messages-GETs | event-GETs | Login-Setup |
|---|---|---|---|---|---|---|---|---|---|
| **Vorher** (Baseline `9b2529e`) | 2,328 s | 6,624 s | **43** | **5** | 15 | 10 | 4 | 1 | 8 |
| **Nachher** (Branch) | 1,267 s | 3,560 s | **23** | **1** | 3 | 6 | 4 | 1 | 8 |
| Δ | −45 % (1,84×) | −46 % (1,86×) | −20 (−47 %) | **5 → 1** | 15 → 3 | 10 → 6 | unverändert | unverändert | unverändert |

Das Request-Muster der Baseline (5 syncs, 15 members für 3 unbenannte Räume × 5 Syncs)
entspricht exakt der Issue-Messung (dort 50 Requests inkl. 13 Lookups — Differenz durch
Reply-Lookups im deren Mock). Andere Tools unverändert: `list_rooms`/`unread_messages`/`context`
je 13 Requests (1 sync) in beiden Phasen.

### 6b. Phasen-Tracking der Arbeit (UTC)

| Phase | Von | Bis | Dauer |
|---|---|---|---|
| Analyse + Plan (`issue-19-plan.md`, Commit `e056338`) | 00:37:52 | 00:38:55 | ~1 min |
| Implementierung + Test-Anpassung + pytest grün (Commit `594ba16`) | 00:38:55 | 00:42:16 | ~3,3 min |
| Live-Check inkl. 3 Fehler-Loops (Root Causes s. §3), pytest 86 grün, 12/12 Live-Checks @50 ms + @150 ms (Commit `288ce3c`) | 00:42:16 | 00:48:45 | ~6,5 min |
| Report + Final-Test (86 passed, 00:48:45) | 00:48:45 | ~00:50 | ~1,5 min |

## 7. Akzeptanzkriterien — Erfüllungsstatus

| Kriterium | Status | Nachweis |
|---|---|---|
| `messages` mit N room_ids erzeugt genau **1 sync** (statt N) im Mock-Log | ✅ | Live-Check AC1: branch `sync=1` bei 5 room_ids (Baseline-Sanity: `sync=5`); Unit-Test `test_list_rooms_by_id_performs_exactly_one_sync` + `test_messages_resolves_room_list_once_for_all_room_ids` |
| Unbekannte room_id → weiterhin `invalid_room` pro Raum, ohne andere Räume abzubrechen | ✅ | Live-Check AC2 (Entry `!unknown:mock` mit `error.code=invalid_room`, Meldung `Kein Raum gefunden: !unknown:mock`, 4 andere Räume mit Nachrichten); Test `test_messages_multiple_rooms_keep_per_room_errors` + neuer Tool-Test |
| Ergebnisse unverändert; bestehende Tests grün | ✅ | Live-Check AC3: Payload branch == baseline (byte-identisch); pytest **86 passed** |

## 8. Offene Punkte / Nicht-Ziele

- Kein kurzzeitiges Caching der Raumliste über Tool-Calls hinweg (im Issue nur als
  "optional" vorgeschlagen); pro Call genau 1 Sync ist umgesetzt. Issue #17 (Session-Cache)
  und #22 (Lookup-Cache) sind eigene Issues und bewusst nicht angefasst.
- `login_setup=8` Requests pro Tool-Call bleiben (Issue #17, separates Issue).
- `analysis/_baseline_repo/` (Baseline-Kopie aus `git show 9b2529e:…`) ist **transient**:
  Das Live-Check-Skript materialisiert es bei jedem Lauf neu und es wurde nach den Läufen
  gelöscht, damit `git status` clean bleibt; die Laufzeit-Logs (`_mcp_server*.log`) bleiben
  lokal. Die Ergebnis-JSONs (`issue-19-live-results*.json`, `issue-19-live-run-50ms.txt`)
  sind als Mess-Evidenz committed.
- Keine echten Credentials im Spiel: Tests/Live-Check nutzen nur `mockuser`/`mockpass`
  bzw. Dummy-Bearer-Token.
