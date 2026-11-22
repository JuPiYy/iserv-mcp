# Issue #17 — Plan: Session-Cache für Web-Login + Matrix-Token

Branch: `perf/issue-17-session-cache` (Basis: 9b2529e)
Worktree: `C:\Users\Josef.JOSEF\Code\iserv-mcp\.sessions\issue-17`

## 1. Problem

Jeder MCP-Tool-Call baut eine komplett neue `requests.Session` auf und führt den
kompletten Login-Handshake erneut aus:

- `authenticated_session()` in `iserv_mcp_server.py` (ca. Zeile 209): neue
  `requests.Session()`, dann `login()` + `authenticate_messenger()`.
- `web_authenticated_session()` in `iserv_mcp_server.py` (ca. Zeile 248): neue
  `requests.Session()` + `login()`.
- `login()` in `iserv_messenger_rooms.py` (ca. Zeile 110): GET Login-Formular,
  POST Login, GET `/iserv/` → 302 → GET `/iserv/auth/auth`, Meta-Refresh-URL
  manuell folgen (GET redirect → 302 → GET `/iserv/`), danach Cookie-Check —
  zusammen mit `POST /iserv/messenger/authenticate` sind das **8 fixe
  Upstream-Requests pro Tool-Call** (im Mock messbar: 7 Requests, real laut HAR
  inkl. zusätzlicher Redirects 8), bevor überhaupt gearbeitet wird.

Realbeleg aus dem Issue: Login-POST allein ~7,2 s auf dem echten Server → jeder
Tool-Call > 10 s nur für Anmeldung. Simuliert (150 ms RTT): ~1,2 s pro Call nur
Setup, z. B. `download_media` 1,40 s gesamt für 9 Requests.

## 2. Betroffene Code-Stellen

| Datei | Stelle | Änderung |
|---|---|---|
| `iserv_mcp_server.py` | `authenticated_session()` (~Z. 209-243) | Cache statt neuer Session pro Call |
| `iserv_mcp_server.py` | `web_authenticated_session()` (~Z. 246-291) | Cache statt neuer Session pro Call |
| `iserv_mcp_server.py` | neu: `_SessionState`, `_get_session_state()`, `_ReauthSession`, `_reauthenticate()`, `reset_session_cache()`, TTL-Env `ISERV_SESSION_CACHE_TTL` | Session-Cache + 401-Re-Auth + Connection-Pooling |
| `analysis/mock_iserv.py` | `make_mock_server()`, Handler | Request-Log (`server.request_log`), Matrix-/Messenger-Endpunkte (`/iserv/messenger/authenticate`, `/_matrix/...`), Flags `expire_tokens`/`web_expire` zum 401-Test |
| `test_iserv_mcp_server.py` | neu: autouse-Fixture `_reset_iserv_session_cache` + neue Cache-Tests | Test-Isolation + Abdeckung der Akzeptanzkriterien |
| `analysis/issue-17-live-check.py` | neu | wiederverwendbarer Live-MCP-Check auf randomisierten Ports |

## 3. Umsetzungsschritte

1. **Cache-Kern in `iserv_mcp_server.py`** (modulglobal, per Prozess):
   - `_SessionState`: `base_url, username, password, session, auth (dict|None), created, expires, cached`.
   - Cache-Key: `(base_url, username, password)` — ein einzelner Eintrag
     (`_session_cache_entry`), geschützt durch `threading.Lock`
     (FastMCP führt sync Tools in Thread-Pool aus).
   - TTL: Env `ISERV_SESSION_CACHE_TTL` (Sekunden, Default **1800** = 30 min,
     `<= 0` deaktiviert den Cache → alte Verhalten: frische Session pro Call,
     `close()` am Ende). Messung mit `time.monotonic()`.
   - `_get_session_state(base_url, username, password, need_matrix=...)`:
     gültigen Eintrag wiederverwenden (bei `need_matrix` und web-only Eintrag:
     nur `authenticate_messenger` nachziehen — Web-Login bleibt erhalten);
     sonst `requests.Session()` (einmalig → **Connection-Pooling** der
     Session/Adapter), `session.headers.update(User-Agent)`, `login(...)`,
     optional `authenticate_messenger(...)`. Setup läuft unter dem Lock, damit
     parallele Calls nicht doppelt einloggen. Fehler beim Setup werden nicht
     gecacht und schließen die Session.
   - **Wichtig für Tests:** `requests.Session()`, `login` und
     `authenticate_messenger` werden zur Laufzeit über die Modul-Globalen
     aufgerufen (`monkeypatch.setattr(iserv_mcp_server.requests, "Session", ...)`
     bzw. `monkeypatch.setattr(iserv_mcp_server, "login", ...)` greifen).
   - `reset_session_cache()` (public): leert den Cache und schließt die
     Session — für Test-Fixture und Betrieb.
2. **401-Re-Auth (einmalig):** `_ReauthSession` — Proxy um die gecachte Session
   (`__getattr__`-Delegation, explizite `get`/`post`): Antwort mit
   `status_code == 401` → `_reauthenticate()` (nur Token-Refresh via
   `authenticate_messenger` wenn die Anfrage ein `Authorization`-Header hatte
   und bereits ein Token vorlag; sonst kompletter `login()` + ggf. Token-Refresh;
   `state.auth` wird **in place** aktualisiert, damit `matrix_headers(auth)` den
   neuen Token nutzt) → Request **einmalig** mit neuem `Authorization`-Header
   wiederholen. Danach keine weitere Wiederholung (kein Loop).
3. **Context-Manager umbauen** (Verhalten/Error-Mapping exakt erhalten):
   - `authenticated_session()`: setup + yield in einem try; Mapping bleibt:
     `IservMcpError` → re-raise, `ValueError` → `invalid_iserv_url`,
     `RuntimeError` → `authentication_error`, `requests.RequestException` →
     `upstream_error`. `session.close()` nur wenn **nicht** gecacht
     (TTL <= 0). `normalize_host` in den try aufnehmen (ValueError →
     `invalid_iserv_url`, wie in der Web-Variante dokumentiert).
   - `web_authenticated_session()`: Setup-try (RuntimeError →
     `authentication_error`, RequestException → `upstream_error`) und
     yield-try (RequestException → `upstream_error`) wie bisher getrennt, damit
     `ValueError` aus dem Body (unbekannter Tag → `invalid_tag`) unverändert
     durchgereicht wird. `close()` nur wenn nicht gecacht.
   - Beide yield-en jetzt den `_ReauthSession`-Proxy; `authenticated_session`
     yield-et `(proxy, state.auth, base_url)`.
4. **Mock erweitern** (`analysis/mock_iserv.py`, rein additiv):
   - `server.request_log: list[(method, path, status)]` (in `_send` appenden),
     `server.token_epoch`, `server.expire_tokens`, `server.web_expire`.
   - `POST /iserv/messenger/authenticate` → JSON `{access_token:
     mock-access-token-<epoch>, user_id, home_server}` (401 ohne Web-Session;
     setzt `web_expire=False`, bumpt epoch).
   - `GET /_matrix/client/v3/sync`, `.../rooms/{id}/messages` (Pagination: ab
     2. Seite leer), `.../members`, `.../event/{id}`, `POST
     /iserv/messenger/api/lookup/account`, `GET /_matrix/media/v3/download/...` —
     Matrix-Requests ohne gültigen Bearer-Token → **401** `M_UNKNOWN_TOKEN`.
   - `web_expire=True` → `_authenticated()` ignoriert Cookies; `_require_auth`
     antwortet dann mit **401** statt Redirect (nur wenn Flag gesetzt).
   - Erfolgreiches POST-Login setzt `web_expire=False` (neue Cookies).
5. **Tests** (`test_iserv_mcp_server.py`):
   - autouse-Fixture `_reset_iserv_session_cache` (ruft
     `iserv_mcp_server.reset_session_cache()` vor/nach jedem Test) —
     bestehende Testfunktionen bleiben unverändert und grün.
   - Neue Tests: (a) zweiter `authenticated_session`-Aufruf nutzt gecachte
     Session (login/authenticate je 1×), (b) TTL-Ablauf erzwingt Re-Login,
     (c) 401 → einmalige Re-Auth + Retry, (d) `ISERV_SESSION_CACHE_TTL=0` →
     alter Modus (neue Session, close am Ende), (e) Web-Only-Cache wird von
     Messenger-Call mitgenutzt (nur 1 Login, 1 authenticate).
6. **Live-Check** `analysis/issue-17-live-check.py`:
   - `make_mock_server(0)` (random Port), MCP-Server als Subprocess
     (`ISERV_URL` auf Mock, `MCP_PORT` random, `MCP_TLS_ENABLED=false`),
     Warten bis `/mcp` antwortet, dann echte MCP-Calls über
     `streamablehttp_client`: `context → list_rooms → messages →
     unread_messages → homework → download_media → context`.
   - Pro Call: Wall-Zeit (`time.perf_counter`) + Delta des Mock-Request-Logs
     (Gesamt-Requests, `/iserv/auth/login`, `/iserv/messenger/authenticate`,
     401er) + Plausibilitäts-Checks der Ergebnisse.
   - Re-Auth-Phase: `mock.expire_tokens = True; mock.web_expire = True` →
     nächster `messages`-Call muss trotzdem plausible Ergebnisse liefern und im
     Log **genau einmal** Re-Login + Re-Auth zeigen.
   - TTL-Phase: zweite Server-Instanz mit `ISERV_SESSION_CACHE_TTL=1`, zwei
     `homework`-Calls mit 1,5 s Pause → 2 Logins im Log.
   - Messung **vorher** (Base 9b2529e, via `git show` nach `analysis/_base_src/`
     extrahiert) vs. **nachher** (Branch): `--server-dir` + `--label` +
     JSON-Output `analysis/issue-17-live-results-<label>.json`.

## 4. Risiken

- **Test-Isolation:** modulglobaler Cache überdauert Tests → autouse-Fixture
  resettet. Ohne Fixture würden `_install_real_session_backend`-Tests alte
  Fake-Sessions cachen. (Root-Cause-Planung, siehe unten.)
- **Monkeypatch-Kompatibilität:** `login`/`authenticate_messenger`/
  `requests.Session` müssen zur Laufzeit über Modul-Globale aufgelöst werden.
- **Auth-Dict-Referenz:** `matrix_headers(auth)` liest `auth['access_token']`
  pro Request → bei Re-Auth `state.auth` in place mutieren, nicht ersetzen.
- **401-Retry bei Fake-Responses:** Test-Fakes haben kein `status_code` →
  `getattr(response, "status_code", None) == 401` (nie wahr beim Fake).
- **Rekursion/Deadlock:** Setup/Re-Auth laufen auf der **rohen** Session (nicht
  dem Proxy) und `_reauthenticate` nimmt den Lock nur, wenn `_get_session_state`
  ihn nicht hält (nie verschachtelt).
- **TTL=0:** exakt das alte Verhalten (frische Session, close in `finally`).
- **Credentials:** Cache liegt nur im Prozess-Speicher; Tool-Ergebnisse bleiben
  token-/cookie-frei (bestehende Leak-Tests decken das ab).

## 5. Testplan

- `python -m pytest test_iserv_mcp_server.py -v` — alle bestehenden 83 Tests
  + neue Cache-Tests grün.
- `python analysis/issue-17-live-check.py --label base --server-dir analysis/_base_src`
  und `--label patched` (Default: Worktree) — Akzeptanzkriterien prüfen:
  1. Aufeinanderfolgende Calls innerhalb der TTL: **keine** weiteren
     `/iserv/auth/login`-Requests im Mock-Log (patched: genau 1 Handshake
     gesamt; base: 1 Handshake pro Call).
  2. 401 (abgelaufene Session) → automatisch **einmalig** re-authentifiziert,
     Call liefert trotzdem plausible Ergebnisse.
  3. Tool-Schemas/-Ergebnisse unverändert (bestehende Tests + Plausibilität im
     Live-Check), weiterhin read-only, keine Credentials in Ergebnissen.

## 6. Timing-Messung

- Phasen-Tracking mit `time.perf_counter()` über die gesamte Arbeit
  (Analyse/Plan, Implementierung, Tests, Live-Checks) → Report.
- Fachliche Messung: pro Tool-Call **Anzahl Upstream-Requests** (Mock-Log-Delta)
  und **Wall-Zeit** (perf_counter um den MCP-Call), vorher (Base 9b2529e) vs.
  nachher (Branch), jeweils gleicher Call-Verlauf gegen denselben Mock.

## 7. Fehler-Loops / Root-Cause-Analysen (tatsächlicher Ablauf)

1. **Live-Check #1 (patched): `context`/`list_rooms` lieferten `invalid_iserv_url`/`upstream_error`.**
   Root cause: Der Mock routete `/_matrix/*` erst durch den Web-Cookie-Gate
   (`_require_auth`). Die Session-Cookies haben `Path=/iserv` und werden für
   `/_matrix/...` nicht gesendet → 302 → Login-Seite (200 HTML) →
   `response.json()` schlug fehl. Korrektur: `/_matrix/*` wird VOR dem
   Cookie-Gate geroutet und nur per Bearer-Token geprüft (`_require_matrix_token`),
   wie die echte Homeserver-API.
2. **Live-Check #2: `POST /iserv/messenger/api/lookup/account` lieferte 401 und
   löste dadurch versehentlich komplette Re-Logins aus.**
   Root cause: Der Client sendet für diesen iServ-Endpunkt KEIN
   `Authorization`-Header (Authentifizierung läuft über die Web-Cookies,
   `Path=/iserv`), der Mock prüfte aber den Matrix-Token. Korrektur: Lookup
   prüft `_authenticated()` (Cookies). Side effect bestätigt: Der 401-Pfad
   griff korrekt (einmalig re-login + retry), verschwand aber nach dem Fix im
   Happy Path.
3. **`context` lieferte `unread_count=0` statt 2.**
   Root cause: Mock-Sync-Timeline war newest-first; die `m.fully_read`-Marker-
   Logik des Clients nimmt chronologische Reihenfolge (älteste zuerst) an.
   Korrektur: `sync_payload()` liefert die Timeline aufsteigend sortiert;
   Marker = älteste Event-ID → 2 ungelesene Nachrichten.
4. **Live-Check-Skript: AC1b las nach dem Akkumulieren der Calls alle Phasen
   mit (Exit 1 bei `patched`).** Root cause: `rec.calls.clear()` wurde entfernt,
   damit die JSON-Reports alle Phasen enthalten; der Check filterte nicht nach
   Phase. Korrektur: Filter `phase == "ttl"`. Danach 18/18 PASS.

Ergebnis: keine Code-Fehler in der Server-Implementierung selbst; alle Loops
lagen in der Mock-Infrastruktur bzw. im Check-Skript.
