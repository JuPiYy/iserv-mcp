# Issue #21 — Plan: `homework include_details=true` — Detailseiten parallel laden

Branch: `perf/issue-21-parallel-homework-details` (Basis: `9b2529e`)
Worktree: `C:\Users\Josef.JOSEF\Code\iserv-mcp\.sessions\issue-21`

## 1. Problem

`get_homework()` in `iserv_homework.py` lädt bei `include_details=true` die
Detailseite **jedes** Eintrags einzeln und **sequentiell** in einer Schleife
(`fetch_exercise_detail` in a loop) — bis zu `limit` (Default 100) serielle
GETs mit je 30 s Timeout.

Gemessen (laut Issue, Mock, 4 Einträge): 6 homework-Requests pro Call
(2 Listen + 4 Details), 2,0 s bei 150 ms RTT — skaliert linear mit der
Eintragszahl (N Einträge => N serielle Detail-GETs => ~N × RTT Wall-Zeit,
worst case N × 30 s bei hängendem Server).

## 2. Betroffene Code-Stellen

- `iserv_homework.py:526-535` — die sequentielle Detail-Schleife in
  `get_homework()`:
  ```python
  if include_details:
      for entry in entries:
          try:
              detail = fetch_exercise_detail(session, base_url, entry["url"])
          except (requests.RequestException, KeyError):
              continue
          for key, value in detail.items():
              if value not in (None, "", [], {}):
                  entry[key] = value
  ```
- `iserv_homework.py:457-470` — `fetch_exercise_detail()` (ein GET, timeout=30)
- `iserv_mcp_server.py:636-756` — Tool `homework()` ruft `get_homework()` über
  `web_authenticated_session()` auf (Zeile ~733). Signatur/Ergebnis bleiben
  unverändert; nur das interne Fetching wird parallelisiert.
- `analysis/mock_iserv.py` — `make_mock_server(0)`: bisher **kein**
  Request-Log und **kein** künstliches RTT. Für die Timing-Messung
  (vorher/nachher) wird der Mock um einen optionalen Request-Log
  (`server.request_log`) und ein optionales Per-Request-Delay
  (`make_mock_server(port, request_delay=...)`) erweitert —
  abwärtskompatibel (Default: 0 s Delay, Log an, bestehende Aufrufer
  `make_mock_server(0)` in Tests bleiben unverändert funktionsfähig).
- `test_iserv_mcp_server.py` — bestehende homework-Tests
  (`test_homework_include_details_merges_detail_fields`,
  `test_homework_detail_404_is_skipped_per_entry`, E2E
  `test_homework_end_to_end_over_local_http` ab ~Zeile 1664) müssen grün
  bleiben; dazu kommen neue Tests (Parallelität, Reihenfolge, Merge).

## 3. Umsetzungsschritte

1. `iserv_homework.py`:
   - `import threading` + `from concurrent.futures import ThreadPoolExecutor`
     ergänzen.
   - Modulkonstante `DETAIL_FETCH_MAX_WORKERS = 8` (begrenzter Pool, wie im
     Issue vorgeschlagen "z. B. 8 Worker").
   - Neue Hilfsfunktion `_merge_details_parallel(session, base_url, entries)`:
     - `ThreadPoolExecutor(max_workers=min(DETAIL_FETCH_MAX_WORKERS, len(entries)))`
     - **Thread-Sicherheit der Session**: `requests.Session` ist nicht
       thread-safe. Jeder Worker-Thread bekommt über `threading.local()`
       **eine eigene Session**, der die Headers und Cookies (Web-Login) der
       Parent-Session kopiert werden (`child.headers.update(parent.headers)`,
       `child.cookies.update(parent.cookies)` — defensiv via `getattr`, damit
       die `_FakeWebSession` in den Tests (kein `.cookies`-Attribut) und das
       dortige `requests.Session`-Monkeypatch (`lambda: session`) weiter
       funktionieren: dort ist `child is parent`, Kopieren ist no-op).
       Die erzeugten Child-Sessions werden nach dem Pool-Lauf wieder
       geschlossen (nie die Parent-Session — Guard `child is not session`).
     - Pro Eintrag `fetch(index, entry)`: `try: detail =
       fetch_exercise_detail(worker_session(), base_url, entry["url"])`
       `except (requests.RequestException, KeyError): return index, None`
       — **bestehendes per-entry try/except bleibt lokal und identisch**.
     - `pool.map(fetch, range(len(entries)), entries)` liefert die Ergebnisse
       **in Index-Reihenfolge** (ordnungserhaltend); Merge exakt wie bisher:
       `for key, value in detail.items(): if value not in (None, "", [], {}):
       entry[key] = value` — leere Detail-Felder überschreiben nichts.
     - Unerwartete Exceptions propagieren wie bisher (sequentiell ebenfalls
       harter Fehler) — Verhalten bleibt abwärtskompatibel.
   - In `get_homework()` die Schleife ersetzen durch:
     `if include_details and entries: _merge_details_parallel(session, base_url, entries)`
     (bei leeren entries wird kein Pool/Thread gestartet).
   - Docstring von `get_homework()` und des `homework`-Tools
     (`iserv_mcp_server.py`, Param `include_details`): kurzer Hinweis
     "detail pages are fetched in parallel (bounded thread pool)" — reine
     Beschreibungsänderung, Schema/Properties bleiben gleich.
2. `analysis/mock_iserv.py`: `make_mock_server(port=0, *, request_delay=0.0)`
   — Server bekommt `request_log: list[tuple[float, str, str]]`
   (monotonic time, method, path+query) und `request_delay`; der Handler loggt
   zu Beginn von `do_GET`/`do_POST` und schläft `request_delay` (simuliertes
   RTT). Default 0 => Tests unverändert.
3. `test_iserv_mcp_server.py` — neue Tests (bestehende bleiben unberührt):
   - `test_homework_include_details_parallel_preserves_order_and_merge`:
     `_FakeWebSession`-Subklasse, deren `get()` auf Detail-Pages ~60 ms
     schläft und die maximale gleichzeitige GET-Anzahl trackt (Lock + Counter).
     Assert: Ergebnis-Reihenfolge `[9001, 101, 202, 303]`, alle Detail-Felder
     gemergt, `max_concurrent > 1` (echter Parallelität^sbeweis) und Wall-Zeit
     < sequentiell (4 × 60 ms).
   - `test_homework_include_details_one_404_skips_only_that_entry`:
     bereits ähnlich vorhanden (`fail_details=True`); ergänzend mit
     Selektiv-Fail (nur ein id 404) prüfen, dass die anderen Einträge Details
     behalten und Reihenfolge stimmt.
4. Live-Check `analysis/issue-21-live-check.py` (wiederverwendbar):
   - Mock mit `make_mock_server(0, request_delay=0.15)` (150 ms RTT wie im
     Issue) + synthetische Zusatz-Einträge (24 past entries, davon 1 mit
     404-Detail) in `mock_iserv.PAST_EXERCISES`/`DETAILS` injiziert.
   - MCP-Server als Subprocess (aktueller Branch) mit `ISERV_URL` auf Mock,
     random `MCP_PORT`, `MCP_TLS_ENABLED=false`; Client via
     `mcp.client.streamable_http.streamablehttp_client`.
   - Tool-Calls: `homework {"include_details": true, "limit": 100}`,
     `homework {}`, `homework {"status": "past", "include_details": true}`.
   - Pro Call: Wall-Zeit (perf_counter) + Request-Counts aus
     `server.request_log` (gesamt, davon /iserv/exercise-Listen und
     /show/-Details) + Plausibilität (Anzahl Einträge, Reihenfolge nach
     due_date desc, gemergte Felder, 404-Eintrag ohne Details, keine
     Credentials im Ergebnis).
   - **Vorher/Nachher**: Baseline = Commit `9b2529e`. Die drei Dateien
     (`iserv_mcp_server.py`, `iserv_messenger_rooms.py`, `iserv_homework.py`)
     werden per `git show 9b2529e:...` in ein temporäres Verzeichnis
     **innerhalb des Worktrees** (`analysis/_issue21_tmp/baseline/`) geschrieben, der
     MCP-Server wird von dort als Subprocess gestartet und dieselben Calls
     gemessen. Danach Vergleich: Request-Counts (gleich erwartet) und Wall-Zeit
     (Details-Phase ~min(8, N) × RTT statt N × RTT => Speedup ~Poolgröße).
   - In-Process-Zusatzmessung: `get_homework()` direkt (neues vs. Baseline-
     Modul aus dem Temp-Dir) gegen den Delay-Mock mit bereits
     authentifizierter Session — isoliert die reine Homework-Fetch-Zeit.
5. pytest: `python -m pytest test_iserv_mcp_server.py -v` — alle Tests grün.

## 4. Risiken

- **Thread-Safety `requests.Session`**: adressiert durch per-Thread-Session
  mit kopierten Cookies/Headern (siehe oben). Restrisiko: Cookie-Renewal
  während des Calls — iServ-Web-Session-Cookies ändern sich während eines
  read-only Calls nicht; selbst wenn, wäre das Verhalten nicht schlechter
  als heute (neue Session pro Call).
- **Monkeypatch in Tests**: `requests.Session` wird in Tests auf
  `lambda: session` gepatcht (liefert die `_FakeWebSession` ohne `.cookies`).
  `_worker_session()` muss daher `getattr(parent, "cookies", None)` nutzen
  und `child is parent` erkennen (keine `close()` auf der Parent-Session).
- **Reihenfolge/Merge**: `pool.map` liefert Ergebnisse in Submission-Order;
  Merge pro Eintrag ist sowieso unabhängig — Akzeptanzkriterium "Reihenfolge
  und Merge-Logik unverändert" bleibt gewahrt. Wird per Test abgesichert.
- **Hängende Requests**: Timeout bleibt 30 s pro Detail-GET; worst case sinkt
  von N × 30 s auf ceil(N/8) × 30 s (Issue #24 behandelt Timeouts separat —
  hier nicht ändern).
- **Mock-Änderung** rückwärtskompatibel halten (`make_mock_server(0)` in
  bestehenden Tests/E2E unverändert nutzbar).
- **GIL**: `requests` gibt den GIL während Socket-I/O frei — echte
  Parallelität der Wartezeiten ist gegeben.

## 5. Testplan

1. `python -m pytest test_iserv_mcp_server.py -v` — komplette Suite grün
   (inkl. bestehender homework- und E2E-Tests).
2. `python analysis/issue-21-live-check.py` — startet Mock (random Port,
   150 ms Delay) + MCP-Subprozess(e) (random Ports), führt echte
   MCP-Tool-Calls aus, prüft Plausibilität + Request-Counts und misst
   Vorher (9b2529e) vs. Nachher (Branch) Wall-Zeit. Exit 0 = alles plausibel.
3. Akzeptanzkriterien (Issue):
   - Wall-Zeit `include_details=true` mit N Einträgen skaliert nicht mehr
     linear-seriell; Speedup ~Poolgröße im Mock messbar (24 Einträge,
     150 ms RTT: Details-Phase vorher ~24 × 150 ms = 3,6 s, nachher
     ~ceil(24/8) × 150 ms = 0,45 s).
   - Reihenfolge der Einträge und Merge-Logik (leere Detail-Felder nicht
     überschreiben) unverändert — per Test + Live-Check verifiziert.
   - Bestehende Tests grün.

## 6. Timing-Messung (fachlich + organisatorisch)

- **Fachlich**: `analysis/issue-21-live-check.py` misst pro Tool-Call
  `time.perf_counter()`-Wall-Zeit und die Upstream-Request-Anzahl aus dem
  Mock-Request-Log (`server.request_log`), getrennt nach Login- /
  Listen- / Detail-Requests (anhand der Pfade). Vorher = Commit `9b2529e`
  (Baseline-Dateien via `git show` in Temp-Dir innerhalb des Worktrees),
  Nachher = Branch. Zusätzlich In-Process-Messung von `get_homework()` allein.
- **Organisatorisch**: Phasen (Analyse/Plan, Implementierung, Tests,
  Mock-Checks) werden mit `time.perf_counter()` getrackt und im Report
  `analysis/issue-21-report.md` in einer Timing-Tabelle ausgewiesen.

## 7. Fehler-Loop

Falls ein Test rot ist oder eine Mock-Abfrage unplausibel: Root-Cause in
diesem Plan ergänzen (Abschnitt "Root-Cause-Analysen"), Korrektur planen,
umsetzen, erneut testen — bis alles grün und plausibel ist.

### Root-Cause-Analysen (Fehler-Loops)

**Loop 1 — erster Lauf von `analysis/issue-21-live-check.py`: 25/29 Checks bestanden, 4 FAIL.**

- FAIL "detail request count == n_details (27 != 26)" (in-process und MCP-Szenario A):
  *Root cause*: falsche Erwartung im Check, nicht im Code. Jedes Entry bekommt
  einen Detail-GET — auch das Entry mit der 404-Detailseite (die Anfrage wird
  gesendet, die Antwort ist 404, erst das Merge wird lokal übersprungen).
  => 27 Detail-Requests, aber nur 26 gemergte Detail-Felder.
  *Korrektur*: Check splitten in `n_detail_requests = total_entries` (27
  Requests) und `n_merged = total_entries - 1` (26 gemergte Felder).
- FAIL "base is sequential (max_concurrent == 1) -> 2" (in-process und MCP, Basis 9b2529e):
  *Root cause*: Die Nebenläufigkeits-Heuristik im Live-Check nahm an, dass jede
  Mock-Anfrage exakt `RTT` (0,15 s) belegt. `time.sleep(0.15)` kann auf Windows
  aber bis zu ~10 % kürzer schlafen (Timer-Auflösung ~15,6 ms => ~0,140 s;
  gemessen: min gap 0.140 s bei 27 sequentiellen Detail-GETs). Dadurch
  „überlappten" zwei serielle Intervalle scheinbar um <10 ms => Peak 2.
  *Korrektur*: Belegung im Sweep auf `0.9 * RTT` gesetzt (unter dem gemessenen
  Minimum) + robustere serielle/parallele Kriterien über die Detail-Phase
  (`detail_span`): base muss `>= 0.7 * n * RTT` sein (seriell), branch muss
  `<= (ceil(n/8)+1) * RTT` sein (parallel). Damit ist die Aussage timing-basiert
  und nicht von Sleep-Rundung abhängig.
- Nach der Korrektur: alle Checks des Live-Checks grün (siehe Report).
