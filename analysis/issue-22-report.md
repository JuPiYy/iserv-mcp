# Issue #22 — Abschlussbericht: Displayname-Lookup cachen und bündeln

Branch: `perf/issue-22-displayname-cache-batch` (Basis 9b2529e, Commit `1155b5b`)
Zeitraum: 2026-11-22T00:37:37Z – 2026-11-22T00:56Z (UTC)

## 1. Zusammenfassung

`resolve_display_names()` (`iserv_messenger_rooms.py`) wird jetzt über einen
prozessweiten Cache mit kurzer TTL (default 300 s, env `ISERV_DISPLAYNAME_CACHE_TTL`,
`<= 0` deaktiviert) bedient, und alle Lookups eines Tool-Calls werden gebündelt:

- `get_unread_messages()` ist zweiphasig: Phase 1 sammelt ALLE user_ids über alle
  Räume (Raum-Mitglieder ungenannter Räume, Nachrichten-Absender, Reply-Absender
  nach dem Laden der Reply-Events), dann **ein** `POST /iserv/messenger/api/lookup/account`.
- `get_last_messages()` bündelt Nachrichten-Absender + Reply-Absender in **einen** Lookup.
- `resolve_replies()` wurde in `collect_reply_ids` / `fetch_reply_events` /
  `apply_resolved_replies` zerlegt (Signatur bleibt als Wrapper erhalten).
- Cache: Key `(base_url, user_id)` → `(expires_monotonic, name | None)`; negative
  Caching für Accounts ohne displayName; Single-Flight-Lock (max. 1 Lookup-POST
  gleichzeitig); `clear_displayname_cache()` für Tests; Bound 10 000 Einträge.

Ergebnis im Live-Mock (50 ms simulierte RTT/Request, randomisierte Ports, echter
MCP-Server als Subprozess + `streamablehttp_client`): Lookup-POSTs über 5 Tool-Calls
**22 → 1**, wiederholte Aufrufe mit denselben Sender-IDs erzeugen **0** Lookups,
Ergebnisse byte-identisch (abgesehen von laufzeitbedingten `last_message_sent_at`).

## 2. Plan-Abweichungen

Keine fachlichen Abweichungen vom Plan (`analysis/issue-22-plan.md`). Zwei technische
Anmerkungen:

- Die neuen pytest-Tests hängen als eigener Abschnitt am Ende von
  `test_iserv_mcp_server.py` (statt einer separaten Datei), inkl. autouse-Fixture
  `_clean_displayname_cache`.
- Vor dem Commit wurde eine durch ein CRLF-Normalisierungs-Skript verursachte
  Doppelkodierung von Umlauten (cp1252→UTF-8) im Worktree per `git diff` entdeckt
  und rückgängig gemacht; der committete Blob ist byte-kompatibel zum Repo-Standard
  (CRLF, UTF-8, `git ls-files --eol` = `i/crlf w/crlf`, Umlaut-Bytes `303 274`).

## 3. Fehler-Loops / Root-Cause-Analysen

- Es gab **keine rot werdenden Tests** während der Umsetzung (alle 83 bestehenden
  Tests blieben zu jedem Zeitpunkt grün; die 8 neuen Tests waren beim ersten Lauf
  grün). Einzige Auffälligkeit war der oben beschriebene Worktree-Encoding-Vorfall
  (Root Cause: `Path.read_text()` nutzt unter Windows das Locale-Encoding cp1252,
  das Skript re-encodierte nach UTF-8 → Doppelkodierung). Korrektur: Rückwärts-
  Dekodierung via `cp1252`/`latin-1`, Verifikation per `od -c` und `git diff`
  (keine non-ASCII-Zeilen mehr im Diff).

## 4. Geänderte Dateien

- `iserv_messenger_rooms.py` (+209/−43): Cache-Infrastruktur
  (`DEFAULT_DISPLAYNAME_CACHE_TTL_SECONDS`, `DISPLAYNAME_CACHE_MAX_ENTRIES`,
  `displayname_cache_ttl()`, `clear_displayname_cache()`, `_cached_display_names()`,
  `_store_display_names()`), cache-fähiges `resolve_display_names()`,
  `collect_reply_ids()`/`fetch_reply_events()`/`apply_resolved_replies()` +
  Wrapper `resolve_replies()`, `get_last_messages()` bündelt Sender+Reply in einen
  Lookup, `get_unread_messages()` zweiphasig mit einem gebündelten Lookup.
- `test_iserv_mcp_server.py` (+234/−0): 8 neue Tests (Cache-Hit, nur fehlende IDs,
  Key pro base_url, TTL=0 deaktiviert, TTL-Ablauf, negatives Caching, O(1)-Bündelung
  in `get_unread_messages` und `get_last_messages`) + autouse-Fixture.
- `analysis/issue-22-plan.md`, `analysis/issue-22-live-check.py`,
  `analysis/issue-22-live-{before,after}.json`, dieser Report.
- `.gitignore`: `analysis/_base/` (Snapshot des Base-Commits für Vorher-Vergleich).

## 5. pytest-Ergebnis

```
python -m pytest test_iserv_mcp_server.py -v
→ 91 passed, 2 warnings in ~6.6–7.6 s   (Baseline vor der Änderung: 83 passed)
```

Zusätzlich: `python analysis/simulate_mcp_requests.py` → 21/21 checks passed
(homework-Pfad unverändert).

## 6. Live MCP-Mock-Abfragen (randomisierte Ports, Subprozess-Server)

Skript: `analysis/issue-22-live-check.py` (wiederverwendbar via `--server-dir`/`--label`).
Mock: `MockIservHandler` + Matrix-Endpunkte (`/iserv/messenger/authenticate`,
`/_matrix/client/v3/sync`, `/rooms/{id}/messages|members|event/{id}`,
`POST /iserv/messenger/api/lookup/account`) mit Request-Log und 50 ms Latenz/Request.
3 Räume: `!a:server` (ungenannt, Member alice+bob, 2 unread inkl. Reply),
`!b:server` ("Klasse 10a", 1 unread mit Reply), `!c:server` ("Team", 0 unread).

Rohdaten: `analysis/issue-22-live-before.json`, `analysis/issue-22-live-after.json`.

| Tool-Call | Lookups vorher | Lookups nachher | Requests vorher | Requests nachher | Wall vorher | Wall nachher |
|---|---|---|---|---|---|---|
| `unread_messages` (kalt) | 5 | **1** | 16 | 12 | 0.884 s | 0.693 s |
| `messages` [!a,!b] | 6 | **0** (Cache) | 20 | 14 | 1.112 s | 0.779 s |
| `unread_messages` (Wdh.) | 5 | **0** (Cache) | 16 | 11 | 0.900 s | 0.626 s |
| `list_rooms` | 1 | **0** (Cache) | 10 | 9 | 0.554 s | 0.494 s |
| `context` | 5 | **0** (Cache) | 16 | 11 | 0.868 s | 0.618 s |
| **Summe** | **22** | **1** | **78** | **57** | **4.318 s** | **3.210 s** |

Checks: `after`-Lauf 20/20 PASS, `before`-Lauf 16/16 PASS (Plausibilität:
Raumnamen "Alice A., Bob B." / "Klasse 10a", Displayname-Sender, aufgelöste
`reply_to` mit `event_id` + Sender, `unread_count == 3`, Sortierung, keine
Credentials/Tokens/Cookies in Ergebnissen). Maskierter Ergebnisvergleich
vorher↔nachher: identisch (einzige Ausnahme `last_message_sent_at`, das vom
Mock-Startzeitpunkt abhängt).

## 7. Timing-Tracking (Phasen, Wall-Zeit)

| Phase | Zeitraum (UTC) | Dauer |
|---|---|---|
| Analyse/Plan (Issue lesen, Code+Tests+Mock lesen, Baseline-pytest 83 passed, Plan-Datei) | 00:37:37 – ~00:45 | ~7 min |
| Implementierung + 8 neue Tests + Commit `1155b5b` (00:51:06Z) | ~00:45 – 00:51:06 | ~6 min |
| Live-Check-Skript + Läufe before/after (20/20 bzw. 16/16) | 00:51 – 00:53 | ~2 min |
| Verifikation (Ergebnisvergleich, pytest 91 passed, simulate 21/21, Report) | 00:53 – 00:56 | ~3 min |

Fachliche Messung (pro Tool-Call, siehe Tabelle oben): Lookup-POSTs 22 → 1
(−95 %), Upstream-Requests gesamt 78 → 57, Wall-Zeit der 5 Calls 4.318 s → 3.210 s
(−26 %; mit 150 ms RTT skaliert der Gewinn mit den 21 eingesparten Lookups auf ~3.2 s
reine Lookup-Zeit). Der erste `unread_messages`-Call mit 2 unread-Räumen macht
genau 1 Lookup-POST mit der vereinten ID-Menge `[@alice:server, @bob:server, @carol:server]`.

## 8. Akzeptanzkriterien (Issue #22) — Erfüllungsnachweis

1. **Wiederholte Aufrufe mit denselben Sender-IDs erzeugen keinen erneuten Lookup
   (Cache-Hit)** — erfüllt: 2. `unread_messages`-Call = 0 Lookup-POSTs; Live-Check
   "ACCEPTANCE: repeated unread_messages = 0 lookups" PASS; Unit-Tests
   `test_resolve_display_names_caches_results`, `..._fetches_only_missing_ids`,
   `..._expires_after_ttl`.
2. **Anzahl Lookup-Requests pro Call sinkt auf O(1) statt O(rooms)** — erfüllt:
   `unread_messages` mit 2 unread-Räumen: 5 → 1 Lookup-POST (Live), Unit-Test
   `test_get_unread_messages_bundles_all_lookups_into_one_post` (genau 1 POST mit
   vereinten IDs); `messages` mit 2 Räumen: 6 → 0 (Cache-Hits nach dem ersten Call).
3. **Ergebnisse unverändert; Tests grün** — erfüllt: maskierter Ergebnisvergleich
   vorher↔nachher identisch; pytest 91 passed (83 alt + 8 neu); simulate 21/21.

## 9. Offene Punkte / Out of Scope

- TTL default 300 s (env `ISERV_DISPLAYNAME_CACHE_TTL`); Displayname-Änderungen am
  Server werden bis zu einer TTL lang nicht gesehen — laut Issue gewollt.
- Reply-Event-GETs sind weiterhin O(R) pro Call (Issue #18), Login-Handshake pro
  Tool-Call (Issue #17), ein Sync pro room_id in `messages` (Issue #19) — eigene
  Issues, hier unverändert.
- Der Cache ist pro Prozess; ein Server-Neustart leert ihn (gewollt).
