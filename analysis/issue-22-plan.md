# Issue #22 — Plan: Displayname-Lookup cachen und bündeln (POST /iserv/messenger/api/lookup/account)

Branch: `perf/issue-22-displayname-cache-batch` (Basis: 9b2529e)
Erstellt: 2026-11-22T00:37:37Z

## 1. Problem (aus dem Issue)

`resolve_display_names()` in `iserv_messenger_rooms.py` (Zeile ~170–190) wird mehrfach pro
Tool-Call aufgerufen und **nicht gecacht**:

- `named_rooms()` (Zeile ~305–340): einmal pro `list_rooms()`/`find_room_by_id()`-Aufruf —
  und `find_room_by_id()` wird pro `room_id` im `messages`-Tool aufgerufen
  (`iserv_mcp_server.py` messages-Schleife) → 1 Lookup pro Raum.
- `get_last_messages()` (Zeile ~560–575): einmal pro Raum für alle Sender-IDs.
- `resolve_replies()` (Zeile ~460–490): einmal pro Raum für die Reply-Absender.
- `get_unread_messages()` (Zeile ~600–680): **pro Raum einzeln** — einmal für die
  Raum-Mitglieder (Name) und einmal für die Nachrichten-Absender → O(rooms) Lookups.

Gemessen (Mock, laut Issue): `messages` mit 5 Räumen = 13 Lookup-POSTs;
`unread_messages` = 4 Lookups für 2 unread-Räume.

## 2. Betroffene Code-Stellen (Datei:Zeile, Stand 9b2529e)

- `iserv_messenger_rooms.py:170-190` — `resolve_display_names()`: macht immer einen POST,
  kein Cache.
- `iserv_messenger_rooms.py:305-340` — `named_rooms()`: ruft `resolve_display_names` einmal
  mit allen Member-IDs auf (bereits gebündelt, aber ungecacht → jeder `list_rooms()`-Aufruf
  = 1 POST).
- `iserv_messenger_rooms.py:455-490` — `resolve_replies()`: eigener Lookup pro Raum.
- `iserv_messenger_rooms.py:555-580` — `get_last_messages()`: Lookup nach der Paginierung,
  dann `resolve_replies()` mit weiterem Lookup.
- `iserv_messenger_rooms.py:595-690` — `get_unread_messages()`: pro Raum `resolve_display_names`
  für Member-IDs (Raumname) UND für Sender-IDs, plus `resolve_replies()` pro Raum.

## 3. Umsetzungsschritte

### 3.1 Displayname-Cache mit TTL in `iserv_messenger_rooms.py`

- Modul-Level-Cache `_displayname_cache: dict[(base_url, user_id), (expires_monotonic, name | None)]`
  mit `threading.Lock` (der MCP-Server kann Tools nebenläufig ausführen).
- TTL konfigurierbar über Umgebungsvariable `ISERV_DISPLAYNAME_CACHE_TTL` (Sekunden, float,
  Default **300**; `<= 0` deaktiviert den Cache). Wird pro Aufruf aus dem Env gelesen, damit
  Tests via `monkeypatch.setenv` steuern können.
- Max. Größe `DISPLAYNAME_CACHE_MAX_ENTRIES = 10000`; bei Überschreitung zuerst abgelaufene
  Einträge verwerfen, sonst Cache leeren (einfacher Bound).
- Negative Ergebnisse (Account ohne `displayName`) werden als `None` gecacht, damit auch
  dafür kein erneuter Lookup nötig ist; sie tauchen nicht im Rückgabewerte-Dict auf
  (Semantik bleibt: nur IDs mit Displayname werden zurückgegeben, Caller fallen per
  `.get(id, id)` auf die Roh-ID zurück).
- `clear_displayname_cache()` als Test-/Management-Helper.
- `resolve_display_names(session, base_url, user_ids)` behält Signatur und Rückgabe-Semantik:
  1. Cache lesen → `cached` + `missing`.
  2. Falls `missing`: Single-Flight-Lock (`_displayname_lookup_lock`) halten, Cache
     nochmals prüfen (anderer Thread könnte inzwischen gefüllt haben), dann **einen** POST
     mit `sorted(missing)` senden, Ergebnisse (inkl. negativer) im Cache speichern.
  3. Rückgabe: alle gecachten/positiven Namen der angefragten IDs.

### 3.2 Bündelung der Lookups

- `resolve_replies()` wird in drei Helper zerlegt (Signatur von `resolve_replies` bleibt
  erhalten, es wird zum Wrapper):
  - `collect_reply_ids(messages) -> set[str]`
  - `fetch_reply_events(session, matrix_base_url, auth, reply_ids, room_id) -> (resolved, sender_ids)`
    (enthält das bisherige try/except-pro-Event-Verhalten)
  - `apply_resolved_replies(messages, resolved, display_names) -> None`
- `get_last_messages()`: Reply-Events zuerst holen, Reply-Absender zur `sender_ids`-Menge
  addieren, dann **einen** `resolve_display_names()`-Aufruf für die Gesamtmenge, dann Sender
  setzen und Replies anwenden. Ergebnisdaten unverändert.
- `get_unread_messages()`: zweiphasig umgebaut —
  - Phase 1: alle Räume parsen (exakt bisherige Logik für Name/Member, Marker-Slice,
    Time-Window, `_mark_referenced_event_ids`), dabei **alle** Member-IDs (ungeannte Räume),
    Sender-IDs und Reply-Events pro Raum einsammeln; Reply-Events pro Raum via
    `fetch_reply_events` holen und deren Absender ebenfalls in die globale Lookup-Menge.
  - **Ein** `resolve_display_names()`-Aufruf mit der vereinten Menge.
  - Phase 2: Raumname aus Member-IDs bauen, Sender-Namen setzen, Replies via
    `apply_resolved_replies` anwenden, Room-Objekte wie bisher sortieren.
  - rooms mit `count == 0` oder ohne Nachrichten im Fenster bleiben ausgeschlossen.

### 3.3 Tests (`test_iserv_mcp_server.py`)

- Autouse-Fixture, das vor jedem Test `iserv_messenger_rooms.clear_displayname_cache()` aufruft
  (verhindert Cache-Leck zwischen Tests; bestehende Tests patchen `resolve_display_names`
  sowieso und bleiben unverändert grün).
- Neue Tests:
  1. `resolve_display_names` cacht: Fake-Session zählt POSTs; zwei Aufrufe mit denselben IDs
     → genau 1 POST; zweite Aufruf mit Teilmenge+neuem ID → POST nur mit dem neuen ID.
  2. TTL-Ablauf: `ISERV_DISPLAYNAME_CACHE_TTL=0` → Cache deaktiviert → 2 POSTs bei 2 Aufrufen;
     bzw. kleiner TTL + Monkeypatch von `time.monotonic` → erneuter POST nach Ablauf.
  3. Negative Ergebnisse (kein displayName) werden gecacht → kein erneuter POST, ID fehlt im
     Ergebnis.
  4. `get_unread_messages` bündelt: Sync mit 2 unread-Räumen (einer ungenannt, einer mit Reply)
     + echter `resolve_display_names` gegen Fake-Session → genau **1** Lookup-POST, der die
     vereinten IDs enthält; Ergebnisse (Raumnamen, Sender-Displaynames, reply_to-Auflösung)
     plausibel.
  5. `get_last_messages` bündelt Sender + Reply-Absender in **einen** Lookup.
- Bestehende 83 Tests müssen grün bleiben.

### 3.4 Live-MCP-Mock-Check (`analysis/issue-22-live-check.py`)

- Matrix-fähiger Mock (Subklasse von `analysis/mock_iserv.py:MockIservHandler` um
  `/iserv/messenger/authenticate`, `/_matrix/client/v3/sync`, `/rooms/{id}/messages`,
  `/rooms/{id}/members`, `/rooms/{id}/event/{id}`, `POST /iserv/messenger/api/lookup/account`)
  mit **Request-Log** und künstlicher Latenz (z. B. 50 ms/Request) auf randomisiertem Port
  (`make_mock_server(0)`-Prinzip).
- Echter MCP-Server als Subprozess (`ISERV_URL` auf Mock, `MCP_PORT` randomisiert,
  `MCP_TLS_ENABLED=false`, Dummy-Credentials via Env), Client via
  `mcp.client.streamable_http.streamablehttp_client`.
- Ablauf: `context` → `list_rooms` → `unread_messages` → `messages` (2 room_ids) →
  `unread_messages` (Wiederholung) → `messages` (Wiederholung). Pro Tool-Call werden
  Request-Anzahl (gesamt + Lookup-POSTs) aus dem Mock-Log und Wall-Zeit (perf_counter) gemessen.
- Vergleich **vorher** (Base 9b2529e, Dateien via `git show 9b2529e:...` nach
  `analysis/_base/` extrahiert, Subprozess mit cwd=`analysis/_base`) vs. **nachher**
  (Branch-Code, cwd=Repo-Root) über `--server-dir`/`--label`.
- Akzeptanz-Checks im Skript: 2. `unread_messages`-Call = 0 Lookup-POSTs (Cache-Hit);
  1. `unread_messages`-Call mit 2 unread-Räumen = genau 1 Lookup-POST; Ergebnisse plausibel
  (Raumnamen, Displaynames, reply_to, unread_count); keine Credentials in Ergebnissen.

## 4. Risiken

- **Cache-Leck zwischen Tests**: Modul-Cache persistiert im pytest-Prozess → autouse-Fixture
  zum Leeren; außerdem Cache-Key enthält `base_url`.
- **Monkeypatch-Kompatibilität**: bestehende Tests patchen `resolve_display_names` und
  `resolve_replies` auf Modulebene. `get_unread_messages`/`get_last_messages` rufen künftig
  die neuen Helper (`fetch_reply_events`, `apply_resolved_replies`) statt `resolve_replies`
  auf — in den bestehenden Tests existieren keine Reply-Events, daher keine zusätzlichen
  `matrix_get`-Aufrufe; Assertions auf `len(calls)` bleiben gültig (geprüft gegen
  `_install_room_backend`/`_install_sync_backend`).
- **Nebenläufigkeit**: Single-Flight-Lock serialisiert Lookup-POSTs; Cache-Lock nur für
  kurze dict-Operationen. Kein Deadlock (keine Rekursion).
- **Veränderte Request-Reihenfolge** in `get_last_messages`/`get_unread_messages`
  (Reply-GETs vor dem Lookup-POST statt danach): Ergebnisse identisch; Fehlerverhalten
  identisch (raise_for_status propagiert wie bisher).
- **TTL frische Daten**: Displayname-Änderungen werden bis zu TTL (Default 300 s) nicht
  gesehen — laut Issue gewollt ("kurze TTL").

## 5. Testplan

1. `python -m pytest test_iserv_mcp_server.py -v` — alle Tests grün (83 bestehend + neue).
2. `python analysis/issue-22-live-check.py --server-dir . --label after` und
   `python analysis/issue-22-live-check.py --server-dir analysis/_base --label before`
   — jeweils Exit 0, plausible Ergebnisse, Lookup-Counts gemäß Akzeptanzkriterien.
3. Manueller Vergleich der Timing-Tabelle (vorher/nachher) im Report.

## 6. Timing-Messung

- Phasen-Tracking mit `time.perf_counter()` während der Arbeit (Analyse/Plan, Implementierung,
  Testläufe, Mock-Checks) → Report.
- Fachliche Messung: pro Tool-Call im Live-Check Anzahl Upstream-Requests (gesamt und
  Lookup-POSTs aus dem Mock-Request-Log) + Wall-Zeit — vorher (9b2529e) vs. nachher (Branch).
