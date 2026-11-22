# Issue #24 — Plan: Timeouts senken + Retry mit Backoff für iServ-Requests

Branch: `perf/issue-24-timeouts-retry-backoff` (Basis: `9b2529e`)
Worktree: `C:\Users\Josef.JOSEF\Code\iserv-mcp\.sessions\issue-24`

## 1. Problem (aus dem Issue)

Alle Upstream-Requests sind streng sequentiell mit hohen Timeouts:

- `iserv_messenger_rooms.py:92,97,103,111,130` — Login-Handshake: `timeout=20` (5 Requests)
- `iserv_messenger_rooms.py:159` — `matrix_get`: `timeout=30`
- `iserv_messenger_rooms.py:177` — `resolve_display_names`: `timeout=30`
- `iserv_homework.py:442,451,462,465` — Exercise-List/Detail: `timeout=30`
- `iserv_mcp_server.py:303` — Media-Download: `timeout=60`

Hängt der Schulserver, blockiert ein einzelner Tool-Call potenziell minutenlang
(Setup bis 8x20 s + 30 s je Matrix-Request), bevor ein Fehler zurückkommt.
Es gibt keine Retries bei transienten Fehlern.

Akzeptanzkriterien (verbindlich):
1. Ein hängender Upstream-Request führt nach **definierter Maximalzeit** zu
   `upstream_error` statt minutenlangem Blockieren.
2. Transiente 5xx werden automatisch wiederholt (im Mock mit kurzzeitigem 500 testbar).
3. Verhalten bei echten Fehlern (401, invalid_tag etc.) unverändert; Tests grün.

## 2. Betroffene Code-Stellen (Datei:Zeile, Stand 9b2529e)

| Stelle | Aktuell | Änderung |
|---|---|---|
| `iserv_messenger_rooms.py:92,97,103,111` | `session.get/post(..., timeout=20)` in `login` | `iserv_http.get/post` (Default-Timeout-Tuple) |
| `iserv_messenger_rooms.py:130` | `authenticate_messenger` POST `timeout=20` | `iserv_http.post` |
| `iserv_messenger_rooms.py:159` | `matrix_get` GET `timeout=30` | `iserv_http.get` |
| `iserv_messenger_rooms.py:177` | `resolve_display_names` POST `timeout=30` | `iserv_http.post` |
| `iserv_messenger_rooms.py:236-247` (`named_rooms`) | Member-Fetches sequentiell je Raum | `run_parallel` (begrenzter Thread-Pool) |
| `iserv_messenger_rooms.py:441-470` (`resolve_replies`) | Reply-Events sequentiell | `run_parallel` |
| `iserv_messenger_rooms.py:585-680` (`get_unread_messages`) | Raum-Verarbeitung sequentiell | `run_parallel` über Räume |
| `iserv_homework.py:442-470` | `fetch_exercise_list`/`fetch_exercise_detail` `timeout=30` | `iserv_http.get` (Default `None` -> Tuple) |
| `iserv_homework.py:517-528` | Detailseiten sequentiell bei `include_details` | `run_parallel` |
| `iserv_mcp_server.py:303` | Media-Download `timeout=60, stream=True` | `iserv_http.get` mit Media-Timeout `(connect, 30)` |
| `iserv_mcp_server.py:~600` (`messages`-Tool) | pro room_id sequentiell (`find_room_by_id` + `get_last_messages`) | `run_parallel` über room_ids, Ergebnis-Reihenfolge bleibt room_ids |

## 3. Neues Modul `iserv_http.py`

- Konstanten (je Umgebungsvariable überschreibbar, zur Laufzeit via Modul-Attribut patchbar):
  - `CONNECT_TIMEOUT = 5.0` (`ISERV_CONNECT_TIMEOUT`)
  - `READ_TIMEOUT = 15.0` (`ISERV_READ_TIMEOUT`)
  - `DEFAULT_TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)`
  - `RETRY_ATTEMPTS = 3` (1 + 2 Retries; `ISERV_RETRY_ATTEMPTS`)
  - `RETRY_BACKOFF_BASE = 0.5` s, exponentiell: 0.5, 1.0 (`ISERV_RETRY_BACKOFF_BASE`)
  - `MAX_REQUEST_SECONDS = 30.0` — harte Deadline pro logischem Request über alle
    Attempts (definierte Maximalzeit; `ISERV_MAX_REQUEST_SECONDS`)
  - `MAX_WORKERS = 4` (`ISERV_MAX_WORKERS`)
- `request_with_retry(session, method, url, *, timeout=None, ...)`:
  - GET/POST werden über `session.get`/`session.post` ausgeführt (Fake-Sessions
    in bestehenden Tests implementieren nur diese beiden Methoden).
  - Default-Timeout `(connect, read)` als Tuple, wenn keins übergeben.
  - Retry bei `requests.ConnectionError`, `requests.Timeout` und bei
    Response-Status 5xx — **nicht** bei 4xx (die landen unverändert in
    `raise_for_status` des Callers -> unverändertes Fehlerverhalten).
  - Pro Attempt wird das Timeout auf die verbleibende Deadline geschrumpft
    (`_shrink_timeout`), damit `attempts x (connect+read)` nie ungebremst
    eskaliert: maximale Blockierzeit pro Request ~ `MAX_REQUEST_SECONDS + Backoffs`.
  - Sleep/Deadline sind injizierbar (`_sleep`, `_now`) für schnelle Unit-Tests.
  - Responses ohne `status_code`-Attribut (Fakes) gelten als erfolgreich —
    bestehende Tests bleiben unverändert gültig.
- `get(session, url, **kwargs)` / `post(session, url, **kwargs)` — Dünne Wrapper.
- `run_parallel(func, items, *, max_workers=None)` — `ThreadPoolExecutor`
  mit `min(MAX_WORKERS, len(items))` Workern; `pool.map` erhält die Reihenfolge.

## 4. Umsetzungsschritte

1. `iserv_http.py` neu anlegen.
2. `iserv_messenger_rooms.py`: alle `session.get/post(..., timeout=...)` durch
   `iserv_http.get/post` ersetzen; `named_rooms`, `resolve_replies`,
   `get_unread_messages` parallelisieren.
3. `iserv_homework.py`: `fetch_exercise_list`/`fetch_exercise_detail` auf
   `iserv_http.get` umstellen (`timeout`-Parameter bleibt, Default `None` =
   Default-Tuple); Detail-Fetches in `get_homework` parallelisieren.
4. `iserv_mcp_server.py`: `_download_media_content` auf `iserv_http.get`
   (Media-Read-Timeout 30 s, stream=True bleibt); `messages`-Tool parallelisiert
   pro room_id (pro-Raum-Fehler bleiben `invalid_room`-Eintrag).
5. `analysis/mock_iserv.py` **erweitern** (bestehende Exporte/Verhalten bleiben
   erhalten): Matrix-Endpunkte (`POST /iserv/messenger/authenticate`,
   `GET /_matrix/client/v3/sync`, `/rooms/{id}/messages`, `/rooms/{id}/event/{id}`,
   `POST /iserv/messenger/api/lookup/account`, `GET /_matrix/media/v3/download/...`),
   Request-Log (`server.request_log`), optionale künstliche Latenz
   (`server.request_delay`), Flaky-Injection (`server.fail_once[path-substr] = [500, 500]`)
   und Hang-Injection (`server.hang_paths`) für die Akzeptanztests.
6. Basis-Version für Vorher-Messung: `git show 9b2529e:<datei>` nach
   `analysis/_base/` exportieren (nur innerhalb des Worktrees), damit
   Vorher/Nachher mit dem **gleichen** erweiterten Mock gemessen wird.
7. Neue Unit-Tests an `test_iserv_mcp_server.py` anhängen (bestehende Tests
   unverändert): Retry bei ConnectionError/Timeout/5xx, kein Retry bei 4xx,
   Deadline-Shrink, Default-Timeout-Tuple, Backoff-Werte, `run_parallel`
   (Reihenfolge, Worker-Begrenzung), Tool-Level: 5xx wird retried, 401 nicht.
8. `analysis/issue-24-live-check.py`: startet `make_mock_server(0)` + MCP-Server
   als Subprozess (randomisierte Ports, `MCP_TLS_ENABLED=false`), echte
   MCP-Tool-Calls via `streamablehttp_client` (`context`, `list_rooms`,
   `messages`, `unread_messages`, `homework`, `download_media`), misst
   Wall-Zeit pro Tool-Call und zählt Upstream-Requests über `server.request_log`.
   Szenarien: (a) Happy Path, (b) kurzzeitiges 500 auf einem Endpunkt,
   (c) hängender Endpunkt -> `upstream_error` nach definierter Maximalzeit,
   (d) 401/ungültiger Tag -> unverändert. Läuft gegen `--code-dir analysis/_base`
   (vorher) und gegen den Worktree (nachher).
9. pytest + Live-Checks grün, dann Report.

## 5. Risiken

- `requests.Session` in Threads: urllib3-Pool ist thread-safe; `pool.map`
  hält Reihenfolge. Fakes in Tests sind teils nicht thread-safe (listen.append
  ist es dank GIL). `_mock_messenger` fakes are read-only per call -> OK.
- `messages`-Tool: `find_room_by_id` wird pro Raum weiterhin aufgerufen
  (Tests mocken genau diese Funktion) — Parallelisierung erfolgt im Tool über
  `run_parallel`; pro-Raum-`ValueError` -> `invalid_room` bleibt.
- Fakes ohne `status_code` (`_FakeMediaResponse`): `getattr(response,
  "status_code", None)` -> kein Retry, `raise_for_status` im Caller unverändert.
- Hang im Mock: Handler-Thread schläft; `ThreadingHTTPServer.daemon_threads=True`
  -> Shutdown blockiert nicht; BrokenPipeError beim Schreiben wird ignoriert.
- Deadline-Shrink: `timeout`-Tuple aus connect/read wird pro Attempt auf
  `min(wert, remaining)` gesetzt; scalarer Timeout ebenso.

## 6. Testplan

- `python -m pytest test_iserv_mcp_server.py -v` — alle Tests grün
  (bestehende + neue).
- `python analysis/issue-24-live-check.py --code-dir .` (nachher) und
  `--code-dir analysis/_base` (vorher): Plausibilität der Ergebnisse +
  Request-Anzahl + Wall-Zeit pro Tool-Call; Akzeptanzkriterien:
  - Hang-Szenario: `upstream_error` nach ≤ ~31.5 s (definierte Maximalzeit),
    Request-Anzahl ≤ RETRY_ATTEMPTS für den hängenden Endpunkt.
  - Flaky-500: Tool-Call erfolgreich, Mock-Log zeigt 3 Requests für den Endpunkt.
  - 401/invalid_tag: unverändert (kein Retry, korrekter Fehlercode).

## 7. Timing-Messung (fachlich)

- Pro Tool-Call: Wall-Zeit (`time.perf_counter()`) + Anzahl Upstream-Requests
  (Mock-`request_log`) — vorher (Base 9b2529e in `analysis/_base`) vs. nachher
  (Branch). Szenarien: Happy Path (`homework`, `messages` mit mehreren Räumen,
  `unread_messages`, `context`), Flaky-500, Hang.
- Phasen-Tracking der Arbeit selbst: `analysis/issue-24-timing.json`
  (Analyse/Plan, Implementierung, Tests, Mock-Checks, Report).
