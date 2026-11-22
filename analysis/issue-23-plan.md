# Issue #23 — Plan: Nachrichten-Paginierung beschleunigen (100 Events/Request, seqenziell)

Branch: `perf/issue-23-faster-message-pagination` (Basis: `9b2529e`)
Worktree: `C:\Users\Josef.JOSEF\Code\iserv-mcp\.sessions\issue-23`

## 1. Problem

`get_last_messages()` in `iserv_messenger_rooms.py` (def at Zeile 499, Paginierungs-`while`-Schleife Zeile 522–569)
paginiert `GET /_matrix/client/v3/rooms/{roomId}/messages` **streng sequentiell** mit hart kodiertem
`"limit": 100` (Zeile 524). Bei `window_hours=0` (volle Historie) gilt:

- 1000 Nachrichten = 10 Requests (~6,9 s bei 150 ms RTT, laut Issue)
- 5000 Nachrichten = 50 Requests (~25 s bei 150 ms RTT)

Der Stopp am `since`-Lower-bound (Zeile 546–548, `reached_lower_bound`) funktioniert nur, wenn `since`
gesetzt ist (Default-Window 24 h) — dieses Verhalten ist gut und bleibt **unverändert**.

## 2. Analyse der Optionen aus dem Issue

| Option | Bewertung |
|---|---|
| Größeres `limit` pro Request | ✅ **Umgesetzt.** Direkte Reduktion der seriellen Requests: 5000 Events / 1000 = 5 Daten-Seiten statt 50. Sicher, auch wenn ein Server `limit` deckelt: Paginierung folgt weiterhin den `end`-Tokens, nur mit mehr Seiten. Zusätzlich: Fallback auf 100 bei HTTP 400 auf der ersten Seite (falls ein Server große `limit`-Werte ablehnt). |
| Unabhängige Seiten parallel laden (ThreadPoolExecutor) | ❌ **Begründet verworfen.** Bei `dir=b` ist jede Seite abhängig von der vorherigen: `from` der Seite N+1 ist der opake `end`-Token der Seite N (Matrix-Stream-Tokens sind nicht berechenbar). Echte Parallelpaginierung innerhalb eines Raums ist damit unmöglich; der frühe Stopp am `since`-Lower-bound erfordert außerdem die Verarbeitung in Reihenfolge (newest first). Parallelisierung *über Räume* hinweg ist Issue #19, nicht #23. |
| Hartes Maximum an Seiten/Events für `window_hours=0` | ❌ **Bewusst verworfen.** `window_hours=0` ist dokumentiert als "volle Historie" (`messages`-Tool-Docstring). Ein hartes Cap würde diese Semantik stillschweigend ändern. Die Schleife terminiert bereits zuverlässig über leeren Chunk / wiederholten Token (Zeile 563–567). |

**Entscheidung:** `MESSAGES_PAGE_LIMIT = 1000` (statt 100) + einmaliger 400-Fallback auf `LEGACY_MESSAGES_PAGE_LIMIT = 100` nur auf der ersten Seite. Die Schleife bleibt sequentiell (zwingend korrekt), die Zeitfilter-Semantik bleibt byte-identisch.

Erwartetes Ergebnis (Akzeptanzkriterium 1): Volle Historie eines 5000-Nachrichten-Raums =
**5 Daten-Requests (+1 terminierender Leer-Request) statt 50 (+1)** — deutlich weniger serielle Requests.

## 3. Betroffene Code-Stellen

- `iserv_messenger_rooms.py`
  - Zeile 16: neben `DEFAULT_MESSAGE_WINDOW_HOURS` neue Konstanten
    `MESSAGES_PAGE_LIMIT = 1000`, `LEGACY_MESSAGES_PAGE_LIMIT = 100`
  - Zeile 499–520: Docstring von `get_last_messages` ergänzen (Seitengröße)
  - Zeile 521–569: Paginierungs-Schleife — `params["limit"]` aus Konstante, `try/except requests.HTTPError`
    mit 400-Fallback auf der ersten Seite
- `test_iserv_mcp_server.py`: neue Unit-Tests (siehe §6)
- `analysis/mock_iserv.py`: **nur erweitert** (bestehendes Verhalten unverändert) um Matrix-Messenger-Endpunkte
  + Request-Log + optionaler künstlicher Delay, damit Live-Checks Request-Anzahlen messen können:
  - `POST /iserv/messenger/authenticate` → access_token/user_id/home_server
  - `GET /_matrix/client/v3/sync` → joined rooms (state: m.room.name + m.room.member; timeline; unread_notifications; account_data)
  - `GET /_matrix/client/v3/rooms/{roomId}/messages?dir=b&limit=N&from=tok` → Synapse-artige Paginierung über index-basierte Tokens `t{i}`, `start`/`end`, Request-Log inkl. `limit`
  - `GET /_matrix/client/v3/rooms/{roomId}/event/{eventId}`, `GET .../members`
  - `POST /iserv/messenger/api/lookup/account` → displayNames
  - `make_mock_server(port)` bleibt signatur-kompatibel; hängt `server.request_log = []` und `server.request_delay = 0.0` an
  - Fixtures: Raum `!big:mock` ("Großer Raum", 5000 Nachrichten über 30 Tage, neueste = jetzt, ohne Replies)
    und `!small:mock` ("Kleiner Raum", wenige frische Nachrichten, 1 unread, 1 Reply)
- `analysis/issue-23-live-check.py`: **neu** — wiederverwendbares Live-Check-Skript (Mock + MCP-Server-Subprozess
  + echte MCP-Tool-Calls über `streamablehttp_client`), mit `--code-dir` (für VORHER/NACHHER-Vergleich),
  Request-Log-Auswertung und Wall-Time-Messung
- `analysis/issue-23-plan.md`, `analysis/issue-23-report.md`: Doku
- `.gitignore`: `analysis/_base/` ergänzen (Snapshot des Base-Commits für den VORHER-Lauf)

## 4. Umsetzungsschritte

1. Branch anlegen (erledigt: `perf/issue-23-faster-message-pagination`).
2. Mock um Matrix-Endpunkte + Request-Log erweitern (bestehende Imports in Tests dürfen nicht brechen).
3. `iserv_messenger_rooms.py`: Konstanten + Paginierungs-Schleife anpassen (limit=1000, 400-Fallback, Docstring).
4. Unit-Tests ergänzen.
5. `python -m pytest test_iserv_mcp_server.py -v` → grün.
6. Live-Check: `analysis/_base/` mit `git show 9b2529e:...` (3 Server-Dateien) befüllen;
   `issue-23-live-check.py --code-dir analysis/_base --label BEFORE` und `--code-dir . --label AFTER` ausführen;
   Mock-Delay fix (z. B. 50 ms/Request), damit Wall-Time-Unterschiede sichtbar sind.
7. Report schreiben, committen.

## 5. Risiken

- **Server deckelt `limit` oder lehnt es ab:** gedeckelt → nur mehr Seiten, kein Fehler. Abgelehnt (400) → Fallback
  auf 100 auf erster Seite. Beides wird im Unit-Test bzw. Mock abgebildet.
- **Semantik-Drift bei since/until:** Schleifenlogik (`reached_lower_bound`, Exklusivität von `until`) wird
  nicht angetastet; bestehende Tests (`test_get_last_messages_*`) sichern das ab.
- **Nebenläufigkeit:** keine eingeführt → kein Thread-Safety-Risiko am `requests.Session`-Gebrauch.
- **Mock-Regression:** bestehende Tests importieren `CURRENT_EXERCISES`, `DETAILS`, `make_mock_server` etc. —
  nur additive Änderungen.

## 6. Testplan

a. Bestehende Suite: `python -m pytest test_iserv_mcp_server.py -v` — alle Tests grün.
b. Neue Unit-Tests in `test_iserv_mcp_server.py`:
   - `test_get_last_messages_uses_large_page_limit`: `matrix_get`-Fake zeichnet `params` auf →
     `limit == MESSAGES_PAGE_LIMIT` (1000), `dir == "b"`, `from` nur ab 2. Seite und == vorherigem `end`.
   - `test_get_last_messages_full_history_needs_few_requests`: 5000 Events in 5 Chunks à 1000 mit
     `end`-Tokens, `window_hours=0` → genau 5 Daten-Calls + 1 Leer-Call, 5000 Nachrichten, newest first.
   - `test_get_last_messages_http400_falls_back_to_legacy_limit`: erster Call mit limit=1000 wirft
     `requests.HTTPError` mit `response.status_code == 400` → Retry mit limit=100, Ergebnis korrekt.
c. Live MCP-Mock-Checks (`analysis/issue-23-live-check.py`, randomisierte Ports via `make_mock_server(0)`
   und `_free_port()`-Prinzip, MCP-Server als Subprozess mit `MCP_TLS_ENABLED=false`, Client über
   `mcp.client.streamable_http.streamablehttp_client`):
   - `list_rooms` → beide Räume mit Namen + room_ids
   - `messages {room_ids:[!big:mock], window_hours:0}` → 5000 Nachrichten, newest first;
     **/messages-Request-Anzahl im Mock-Log: AFTER = 6 (5 Daten + 1 leer), BEFORE = 51 (50 + 1)**
   - `messages {room_ids:[!big:mock]}` (Default 24 h) → alle `sent_at` innerhalb 24 h, frühes Stoppen
     (AFTER: 1 /messages-Request; Ergebnis-Menge identisch zu BEFORE)
   - `messages` mit `since`/`until` → Inklusivität von `since`, Exklusivität von `until` exakt
     (Event exakt auf `since` drin, Event exakt auf `until` draußen)
   - `unread_messages` + `context` → plausible unread-Ergebnisse, Displaynames aufgelöst, reply_to aufgelöst
   - keine Credentials/Tokens in den Tool-Ergebnissen
   - Request-Anzahlen + Wall-Zeiten pro Tool-Call VORHER vs. NACHHER aus dem Mock-Request-Log

## 7. Timing-Messung

- Arbeitsphasen (Analyse/Plan, Implementierung, Tests, Live-Checks, Report) mit `time.perf_counter()` /
  `date +%s.%N` in `analysis/_timing.log` protokolliert (Start/Ende je Phase) → Tabelle im Report.
- Fachliche Messung: pro Tool-Call **Anzahl Upstream-Requests** (Mock-`request_log`, gefiltert auf
  `/messages` bzw. gesamt) und **Wall-Zeit** (`time.perf_counter()` um den MCP-`call_tool`) —
  VORHER (Base `9b2529e` aus `analysis/_base/`) vs. NACHHER (Branch), jeweils gegen denselben Mock
  mit fixem künstlichem Delay (Default 50 ms/Request ≈ simulierte RTT), randomisierte Ports.

## 8. Fehler-Loop-Protokoll (wird bei jedem Fehlschlag ergänzt)

### Loop 1 — Live-Check: `reply_to` wurde nicht aufgelöst (27/28 PASS)
- **Symptom:** `messages` auf `!small:mock`: `reply_to` blieb `{"event_id": "$small0"}` statt der
  aufgelösten Referenz-Nachricht.
- **Root Cause:** Mock-Bug, nicht Produktivcode — `resolve_replies()` kodiert room_id/event_id mit
  `quote(..., safe='')` (`%21small%3Amock`, `%24small0`); der Mock matchte die rohen Pfad-Segmente
  und lieferte 404 → `resolve_replies` fängt `RequestException` und lässt `reply_to` unaufgelöst.
- **Korrektur:** Mock dekodiert die Segmente jetzt mit `urllib.parse.unquote` in
  `/messages`, `/event/{id}` und `/members`. Produktivcode unverändert.
