# Issue #23 — Abschlussbericht: Nachrichten-Paginierung beschleunigen

Branch: `perf/issue-23-faster-message-pagination` (Basis `9b2529e`)
Worktree: `C:\Users\Josef.JOSEF\Code\iserv-mcp\.sessions\issue-23`
Plan: `analysis/issue-23-plan.md` · Live-Check: `analysis/issue-23-live-check.py`

## 1. Zusammenfassung

`get_last_messages()` (`iserv_messenger_rooms.py`) paginierte
`/_matrix/client/v3/rooms/{id}/messages` sequentiell mit hart kodiertem `limit=100`.
Bei `window_hours=0` (volle Historie) kostete ein 5000-Nachrichten-Raum **50 serielle
Daten-Requests** (51 inkl. terminierender Leer-Seite).

**Fix:** Paginierung mit `MESSAGES_PAGE_LIMIT = 1000` Events pro Request
(plus einmaligem Fallback auf `LEGACY_MESSAGES_PAGE_LIMIT = 100`, falls ein Server
`limit=1000` mit HTTP 400 ablehnt — nur auf der ersten Seite). Die Schleife bleibt
sequentiell, weil der `from`-Token der Seite N+1 der opake `end`-Token der Seite N ist
(echte Parallelpaginierung ist damit unmöglich; siehe Plan §2).

**Ergebnis (Live-Mock, 150 ms simulierte RTT):**
Volle Historie 5000 Nachrichten: **51 → 6 `/messages`-Requests** (50 → 5 Daten-Seiten,
10× weniger serielle Requests), Wall-Zeit des Tool-Calls **9,68 s → 2,71 s**.
Default-Window (24 h) und since/until-Semantik sind **bit-identisch** zu vorher
(167 bzw. 1000 Nachrichten, `since` inklusiv, `until` exklusiv — in beiden Läufen
verifiziert). Alle **87 pytest-Tests grün** (83 bestehend + 4 neue), Live-Check
**28/28 PASS**.

## 2. Plan-Abweichungen + Root-Cause-Analysen der Fehler-Loops

Abweichungen vom Plan: keine inhaltlichen. Der Mock wurde zusätzlich um
URL-Dekodierung (`unquote`) der Pfad-Segmente ergänzt (siehe Loop 1).

### Fehler-Loop 1 — Live-Check 27/28: `reply_to` nicht aufgelöst
- **Symptom:** `messages` auf `!small:mock` lieferte `reply_to == {"event_id": "$small0"}`
  statt der aufgelösten Referenz.
- **Root Cause:** Mock-Bug — `resolve_replies()` kodiert room/event-IDs mit
  `quote(..., safe='')`; der Mock matchte rohe Segmente → 404 → `resolve_replies`
  fängt `RequestException` und lässt `reply_to` unaufgelöst. **Produkt code korrekt.**
- **Korrektur:** Mock dekodiert Segmente in `/messages`, `/event/{id}`, `/members` mit
  `urllib.parse.unquote`. Danach 28/28 PASS. Im Plan §8 protokolliert.

### BEFORE-Lauf: 27/28 "FAIL"
Der BEFORE-Lauf (Base `9b2529e` aus `analysis/_base/`) "failt" genau einen Check —
nämlich den Issue-#23-Akzeptanz-Check selbst (50 Daten-Seiten bei limit=100). Das ist
kein Fehler, sondern die reproduzierte Ausgangslage; alle Plausibilitäts-Checks
(Ergebnisse, Semantik, keine Credential-Leaks) bestanden auch im BEFORE-Lauf.

## 3. Geänderte Dateien

| Datei | Änderung |
|---|---|
| `iserv_messenger_rooms.py` | +`MESSAGES_PAGE_LIMIT = 1000`, +`LEGACY_MESSAGES_PAGE_LIMIT = 100`; `get_last_messages()` nutzt `page_limit` statt `100` und fängt `requests.HTTPError` mit `status_code == 400` **nur auf der ersten Seite** ab (einmaliger Retry mit 100, danach `raise`). Docstring ergänzt. Schleifenlogik (since/until, `reached_lower_bound`, Token-Chain) unverändert. |
| `test_iserv_mcp_server.py` | +4 Tests: `..._uses_large_page_limit`, `..._full_history_needs_few_requests` (5000 Events → 5 Daten-Calls + 1 Leer-Call, Token-Chain geprüft), `..._http400_on_large_limit_falls_back_once`, `..._reraises_non_400_and_late_page_errors`. |
| `analysis/mock_iserv.py` | Nur **additiv**: Matrix-Endpunkte (`/iserv/messenger/authenticate`, `/_matrix/client/v3/sync`, `/rooms/{id}/messages` mit index-basierten Tokens `t{i}`, `/event/{id}`, `/members`, `lookup/account`), Fixtures (`!big:mock` 5000 Msgs/30 Tage, `!small:mock` 3 Msgs + Reply + 2 unread), `server.request_log`, `server.request_delay`, URL-Dekodierung. Bestehende Imports/Signaturen unverändert (`simulate_mcp_requests.py` weiterhin 21/21). |
| `analysis/issue-23-live-check.py` | Neu: wiederverwendbarer Live-Check (Mock + MCP-Subprozess auf randomisierten Ports + echte MCP-Tool-Calls via `streamablehttp_client`), `--code-dir` für BEFORE/AFTER, Request-Log-Auswertung + Wall-Time, JSON-Summary. |
| `analysis/issue-23-plan.md` | Plan inkl. Fehler-Loop-Protokoll (§8). |
| `.gitignore` | +`analysis/_base/` (Base-Snapshot für VORHER-Lauf, nicht committet). |
| `analysis/_smoke_mock.py` | kleiner Smoke-Test für den erweiterten Mock. |

## 4. pytest-Ergebnis

`python -m pytest test_iserv_mcp_server.py -v` → **87 passed, 2 warnings in ~7 s**
(83 bestehende + 4 neue Tests; die 2 Warnings sind die vorbestehenden
`streamable_http_client`-Deprecation-Hinweise der E2E-Tests).
`python analysis/simulate_mcp_requests.py` → **21/21 checks passed** (unverändert grün
mit erweitertem Mock).

## 5. Live MCP-Mock-Abfragen + Roh-Ergebnisse

Setup je Lauf: `make_mock_server(0)` (Zufallsport) mit `request_delay` = simulierte
RTT, MCP-Server als Subprozess (`ISERV_URL` → Mock, `MCP_PORT` Zufallsport,
`MCP_TLS_ENABLED=false`, Bearer-Token), Client via
`mcp.client.streamable_http.streamablehttp_client`. BEFORE = Base `9b2529e`
(`analysis/_base/`), AFTER = Branch. Roh-JSONs: `analysis/issue-23-live-*.json`.

### 150 ms RTT (wie im Issue gemessen)

| Tool-Call | BEFORE: /messages-Req (limits) | BEFORE Wall | AFTER: /messages-Req (limits) | AFTER Wall | Ergebnis identisch? |
|---|---|---|---|---|---|
| `list_rooms {}` | 0 | 1,563 s | 0 | 1,557 s | ja (2 Räume, Namen) |
| `messages {[!big:mock], window_hours:0}` | **51** (100×51) | **9,680 s** | **6** (1000×6) | **2,710 s** | ja: 5000 Msgs, newest first, Displaynames aufgelöst |
| `messages {[!big:mock]}` (Default 24 h) | 2 | 2,032 s | 1 | 1,890 s | ja: **167** Msgs, alle innerhalb 24 h (early stop) |
| `messages {[!big:mock], since, until}` | 41 | 8,085 s | 5 | 2,545 s | ja: **1000** Msgs; `since` inklusiv (Event exakt auf `since` drin), `until` exklusiv (Event exakt auf `until` draußen) |
| `messages {[!small:mock]}` | 2 | 2,319 s | 2 | 2,319 s | ja: 3 Msgs; `reply_to` voll aufgelöst (`event_id`/`body`/`sender` der Referenz), referenzierte Msg trägt `event_id` |
| `unread_messages {}` | 0 | 1,861 s | 0 | 1,868 s | ja: 1 Raum, 2 unread |
| `context {}` | 0 | 1,879 s | 0 | 1,879 s | ja: `unread_available=true`, `unread_count=2` + Clock-Felder |
| `homework {limit:2}` | 0 | 1,403 s | 0 | 1,423 s | ja: 2 Einträge, plausibel |

Gesamt-Upstream-Requests beim Volle-Historie-Call: **62 → 17** (davon /messages 51 → 6;
der Rest ist der fixe Login-Handshake + sync + Lookup — Issue #17/#19/#22, hier
unverändert). Checks: BEFORE 27/28 (nur Akzeptanz-Check failt, erwartungsgemäß),
AFTER **28/28 PASS**, inkl. "keine Token/Cookie/Passwort-Lecks in Tool-Ergebnissen".

### 50 ms RTT (zweite Messung, gleiche Tendenz)
Volle Historie: 51 /messages, 3,452 s (BEFORE) → 6 /messages, 1,056 s (AFTER).
since/until-Fenster: 41 /messages, 2,862 s → 5 /messages, 0,948 s.

## 6. Timing-Tabelle

### Arbeitsphasen (time.perf_counter()/`date +%s.%N`, Rohdaten in `analysis/_timing.log`)

| Phase | Dauer |
|---|---|
| Verstehen (Issue, Dateien, Mock, Tests lesen) | 13,7 s |
| Plan + Implementierung (Plan-Datei, Mock-Erweiterung, Code, Unit-Tests) | 340,5 s |
| Testläufe (pytest ×2, Commit) | 50,5 s |
| Live-Checks (Skript + 4 Läufe à ~50–150 ms Delay) | 250,4 s |
| Report + Commit | < 60 s |
| **Gesamt** | **≈ 11 min** |

### Fachliche Messung (vorher vs. nachher, Mock-Request-Log + Wall-Zeit)

| Kennzahl (pro Tool-Call) | VORHER (9b2529e) | NACHHER (Branch) | Faktor |
|---|---|---|---|
| Serielle /messages-Daten-Seiten, 5000 Msgs, `window_hours=0` | 50 (+1 leer) | **5 (+1 leer)** | **10×** |
| /messages-Requests gesamt (Volle Historie) | 51 | 6 | 8,5× |
| Upstream-Requests gesamt (Volle Historie, 150 ms RTT) | 62 | 17 | 3,6× |
| Wall-Zeit Volle Historie (5000 Msgs, 150 ms RTT) | 9,680 s | 2,710 s | 3,6× |
| /messages-Requests since/until-Fenster (1000 Msgs) | 41 | 5 | 8,2× |
| Wall-Zeit since/until (150 ms RTT) | 8,085 s | 2,545 s | 3,2× |
| /messages-Requests Default-Window 24 h | 2 | 1 | — (Ergebnis identisch: 167 Msgs) |
| page `limit` | 100 | 1000 | 10× |

## 7. Akzeptanzkriterien — Erfüllungsstatus

1. ✅ **"Volle Historie eines 5000-Nachrichten-Raums benötigt deutlich weniger serielle
   Requests als 50"** — 5 Daten-Seiten (6 inkl. terminierender Leer-Seite) statt 50;
   im Mock-Log verifiziert (limits=1000, count=6 vs. limits=100, count=51).
2. ✅ **"Default-Window-Verhalten (24 h, Stopp am Lower bound) unverändert;
   Zeitfilter-Semantik (since/until inkl. Exklusivität) bleibt exakt"** —
   Default-Window liefert in beiden Läufen dieselben 167 Nachrichten mit frühem
   Stopp (1 statt 2 Seiten); since/until liefert in beiden Läufen dieselben 1000
   Nachrichten, `since` inklusiv / `until` exklusiv (Rand-Events explizit geprüft);
   bestehende Tests `test_get_last_messages_*` unverändert grün.
3. ✅ **"Tests grün"** — 87/87 pytest, 21/21 simulate_mcp_requests, Live-Check 28/28.

## 8. Offene Punkte / Ausblick (nicht Teil von #23)

- Die verbleibende Wall-Zeit pro Tool-Call wird dominiert vom **fixen Login-Handshake
  (8 Requests)** und einem **sync pro Raum** (`find_room_by_id`) — das sind die
  Issues #17 (Session-Cache) und #19 (ein sync für alle Räume).
- Reply-Auflösung (1 GET pro Antwort) und Displayname-Lookups sind Issues #18/#22.
- Parallele Seiten innerhalb eines Raums sind prinzipiell unmöglich (opake,
  verkettete `from`/`end`-Tokens) — im Plan §2 begründet. Ein hartes Seiten-Cap für
  `window_hours=0` wurde bewusst nicht eingeführt, damit "volle Historie" exakt
  erhalten bleibt.
- Gegen den echten Schulserver sollte einmalig geprüft werden, ob iServ/Synapse
  `limit=1000` annimmt (deckelt es, bleibt die Paginierung korrekt, nur mit mehr
  Seiten; lehnt es mit 400 ab, greift der eingebaute Fallback auf 100).
