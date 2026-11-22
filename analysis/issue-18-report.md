# Issue #18 — Abschlussbericht: Reply-Auflösung in `resolve_replies()` bündeln

Branch: `perf/issue-18-bundle-reply-resolution` (Basis: `9b2529e`)
Worktree: `C:\Users\Josef.JOSEF\Code\iserv-mcp\.sessions\issue-18`
Report erstellt: 2026-11-22T00:49Z
Plan: `analysis/issue-18-plan.md` (inkl. Addendum Fehler-Loop/RCA)

## 1. Zusammenfassung

`resolve_replies()` (`iserv_messenger_rooms.py`) machte bisher **einen
sequentiellen `GET /_matrix/client/v3/rooms/{roomId}/event/{eventId}` pro
`reply_to`-Event** (O(R) Requests, O(R×RTT) Wall-Zeit). Jetzt werden
Reply-Ziele zuerst aus den **bereits geholten Events** aufgelöst
(Paginierungs-Seiten von `/messages` bzw. Sync-Timeline) — das kostet
**0 zusätzliche Requests** — und nur wirklich fehlende Ziele werden über
einen **begrenzten Thread-Pool (max. 8) parallel** nachgeladen.

Gemessen live gegen den Matrix-Mock (5000 Nachrichten, 100 Antworten,
150 ms simulierte RTT, `messages` mit `window_hours=0`):
**101 → 1 reply-event-GETs** (nur das bewusst unlösbare Ghost-Event;
bei voll auflösbaren Zielen 0), **164 → 64 Requests gesamt**,
**25,48 s → 9,94 s Wall-Zeit** (−61 %). Ausgabe ist identisch zur Basis
(backward compatible), alle Tests grün.

## 2. Geänderte Dateien

| Datei | Änderung |
|---|---|
| `iserv_messenger_rooms.py` | `resolve_replies()` um optionales `known_events` erweitert: lokale Auflösung ohne Request; fehlende Ziele parallel via `ThreadPoolExecutor` (`REPLY_FETCH_MAX_WORKERS = 8`); pro-Event-Fehler toleriert; ein gebündelter Displayname-Lookup-POST bleibt. `get_last_messages()` sammelt alle geholten Events in `events_by_id` und übergibt sie. `get_unread_messages()` baut `known_events` aus der Sync-Timeline. |
| `analysis/mock_iserv.py` | **Additiv**: Matrix-Mock-Endpunkte (`sync`, `rooms/{id}/messages` mit Paginierung, `rooms/{id}/event/{id}`, `rooms/{id}/members`, `POST /iserv/messenger/authenticate`, `POST /iserv/messenger/api/lookup/account`), synthetische Raumhistorie mit 100 Replies + 1 Ghost-Reply, thread-sicherer `server.request_log`, optionale `latency_ms` (RTT-Simulation), Bearer-Auth für `/_matrix/*` (Web-Cookies haben `Path=/iserv`). Bestehende Imports/Verwendung unverändert. |
| `test_iserv_mcp_server.py` | 5 neue Tests (bestehende unverändert): known_events ohne Upstream-Request; nur fehlende Ziele werden geholt + Fehler toleriert; `get_last_messages` löst Replies aus geholten Seiten ohne `/event/`-GET; Ziele außerhalb der Seiten werden genau 1× nachgeladen; `get_unread_messages` löst aus der Sync-Timeline ohne GET. |
| `analysis/issue-18-live-check.py` | Wiederverwendbares Live-Check-Skript: Mock (`make_mock_server(0)`, random Port) + echter MCP-Server als Subprozess (random Port, `MCP_TLS_ENABLED=false`, Dummy-Creds), echte MCP-Tool-Calls via `streamablehttp_client` (`context`, `messages window_hours=0`, `unread_messages`), Request-Counts pro Call aus dem Mock-Log + Wall-Zeit via `time.perf_counter()`. `--server-dir base` materialisiert `9b2529e` per `git show` für Vorher/Nachher. |
| `analysis/issue-18-live-results-*.json` | Roh-Ergebnisse der 6 Messläufe (base/branch × 500/5000 Nachrichten × 0/150 ms RTT). |

Commits auf dem Branch: `3269dbd` (Implementierung + Plan), `f857811`
(Mock + Unit-Tests), `2289ee3` (Live-Check + Messungen), finaler Report-Commit.

## 3. Plan-Abweichungen + Root-Cause-Analysen

1. **Mock-Auth für Matrix-Endpunkte** (siehe Plan-Addendum §8): Erste
   Live-Check-Runde 6/16 PASS. RCA: Cookie-Check `_require_auth()`
   leitete `/_matrix/*` auf die Login-Seite um, weil die Session-Cookies
   `Path=/iserv` haben und nicht an `/_matrix/...` gesendet werden; reale
   Matrix-APIs nutzen den Bearer-Token. Korrektur: `_matrix_authorized()`
   (Bearer gegen `MOCK_ACCESS_TOKEN`) vor dem Cookie-Check. Danach 16/16.
2. **Ghost-Reply** in den synthetischen Mock-Daten ergänzt, damit der
   Fallback-Pfad (paralleler Einzel-GET, 404 toleriert, `reply_to` bleibt
   `{"event_id": ...}`) live sichtbar ist.
3. Sonst strikt nach Plan umgesetzt (lokale Auflösung + begrenzter Pool;
   `/context/{eventId}`-Variante nicht nötig, da lokale Auflösung O(1)
   erreicht).

## 4. Test-Ergebnisse

- `python -m pytest test_iserv_mcp_server.py -v` → **88 passed, 0 failed**
  (83 bestehende + 5 neue Tests) in 8,04 s.
- `python analysis/simulate_mcp_requests.py` (bestehender Live-Flow) →
  **21/21 checks passed** (Mock-Änderungen brechen nichts).
- Live MCP-Mock-Checks (`analysis/issue-18-live-check.py`, randomisierte
  Ports, MCP-Server als Subprozess, `streamablehttp_client`):
  - Branch: **16/16 PASS** (500er- und 5000er-Szenario, 0 ms und 150 ms).
  - Basis 9b2529e: 14/15 — der einzige FAIL ist das Akzeptanz-Check
    "unread ohne event-GET", das nur der Branch erfüllt (zeigt den Vorher-Zustand).

## 5. Live MCP-Mock-Abfragen + Roh-Ergebnisse (Auszug)

Pro Tool-Call: Wall-Zeit (Client, `perf_counter`) + Upstream-Requests aus
dem Mock-Request-Log (Kategorien: login_handshake=7, authenticate=1,
sync=1, displayname_lookup=3, messages_pages, reply_event_gets).

Szenario A — 500 Nachrichten / 100 Replies, latency 0 ms:

| Call | Basis 9b2529e | Branch |
|---|---|---|
| `messages(window_hours=0)` | event-GETs **101**, total **119**, wall 0,277 s | event-GETs **1**, total **19**, wall 0,104 s |
| `unread_messages` | event-GETs 1, total 12, wall 0,046 s | event-GETs **0**, total 11, wall 0,045 s |
| `context` | total 12, wall 0,051 s | total 11, wall 0,060 s |

Szenario B — 500 Nachrichten / 100 Replies, latency 150 ms (simulierte RTT):

| Call | Basis | Branch |
|---|---|---|
| `messages(window_hours=0)` | event-GETs **101**, total **119**, wall **18,293 s** | event-GETs **1**, total **19**, wall **2,970 s** |
| `unread_messages` | event-GETs 1, total 12, wall 1,877 s | event-GETs **0**, total 11, wall 1,723 s |

Szenario C — 5000 Nachrichten / 100 Replies, latency 150 ms (exakt das
Mess-Szenario des Issues):

| Call | Basis | Branch |
|---|---|---|
| `messages(window_hours=0)` | event-GETs **101**, total **164**, wall **25,475 s** | event-GETs **1**, total **64**, wall **9,943 s** |
| `unread_messages` | event-GETs 1, total 12, wall 1,874 s | event-GETs **0**, total 11, wall 1,705 s |

Das Basis-Ergebnis (164 Requests, ~25,5 s bei 150 ms RTT) reproduziert die
Issue-Messung (165 Requests, ~25 s) praktisch exakt.

Plausibilität (beide Läufe identisch): 1 Raum-Eintrag
(`!mockroom:mock` / "Mockraum"), alle 500/5000 Nachrichten, 101 Replies,
davon 100 voll aufgelöst (`reply_to` = `{event_id, sender (Displayname),
body, sent_at}`), 1 Ghost-Reply bleibt `{"event_id": "$ghost-event"}`;
`context.unread_count == 3`; keine Credentials/Tokens/Cookies in den
Ergebnissen (geprüft). Roh-JSONs: `analysis/issue-18-live-results-*.json`.

## 6. Timing-Tracking der Arbeitsphasen (time.perf_counter / ISO-Zeit)

| Phase | Zeitraum (UTC) | Dauer |
|---|---|---|
| Issue lesen, Worktree erkunden, Branch `perf/issue-18-bundle-reply-resolution` anlegen | 00:35:20 → ~00:36 | ~1 min |
| Analyse betroffener Dateien + Plan (`issue-18-plan.md`) + Implementierung Commit `3269dbd` | ~00:36 → 00:37:58 | ~2,5 min |
| Mock-Erweiterung (Matrix + Request-Log) + 5 Unit-Tests, Commit `f857811` | 00:37:58 → 00:42:33 | ~4,5 min |
| pytest (88/88 grün) + simulate_mcp_requests (21/21) | ~00:43 | <1 min |
| Fehler-Loop (RCA Mock-Auth) + Korrektur + Re-Run | ~00:43 → 00:45 | ~2 min |
| Live-Checks: branch 16/16, base, 5000er@150 ms, 500er@150 ms; Commit `2289ee3` | 00:45 → 00:49 | ~4 min |
| Report | 00:49 | — |

Fachliche Messung (vorher/nachher): siehe §5 — reply_event-GETs
**101 → 1** (O(R) → O(1)), Gesamt-Requests des 5000er-Calls **164 → 64**,
Wall-Zeit **25,475 s → 9,943 s** bei 150 ms RTT.

## 7. Akzeptanzkriterien (verbindlich) — Status

- [x] **Anzahl Upstream-Requests für R Antworten sinkt deutlich
      (Ziel O(1)–O(pages) statt O(R))**: 101 → 1 reply-event-GETs
      (Ghost-Event; bei allen auflösbaren Zielen 0) — gemessen im Mock-Log,
      Szenarien A–C. O(1) erreicht.
- [x] **Ausgabe abwärtskompatibel**: `reply_to`-Struktur mit `event_id`
      bleibt erhalten; voll aufgelöste Replies enthalten `event_id` +
      `sender`/`body`/`sent_at`; unlösbare bleiben `{"event_id": ...}`.
      Live-Vergleich base vs. branch: identische Ergebnisse (100/101
      aufgelöst). Unit-Tests assertieren die Struktur.
- [x] **Bestehende Tests grün**: pytest 88/88 (inkl. 5 neuer Tests),
      simulate_mcp_requests 21/21, live checks 16/16 (Branch).

## 8. Offene Punkte (bewusst out of scope, eigene Issues)

- Die verbleibenden 51 `messages_pages`-Requests des 5000er-Calls sind die
  sequenzielle Paginierung selbst → **Issue #23**.
- 7 Login-Handshake + 1 `authenticate` pro Tool-Call → **Issue #17**.
- 3 Displayname-Lookup-POSTs pro Call (kein Cache) → **Issue #22**.
- Der Thread-Pool (max. 8) teilt die `requests.Session` (urllib3-Pool ist
  thread-safe, Auth-Header wird pro Request gesetzt); nur GETs laufen im
  Pool, der Lookup-POST bleibt seriell.
- Mess-Artefakt `analysis/_base_9b2529e/` wird vom Live-Check on demand
  neu materialisiert und ist nicht committed.
