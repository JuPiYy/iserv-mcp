# Issue #24 — Abschlussbericht: Timeouts senken + Retry mit Backoff für iServ-Requests

- Branch: `perf/issue-24-timeouts-retry-backoff` (Basis `9b2529e`, alles lokal, kein Push)
- Worktree: `C:\Users\Josef.JOSEF\Code\iserv-mcp\.sessions\issue-24`
- Plan: `analysis/issue-24-plan.md` — keine Abweichungen vom Plan (ein Fehler-Loop, siehe unten)

## 1. Zusammenfassung

Alle Upstream-Requests laufen jetzt über die neue Schicht `iserv_http.py`:

- **Getrennte Timeouts**: `(connect=5 s, read=15 s)` als Tupel statt Skalar
  20/30/60 s (Media: `(5, 30)`). Env-Overrides: `ISERV_CONNECT_TIMEOUT`,
  `ISERV_READ_TIMEOUT`, `ISERV_MEDIA_READ_TIMEOUT`.
- **Retry mit exponentiellem Backoff** (Basis 0.5 s → 0.5, 1.0; 3 Versuche =
  1 + 2 Retries, `ISERV_RETRY_ATTEMPTS`/`ISERV_RETRY_BACKOFF_BASE`) **nur bei
  transienten Fehlern**: 5xx, `ConnectionError`, `Timeout`. 4xx wird nie
  retried — das Fehlerverhalten (401 → `upstream_error` via `raise_for_status`,
  invalid_tag, invalid_room, invalid_mxc) ist unverändert.
- **Definierte Maximalzeit pro Request**: harte Deadline
  `ISERV_MAX_REQUEST_SECONDS=30` über alle Versuche; das per-Attempt-Timeout
  wird auf die Rest-Deadline geschrumpft. Ein hängender Upstream-Request endet
  damit nach spätestens ~30 s (+ Backoffs) mit `upstream_error`.
- **Parallelisierung unabhängiger Requests** über einen begrenzten Thread-Pool
  (`ISERV_MAX_WORKERS=4`, `run_parallel`, Reihenfolge via `pool.map` erhalten):
  Member-Fetches in `named_rooms`, Reply-Events in `resolve_replies`,
  Raum-Verarbeitung in `get_unread_messages`, Detailseiten in
  `get_homework(include_details=True)`, pro-Raum-Fetches im `messages`-Tool.

## 2. Geänderte Dateien

| Datei | Änderung |
|---|---|
| `iserv_http.py` | **neu**: `request_with_retry`/`get`/`post`, `run_parallel`, env-konfigurierbare Defaults, injizierbares `_sleep`/`_now` für Tests |
| `iserv_messenger_rooms.py` | `login`/`authenticate_messenger`/`matrix_get`/`resolve_display_names` über `iserv_http` (statt `timeout=20/30`); `named_rooms`, `resolve_replies`, `get_unread_messages` parallelisiert |
| `iserv_homework.py` | `fetch_exercise_list`/`fetch_exercise_detail` über `iserv_http.get` (`timeout=None` → Default-Tupel); Detail-Fetches parallelisiert |
| `iserv_mcp_server.py` | `_download_media_content` über `iserv_http.get` mit `(connect, 30)` + stream; `messages`-Tool parallelisiert pro room_id (per-room `invalid_room` bleibt) |
| `analysis/mock_iserv.py` | erweitert (abwärtskompatibel): Matrix-/Messenger-Endpunkte, `request_log`, `request_delay`, `fail_plan` (transiente 5xx), `hang_paths` (Hang), `MockIservServer.count_requests` |
| `analysis/issue-24-live-check.py` | **neu**: wiederverwendbarer Live-Check (Mock + MCP-Subprozess auf randomisierten Ports, echte MCP-Calls, Wall-Zeit + Request-Counts) |
| `analysis/_base/` | `git show 9b2529e:...` der drei Server-Dateien für die Vorher-Messung |
| `test_iserv_mcp_server.py` | 11 neue Tests angehängt (bestehende unverändert) |
| `README.md` | Doku der neuen Env-Vars |
| `analysis/issue-24-plan.md`, `issue-24-report.md`, `issue-24-timing.json`, `issue-24-live-results-{base,new}.json` | Doku/Messung |

## 3. Test-Ergebnisse

- `python -m pytest test_iserv_mcp_server.py -v` → **94 passed** (83 bestehende
  + 11 neue), 0 failed, in ~10 s.
- Live MCP-Mock-Checks (`analysis/issue-24-live-check.py`), echte MCP-Tool-Calls
  über `streamablehttp_client` gegen `make_mock_server(0)` + MCP-Subprozess
  (randomisierte Ports, `MCP_TLS_ENABLED=false`):
  - Modus `new` (Branch): **21/21 PASS**
  - Modus `base` (`analysis/_base`, 9b2529e): **21/21 PASS** (Baseline-Erwartungen)

### Fehler-Loop (Root Cause + Korrektur)

1. Erster Live-Check-Lauf schlug bei `list_rooms` fehl (`KeyError: room_name`).
   **Root Cause**: Bug im *Check-Skript*, nicht im Server — `list_room_details`
   liefert das Feld `name` (nicht `room_name`). Korrektur im Skript
   (`r["name"]`); danach 21/21. Der Server-Code war korrekt.

## 4. Live-Mock-Abfragen (Roh-Ergebnisse in `issue-24-live-results-*.json`)

Happy Path (Mock mit 0,15 s künstlicher Latenz pro Request, 6 Räume, davon 5
unbenannt → Member-Fetches; Reply-Event; 4 Hausaufgaben):

| Tool-Call | base: Wall / Upstream-Requests | new: Wall / Upstream-Requests |
|---|---|---|
| `context` | 2,81 s / 18 | **1,88 s / 18** (−33 %) |
| `list_rooms` | 2,32 s / 15 | **1,89 s / 15** (−19 %) |
| `messages` (2 Räume) | 4,34 s / 28 | **2,51 s / 28** (−42 %) |
| `unread_messages` | 2,78 s / 18 | **1,90 s / 18** (−32 %) |
| `homework` | 1,41 s / 9 | 1,42 s / 9 |
| `homework` + details (limit 2) | 1,56 s / 10 | 1,43 s / 10 |
| `download_media` | 1,41 s / 9 | 1,41 s / 9 |

Request-Anzahlen auf dem Happy Path sind identisch (Parallelität spart Wall-Zeit,
nicht Requests). Fehler-/Fault-Szenarien:

| Szenario | base (9b2529e) | new (Branch) |
|---|---|---|
| `/_matrix/.../sync` liefert 500, 500, dann 200 (`list_rooms`) | `upstream_error` nach 0,05 s, **1** sync-Request (kein Retry) | **Erfolg** nach 1,58 s, **3** sync-Requests (2 Retries) |
| `sync` liefert 401 (`list_rooms`) | `upstream_error`, 1 Request | `upstream_error`, 1 Request (4xx nie retried) — unverändert |
| `sync` hängt (120 s) (`list_rooms`) | `upstream_error` nach 30,07 s, 1 Request | `upstream_error` nach **30,10 s**, 2 Requests (≤ 3 Versuche, Deadline 30 s) |
| `/iserv/exercise` hängt (`homework`) | `upstream_error` nach 30,06 s, 1 Request | `upstream_error` nach **30,06 s**, 2 Requests |
| `homework` tag=Unbekannt / `messages` unbekannter Raum / `download_media` böse mxc / falscher Bearer | invalid_tag / invalid_room / invalid_mxc / 401 | identisch (unverändert) |

## 5. Akzeptanzkriterien

1. **Hängender Upstream-Request → `upstream_error` nach definierter Maximalzeit**:
   erfüllt — Deadline `MAX_REQUEST_SECONDS=30` pro logischem Request (per-Attempt-
   Timeout geschrumpft, Backoffs begrenzt); gemessen: 30,1 s → `upstream_error`
   (Hang-Szenarien oben). Connect-Phase schlägt spätestens nach 5 s × Versuche
   fehl (statt 20 s), Matrix statt 30 s.
2. **Transiente 5xx werden automatisch wiederholt** (im Mock mit kurzzeitigem
   500 getestet): erfüllt — 500, 500, 200 → Erfolg nach 3 Requests
   (Unit-Test + Live-Check `flaky 500`).
3. **Verhalten bei echten Fehlern unverändert; Tests grün**: erfüllt —
   401/4xx ohne Retry (1 Request), invalid_tag/invalid_room/invalid_mxc/Bearer-401
   identisch, **pytest 94/94 grün**, Live-Checks 21/21 (new) bzw. Baseline 21/21.

## 6. Timing-Tracking der Arbeit (perf_counter, `analysis/issue-24-timing.json`)

| Phase | Dauer |
|---|---|
| Analyse + Plan (Issue lesen, Code/Mock/Test-Infrastruktur analysieren, Plan-Datei) | ~263 s |
| Implementierung Core (iserv_http + Wiring + Parallelität) | bis Commit `fe5c92e` |
| Mock-Erweiterung + Live-Checks vorher (base) / nachher (new) | ~662 s (inkl. 4 Hang-Szenarien à ~30 s) |
| Unit-Tests + finale pytest-Suite + finaler Live-Check + Report | ~330 s |
| **Gesamt** | **~1255 s (~21 min)** |

Fachliche Messung (vorher vs. nachher): siehe Tabelle in Abschnitt 4 —
Wall-Zeit pro Tool-Call und Upstream-Request-Anzahl aus dem Mock-Request-Log.

## 7. Offene Punkte / Hinweise

- Die Request-Anzahl im Happy Path ist bewusst unverändert; die Parallelität
  senkt die Wall-Zeit (sichtbar ab ~0,15 s Latenz pro Request: messages −42 %).
- Bei einem *vollständig* hängenden Server addieren sich die Deadlines der
  sequenziellen Setup-Requests (Login-Handshake); pro einzelnem Request ist
  die Maximalzeit jetzt aber definiert und gedeckelt (30 s), und jeder
  Attempt ist auf connect 5 s begrenzt.
- `requests.Session` wird jetzt punktuell aus bis zu 4 Threads genutzt
  (urllib3-Pool ist thread-safe); Ergebnis-Reihenfolgen bleiben dank
  `pool.map` deterministisch.
