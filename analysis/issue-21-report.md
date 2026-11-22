# Issue #21 — Abschlussbericht: `homework include_details=true` — Detailseiten parallel laden

Branch: `perf/issue-21-parallel-homework-details` (Basis `9b2529e`, 3 Commits on top)
Worktree: `C:\Users\Josef.JOSEF\Code\iserv-mcp\.sessions\issue-21`
Plan: `analysis/issue-21-plan.md` · Live-Check: `analysis/issue-21-live-check.py`
Rohdaten: `analysis/issue-21-live-results.json`, `analysis/issue-21-live-output.txt`

## 1. Zusammenfassung

`get_homework()` (`iserv_homework.py`) lud bei `include_details=true` die
Detailseite jedes Eintrags **sequentiell** (bis zu `limit` = 100 serielle GETs
à 30 s Timeout). Jetzt werden die Detailseiten mit einem **begrenzten
Thread-Pool (8 Worker)** parallel geladen (`_merge_details_parallel()`).
Ergebnisse sind **byte-identisch** zur Basis (JSON-SHA256 gleich, MCP-Payload
identical), Reihenfolge und Merge-Logik unverändert, Fehler pro Eintrag bleiben
lokal. Gemessen gegen den Mock mit simulierter RTT von 150 ms/Request und
27 Einträgen: Detail-Phase **4,197 s → 0,666 s (6,3× Speedup)**, gesamter
Tool-Call **5,628 s → 2,117 s (2,66×)**; Upstream-Request-Anzahl identisch
(36 = 7 Auth + 2 Listen + 27 Details). Alle 85 pytest-Tests grün, Live-Check
30/30 Checks bestanden.

## 2. Geänderte Dateien

| Datei | Änderung |
|---|---|
| `iserv_homework.py` | `ThreadPoolExecutor`/`threading` importiert; Konstante `DETAIL_FETCH_MAX_WORKERS = 8`; neue Funktion `_merge_details_parallel()` (pro Worker-Thread eigene `requests.Session` mit kopierten Headers/Cookies, `pool.map` über Indizes → ordnungserhaltend, per-entry `try/except (RequestException, KeyError)` bleibt lokal, leere Detail-Werte überschreiben nichts, Child-Sessions werden geschlossen, Parent-Session nicht); sequenzielle Schleife in `get_homework()` (alt: Zeile 526-535) ersetzt durch `if include_details and entries: _merge_details_parallel(...)`; Docstring ergänzt |
| `iserv_mcp_server.py` | nur Docstring des `homework`-Tools (`include_details`-Param: „fetched in parallel with a bounded thread pool“) — Schema/Properties unverändert |
| `analysis/mock_iserv.py` | `make_mock_server(port=0, *, request_delay=0.0)`: thread-sicherer `server.request_log` (monotonic time, method, path) + optionales per-request Delay; Default 0 → bestehende Aufrufer (`make_mock_server(0)` in Tests/E2E/simulate) unverändert |
| `test_iserv_mcp_server.py` | neu: `_TrackingWebSession` (verzögerte Detail-GETs + max. Gleichzeitigkeit) sowie `test_homework_include_details_fetches_details_in_parallel` (Reihenfolge [9001,101,202,303], Merge, max_concurrent > 1 und ≤ 8, Wall-Zeit < 3×Delay) und `test_homework_include_details_selective_404_skips_only_that_entry` (nur id 202 ohne Details, leere Detail-Felder überschreiben nichts) |
| `analysis/issue-21-plan.md`, `analysis/issue-21-live-check.py`, `analysis/issue-21-live-results.json`, `analysis/issue-21-live-output.txt` | Plan, wiederverwendbarer Live-Check, Messergebnisse, Roh-Output |

Commits auf dem Branch: `47d7eb6` (Plan), `2cf442f` (Implementierung + Tests +
Mock), `0cc63f9` (Live-Check + Ergebnisse + Plan-RCA).

## 3. Plan-Abweichungen + Root-Cause-Analysen der Fehler-Loops

**Abweichungen vom Plan:** keine fachlichen. Lediglich im Live-Check wurden
die Prüfkriterien nach Loop 1 geschärft (siehe unten); die Mock-Erweiterung
erfolgte exakt wie geplant (abwärtskompatibel).

**Fehler-Loop 1** (erster Live-Check-Lauf: 25/29, 4 FAIL — Details in
`analysis/issue-21-plan.md` §7):
1. *„detail request count 27 != 26“* — Root cause: **falsche Erwartung im
   Check**, nicht im Code: Auch das 404-Entry bekommt einen Detail-GET (die
   Anfrage wird gesendet, Antwort 404, erst das Merge wird lokal übersprungen)
   → 27 Detail-Requests, 26 gemergte Felder. Korrektur: Check in
   `n_detail_requests = 27` und `n_merged = 26` gesplittet.
2. *„base is sequential (max_concurrent == 1) → 2“* — Root cause:
   `time.sleep(0.15)` schläft auf Windows bis zu ~10 % kürzer (Timer-Auflösung
   ~15,6 ms → gemessen min gap 0,140 s bei 27 seriellen GETs); die
   Nebenläufigkeits-Heuristik nahm exakt RTT Belegung an → false overlap.
   Korrektur: Belegung im Sweep = `0,9 × RTT` + robuste span-basierte Kriterien
   (`detail_span ≥ 0,7·n·RTT` seriell; `≤ (⌈n/8⌉+1)·RTT` parallel).

Nach dem Loop: **30/30 Checks PASS**, pytest weiterhin grün.

## 4. pytest-Ergebnis

```
cd .sessions/issue-21 && python -m pytest test_iserv_mcp_server.py -v
=================== 85 passed, 2 warnings in 7.01s ===================
```
(2 Warnings sind pre-existing `DeprecationWarning`s der E2E-Tests, unverändert.)
Zusätzlich: `python analysis/simulate_mcp_requests.py` → **21/21 PASS**
(belegt Rückwärtskompatibilität der Mock-Änderung).

## 5. Live MCP-Mock-Abfragen + Roh-Ergebnisse

`python analysis/issue-21-live-check.py` (Exit 0, **30/30 checks passed**):
Mock auf random Port mit `request_delay=0.15` (150 ms RTT wie im Issue) +
Request-Log, 27 synthetische Einträge (1 current + 26 past, davon id 1022 mit
404-Detailseite); MCP-Server als Subprozess auf random Port
(`ISERV_URL`→Mock, `MCP_PORT` random, `MCP_TLS_ENABLED=false`), echte
MCP-Calls via `streamablehttp_client`; Baseline = `9b2529e` (Dateien per
`git show` in Temp-Dir **innerhalb des Worktrees**, eigener MCP-Subprozess).

Wichtigste Checks (alle PASS): tools/list enthält `homework`; 27 Einträge,
Sortierung `due_date` desc unverändert, erstes Entry id 9001; 26 Einträge mit
gemergten Detail-Feldern (`description`/`created_by`/`submission`/`task_state`/
`attachments`), das 404-Entry (1022) präsent ohne Detail-Felder; keine
Credentials/Cookies/Token im Ergebnis; Request-Counts base == branch;
`max_concurrent_details` base = 1, branch = 8 (Pool-Obergrenze eingehalten);
MCP-Payload base vs branch **identical**; Szenario ohne `include_details` →
0 Detail-Requests; `status=past, limit=5` → 5 Einträge/5 Detail-GETs.

Roh-Timing-Tabelle des Laufs (RTT = 0,15 s/Request, `time.perf_counter` bzw.
monotone Mock-Log-Zeitstempel):

```
scenario              impl     wall_s  reqs auth list detail  dspan_s maxconc
A_details_all         base     5.628    36    7    2     27    4.197       1
B_no_details          base     1.443     9    7    2      0    0.000       0
C_past_details_limit5 base     2.056    13    7    1      5    0.775       1
A_details_all         branch   2.117    36    7    2     27    0.666       8
B_no_details          branch   1.432     9    7    2      0    0.000       0
C_past_details_limit5 branch   1.466    13    7    1      5    0.166       5
```

In-Process-`get_homework(include_details=True)` gegen den Delay-Mock (ohne
Login-Overhead, identischer JSON-SHA256 `e1b5acb6…` für base und branch):
base wall 4,508 s / detail_span 4,181 s / max_conc 1 → branch wall 1,008 s /
detail_span 0,682 s / max_conc 8 (**6,13×** Detail-Phase).

## 6. Timing-Tabelle

### 6a. Fachlich: vorher (Base `9b2529e`) vs. nachher (Branch) — MCP-Tool-Call `homework {"include_details": true, "limit": 100}`, 27 Einträge, Mock-RTT 150 ms

| Metrik | vorher (9b2529e) | nachher (Branch) | Δ |
|---|---|---|---|
| Upstream-Requests gesamt | 36 | 36 | **unverändert** (7 auth + 2 list + 27 detail) |
| Detail-Requests | 27 | 27 | unverändert |
| max. gleichzeitige Detail-GETs | 1 (seriell) | 8 (Pool) | +7 |
| Detail-Phase (Wall, aus Mock-Log) | 4,197 s | 0,666 s | **6,30× schneller** |
| Tool-Call Wall-Zeit gesamt | 5,628 s | 2,117 s | **2,66× schneller** |
| Ergebnis-Payload | — | byte-identical (JSON-SHA256 gleich) | unverändert |

Skalierung: vorher `N × RTT` (27 × 150 ms ≈ 4,05 s, Worst Case N × 30 s bei
hängendem Server), nachher `⌈N/8⌉ × RTT` (⌈27/8⌉ = 4 × 150 ms ≈ 0,6 s,
Worst Case ⌈N/8⌉ × 30 s) — nicht mehr linear-seriell, Speedup ≈ Poolgröße
(bei 27 Einträgen effektiv 6,3×, da ⌈27/8⌉ = 4 Wellen; mit N ≤ 8 voller 8×).

### 6b. Organisatorisch: Phasen der Arbeit (Epoch-Zeiten via `date +%s` / Commit-Zeiten)

| Phase | Zeitraum (Epoch) | Dauer |
|---|---|---|
| Analyse + Plan (Issue lesen, Code/Mock/Tests lesen, `issue-21-plan.md`) | 1795302239 → 1795307842 (Commit `47d7eb6`) | 5603 s (~1 h 33 min) |
| Implementierung (Code + Mock + Tests, Commit `2cf442f`) | 1795307842 → 1795307939 | 97 s (~1,6 min) |
| Tests + Fehler-Loop + Live-Mock-Checks (pytest 85/85, simulate 21/21, live-check Lauf 1: 25/29 → RCA → Lauf 2: 30/30, Commit `0cc63f9`) | 1795307939 → 1795308664 | 725 s (~12 min) |
| **Gesamt** | | **6425 s (~1 h 47 min)** |

## 7. Akzeptanzkriterien (Issue #21) — alle erfüllt

- ✅ **Wall-Zeit skaliert nicht mehr linear-seriell**: Detail-Phase 4,197 s →
  0,666 s bei 27 Einträgen/150 ms RTT (6,3×; in-process 6,13×; max. 8
  gleichzeitige GETs = Poolgröße, im Mock-Request-Log gemessen).
- ✅ **Reihenfolge und Merge-Logik unverändert**: `pool.map` liefert Ergebnisse
  in Index-Reihenfolge; Merge-Regel `value not in (None, "", [], {})` exakt
  beibehalten; Payload base vs branch byte-identical; Tests für Sortierung,
  404-pro-Eintrag und „leere Felder überschreiben nichts“ grün.
- ✅ **Tests grün**: 85/85 pytest passed; zusätzlich Live-MCP-Check 30/30.

## 8. Offene Punkte / Out of scope

- Request-*Anzahl* ist bewusst unverändert (Issue adressiert Wall-Zeit, nicht
  Count — Session-Cache/Login-Requests sind Issue #17, Timeouts/Retry #24).
- Default-`limit=100` unverändert (im Issue „optional diskutieren“ — keine
  Änderung ohne Produktentscheid; Worst-Case-Wall-Zeit sinkt ohnehin auf
  ⌈100/8⌉ × 30 s ≈ 7,5 min statt 50 min).
- Pro-Eintrag-Timeout bleibt 30 s (Issue #24); bei 8 Workern begrenzen sich
  Worst-Case-Wartezeiten gegenseitig.
- `requests.Session` wird pro Worker-Thread geklont (Headers+Cookies kopiert),
  da Sessions nicht thread-safe sind; die Parent-Session bleibt unberührt.
