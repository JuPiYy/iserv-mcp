# Issue #18 — Plan: Reply-Auflösung in `resolve_replies()` bündeln

Branch: `perf/issue-18-bundle-reply-resolution` (Basis: Commit `9b2529e`)
Worktree: `C:\Users\Josef.JOSEF\Code\iserv-mcp\.sessions\issue-18`
Erstellt: 2026-11-22T00:35Z

## 1. Problem (aus dem Issue)

`resolve_replies()` in `iserv_messenger_rooms.py` (Zeilen 432–471) macht für **jedes**
`reply_to`-Event einen eigenen **sequentiellen**
`GET /_matrix/client/v3/rooms/{roomId}/event/{eventId}` und danach einen
Displayname-Lookup. In einem Raum mit R Antworten sind das R serielle Requests.

Gemessen (Mock, lt. Issue): `messages` mit `window_hours=0` auf einem Raum mit
5000 Nachrichten und 100 Antworten = 165 Requests gesamt, davon 100
reply-event-GETs; hochgerechnet auf 150 ms RTT ~25 s für einen einzigen Tool-Call.

### Betroffene Code-Stellen

| Datei | Zeilen (Basis 9b2529e) | Bedeutung |
|---|---|---|
| `iserv_messenger_rooms.py` | `resolve_replies()` 432–471 | 1 sequentieller GET pro reply-Event (Zeilen 443–457) + 1 Lookup-POST (459) |
| `iserv_messenger_rooms.py` | `get_last_messages()` 499–587 | paginiert `/rooms/{id}/messages`; ruft `resolve_replies(...)` Zeile 574–580 auf; alle Events des Fensters werden bereits geholt, aber nicht für die Reply-Auflösung wiederverwendet |
| `iserv_messenger_rooms.py` | `get_unread_messages()` 589–701 | Sync-Timeline (limit 1000) pro Raum; ruft `resolve_replies(...)` Zeile 685 auf |
| `iserv_mcp_server.py` | `messages()` / `unread_messages()` / `context()` | Tool-Einstiegspunkte, rufen die obigen Funktionen |

## 2. Lösungsansatz

Zwei sich ergänzende Maßnahmen (aus den Vorschlägen des Issues kombiniert):

1. **Lokale Auflösung aus bereits geholten Events (O(1) Requests im Regelfall):**
   - `get_last_messages()` baut während der Paginierung eine Map
     `event_id -> raw event` **aller** geholten Events des Fensters
     (`events_by_id`) und übergibt sie `resolve_replies()` als neues optionales
     Argument `known_events`.
   - `get_unread_messages()` baut dieselbe Map aus den Timeline-Events des
     Sync je Raum und übergibt sie ebenfalls.
   - `resolve_replies()` löst alle `reply_to`-ziele, die in `known_events`
     vorhanden sind, **ohne jeglichen Request** auf.
   - Im Szenario des Issues (`window_hours=0`, volle Historie wird paginiert)
     liegen sämtliche Reply-Ziele in den geholten Seiten → **0 statt R GETs**.
     Auch im Default-Fenster (24 h) liegen Reply-Ziele ganz überwiegend im
     geholten Fenster.

2. **Paralleles Nachladen der übrigen Ziele (begrenzter Thread-Pool):**
   - Reply-Ziele, die NICHT lokal vorhanden sind (z. B. Antwort auf eine
     Nachricht außerhalb des Zeitfensters), werden nicht mehr sequentiell,
     sondern mit `concurrent.futures.ThreadPoolExecutor`
     (`max_workers = min(8, len(missing))`) parallel per
     `GET /rooms/{id}/event/{eventId}` geholt.
   - Fehler pro Event bleiben lokal (`try/except requests.RequestException`
     je Event → Event wird übersprungen, `reply_to` bleibt
     `{"event_id": ...}`), genau wie bisher.
   - Der Displayname-Lookup bleibt ein einzelner gebündelter POST für alle
     Sender der gelösten Events (wie bisher Zeile 459).

### Ausgabe-Kompatibilität

- `reply_to` bleibt zunächst `{"event_id": ...}` und wird, wenn das Event
  aufgelöst werden kann, durch `message_from_event(event, display_names,
  include_event_id=True)` ersetzt — exakt wie bisher (gleiche Felder:
  `sender`, `body`, `sent_at`, `event_id`, optional `media`/`reply_to`).
- Konnte das Event nicht geholt werden, bleibt `reply_to == {"event_id": ...}`
  (bisheriges Verhalten bei RequestException).
- Signatur von `resolve_replies()` bleibt abwärtskompatibel
  (`known_events` ist optionales Keyword-Argument mit Default `None`);
  bestehende Tests patchen `resolve_replies` mit `lambda *a, **k: None`.

## 3. Konkrete Umsetzungsschritte

1. `iserv_messenger_rooms.py`:
   - Import `ThreadPoolExecutor` oben ergänzen; Konstante
     `REPLY_FETCH_MAX_WORKERS = 8`.
   - `resolve_replies(..., known_events: dict[str, dict] | None = None)`:
     Reply-IDs sammeln; lokal vorhandene aus `known_events` übernehmen;
     fehlende via ThreadPoolExecutor parallel holen; dann wie bisher einen
     Lookup-POST und die Ersetzung der `reply_to`-Struktur.
   - `get_last_messages()`: `events_by_id` während der Paginierung füllen
     (alle Events der geholten Chunks, nicht nur Message-Events) und an
     `resolve_replies(..., known_events=events_by_id)` übergeben.
   - `get_unread_messages()`: `events_by_id` aus den Timeline-Events des Raums
     bauen und an `resolve_replies(..., known_events=events_by_id)` übergeben.
2. `analysis/mock_iserv.py` (rein **additiv**, bestehende Importe
   `make_mock_server`, `CURRENT_EXERCISES`, `DETAILS`, `PAST_EXERCISES`,
   `TAGS`, `detail_page_html`, `list_page_html` bleiben unverändert):
   - Request-Log auf der Server-Instanz (`server.request_log`, thread-safe
     via Lock) — jeder Request wird als `{"method", "path", "query"}`
     protokolliert.
   - Synthetische Matrix-Daten (Raum `!mockroom:mock` mit N Nachrichten, davon
     R Antworten auf frühere Nachrichten im selben Raum) + Endpunkte:
     `POST /iserv/messenger/authenticate`,
     `GET /_matrix/client/v3/sync`,
     `GET /_matrix/client/v3/rooms/{id}/messages` (Paginierung dir=b, limit),
     `GET /_matrix/client/v3/rooms/{id}/event/{eventId}`,
     `GET /_matrix/client/v3/rooms/{id}/members`,
     `POST /iserv/messenger/api/lookup/account`.
   - Optionale künstliche Latenz pro Request (für RTT-Simulation, z. B. 150 ms).
3. Neue Unit-Tests in `test_iserv_mcp_server.py` (bestehende bleiben unverändert):
   - `resolve_replies` löst Reply-Ziele aus `known_events` **ohne** `matrix_get`-Aufruf.
   - Fehlende Reply-Ziele werden per `/event/`-GET nachgeladen (parallel, count == #missing);
     ein 404/Fehler pro Event bricht die übrigen nicht ab.
   - `get_last_messages` mit Reply im selben Chunk: kein `/event/`-Request
     (Zähler über `fake_matrix_get`), `reply_to` ist voll aufgelöst.
   - Ausgabeform von `reply_to` unverändert (`event_id` enthalten).
4. `analysis/issue-18-live-check.py` (wiederverwendbares Live-Check-Skript):
   - Startet `make_mock_server(0)` (random Port) und den echten MCP-Server als
     Subprozess (`ISERV_URL` auf Mock, `MCP_PORT` random, `MCP_TLS_ENABLED=false`,
     Dummy-Creds via Env), wartet bis `/mcp` antwortet.
   - Führt echte MCP-Tool-Calls über `streamablehttp_client` aus:
     `messages` (`window_hours=0`) auf dem Mock-Raum, `unread_messages`, `context`.
   - Liest den Mock-Request-Log, zählt Requests pro Pfad-Muster (insb.
     `/rooms/.../event/...`-GETs), misst Wall-Zeit pro Tool-Call
     (`time.perf_counter()`), prüft Plausibilität der Ergebnisse
     (reply_to voll aufgelöst mit `event_id`, Sender-Displayname, Body).
   - `--server-dir base` materialisiert Basis-Code (`git show 9b2529e:...`)
     nach `analysis/_base_9b2529e/`, um Vorher/Nachher zu vergleichen.
5. Vergleichsmessung Vorher (9b2529e) vs. Nachher (Branch) mit identischem Mock
   (gleiche Daten, gleiche Latenz): Request-Counts + Wall-Zeiten pro Tool-Call.

## 4. Risiken & Gegenmaßnahmen

- **Thread-Safety von `requests.Session`:** `matrix_get` hängt den
  Bearer-Header pro Request an (keine Session-Mutation); urllib3-Pool ist
  thread-safe. Gegenmaßnahme: begrenzter Pool (8), nur GETs, pro-Event
  try/except. Displayname-Lookup bleibt außerhalb des Pools (einzeln).
- **Veränderte Request-Reihenfolge:** Tests patchen `matrix_get` mit
  sequentiellen `chunks[index]` — die Paginierung bleibt sequentiell, nur die
  Reply-Event-GETs laufen parallel; bestehende Tests patchen `resolve_replies`
  ohnehin auf `None`, neue Tests zählen Calls explizit.
- **Mock-Erweiterung bricht bestehende Tests:** nur additive Routen + Log;
  bestehende Imports unverändert; homework-E2E testet weiterhin nur Web-Routen.
- **Semantik von `reply_to` bei nicht auflösbarem Event:** bleibt
  `{"event_id": ...}` — identisch zum bisherigen Verhalten.
- **Hinweis `window_hours=0` + riesige Räume:** Paginierung selbst ist nicht
  Teil dieses Issues (Issue #23); hier wird nur die Reply-Auflösung gebündelt.

## 5. Testplan

- a) `python -m pytest test_iserv_mcp_server.py -v` — alle Tests grün
  (bestehende + neue).
- b) Live-MCP-Mock-Checks: `python analysis/issue-18-live-check.py`
  (Branch) und `python analysis/issue-18-live-check.py --server-dir base`
  (Basis 9b2529e), jeweils randomisierte Ports:
  - `messages` mit `window_hours=0`: Ergebnis plausibel (alle Nachrichten,
    Replies mit aufgelöstem `reply_to` inkl. `event_id`), Anzahl
    `/rooms/{id}/event/{eventId}`-GETs im Mock-Log: **vorher = R, nachher = 0**
    (bzw. nur für außerhalb des Fensters liegende Ziele > 0, parallel).
  - `unread_messages`: plausibel, Reply-Auflösung ohne Event-GETs.
  - `context`: `unread_count` korrekt.
  - Akzeptanz: Request-Anzahl für R Antworten sinkt von O(R) auf O(1)
    (0 Event-GETs im Standard-Szenario); Ausgabe abwärtskompatibel; Tests grün.

## 6. Timing-Messung (fachlich)

- Pro Tool-Call: Wall-Zeit via `time.perf_counter()` im Live-Check + Anzahl
  Upstream-Requests aus dem Mock-Request-Log, gruppiert nach Pfad-Muster.
- Vorher/Nachher: identischer Mock (gleiche Raumgröße N=500, R=100 Replies,
  gleiche künstliche Latenz, z. B. 0 ms und 150 ms), Basis-Code vs. Branch.
- Phasen-Tracking der gesamten Arbeit (Analyse/Plan, Implementierung, Tests,
  Mock-Checks) mit `time.perf_counter()` bzw. ISO-Zeitstempeln im Report.

## 7. Akzeptanzkriterien (aus dem Issue, verbindlich)

- [ ] Anzahl Upstream-Requests für R Antworten sinkt deutlich
      (Ziel O(1)–O(pages) statt O(R)) — gemessen: 0 Event-GETs im
      Standard-Szenario (Reply-Ziele liegen in den geholten Seiten).
- [ ] Ausgabe abwärtskompatibel: `reply_to`-Struktur mit `event_id` bleibt
      erhalten (voll aufgelöst wenn möglich, sonst `{"event_id": ...}`).
- [ ] Bestehende Tests grün.

## 8. Addendum nach Umsetzung: Fehler-Loop + Root-Cause-Analyse

**Fehler:** Erster Live-Check-Lauf (`issue-18-live-check.py`) lieferte 6/16
PASS — `context`/`unread_messages` endeten mit `invalid_iserv_url`,
`messages` mit `invalid_room` ("Expecting value: line 1 column 1"), der
Mock-Log zeigte nach dem Sync einen Redirect auf `/iserv/auth/login`.

**Root Cause:** Die Matrix-Routen des Mocks lagen hinter `_require_auth()`
(Cookie-Check). Die Web-Session-Cookies (`IServSession`/`IServSAT`/...)
haben `Path=/iserv` und werden von `requests` NICHT an `/_matrix/...`
gesendet — reale Matrix-Endpunkte authentifizieren über den
`Authorization: Bearer <access_token>`-Header, nicht über Cookies.
`_require_auth()` leitete daher jeden `/_matrix/*`-GET auf die Login-Seite
um (HTML statt JSON → `response.json()` → ValueError).

**Korrektur (Plan-Abweichung):** Matrix-Routen in `mock_iserv.py` VOR den
Cookie-Check verschoben und mit eigener Bearer-Prüfung
(`_matrix_authorized()` gegen `MOCK_ACCESS_TOKEN`) versehen; Web-Routen
(`/iserv/...`, inkl. `lookup/account`) bleiben cookie-basiert. Zusätzlich
einen "Ghost"-Reply (Ziel `$ghost-event` existiert nirgends) in die
synthetischen Daten aufgenommen, um den Fetch-Fallback-Pfad (1 paralleler
GET, 404 toleriert) live zu prüfen.

**Ergebnis nach Korrektur:** Branch 16/16 PASS, Basis 14/15 (der eine FAIL
ist genau das Akzeptanz-Check, das nur der Branch erfüllt), pytest 88/88.
