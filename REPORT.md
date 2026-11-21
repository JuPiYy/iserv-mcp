# Bericht: HAR-Analyse, API-Dokumentation und `homework`-Tool

Branch: `feature/homework-tool` (Main wurde nicht angefasst; alle Änderungen
liegen ausschließlich in diesem Arbeitsverzeichnis).

## 1. Ausgangslage

Angehängt war eine Browser-Aufzeichnung (`are-intern.de.har`, 534 Requests,
9 Seiten): Anmeldung an iServ (`are-intern.de`) und anschließendes
Durchklicken durch das Aufgabenmodul (`/iserv/exercise/...`). Daraus sollten
(1) die HTTP-Kommunikation (Auth-Handshake + Aufgaben-Zugriff) verstanden und
dokumentiert, (2) die Dokumentation mit Python-Skripten/simulierten Anfragen
geprüft und (3) ein read-only MCP-Tool `homework` implementiert werden.

## 2. HAR-Analyse

Reproduzierbar mit `python analysis/extract_har.py` (schreibt eine redacted
Flow-Übersicht nach `analysis/flow_overview.txt`; Cookies, OAuth-Codes,
`state`-JWTs, Passwort und Benutzername werden geschwärzt).

### 2.1 Authentifizierungs-Handshake (4 HTTP-Schritte + Portal-Abruf)

```
GET  /iserv/auth/login?_target_path=<urlkodierte authorize-URL>  -> 200 Login-Formular
POST /iserv/auth/login (Form: _username, _password, _remember_me=on) -> 302 /iserv/auth/auth?...
GET  /iserv/auth/auth?_iserv_app_url&client_id&nonce&redirect_uri&response_type=code&scope&state
                                                                    -> 200 HTML mit <meta refresh> auf redirect_uri?state&code
GET  /iserv/app/authentication/redirect?state=...&code=...          -> 302 /iserv/ + Set-Cookie IServSession/IServSAT/IServSATId
GET  /iserv/                                                        -> 200 Portal
```

Wesentliche Details (alle in `docs/iserv-web-api.md` dokumentiert):

- `_target_path` der Login-URL ist selbst die **Authorization-URL**
  (`/iserv/auth/auth`) mit `client_id` (UUID des Web-UI-Clients), `nonce`,
  `redirect_uri=https://<host>/iserv/app/authentication/redirect`,
  `response_type=code`, `scope=openid uuid iserv:session-id iserv:web-ui
  iserv:2fa:configuration iserv:access-groups` und `state` (ES256-JWT mit
  `redirect_url`, `nonce`, `iss`, `exp`, ...).
- Der Schritt `GET /iserv/auth/auth` antwortet **nicht** mit HTTP-Redirect,
  sondern mit einer HTML-Seite, die per `<meta http-equiv="refresh"
  content="0;url=...redirect?state&code">` weiterleitet. HTTP-Clients wie
  `requests` folgen dem nicht automatisch — die URL muss per Regex
  `url=([^"'\s>]+)` extrahiert und manuell aufgerufen werden (genau das macht
  die bestehende `login()` in `iserv_messenger_rooms.py`).
- Cookies: Auth-Zwischenschritt `IServAuthSID`/`IServAuthSession`/
  `IServAuthRemember` (Pfad `/iserv/auth`), danach die eigentliche Web-Session
  `IServSession`, `IServSAT`, `IServSATId` (Pfad `/iserv`, `Secure`, `HttpOnly`,
  `SameSite=None`) — gesetzt vom `redirect`-Endpunkt. Erfolgsmerkmal:
  mindestens eines dieser drei Cookies ist gesetzt.
- Fehlschlag: POST liefert `200` mit dem Text `Anmeldung fehlgeschlagen`.

### 2.2 Aufgabenmodul (`/iserv/exercise`)

Alle Zugriffe sind einfache **GET-Requests mit den Session-Cookies**; die
Inhalte stecken im serverseitig gerenderten HTML (kein JSON-API beobachtet):

| Endpunkt | Bedeutung |
|---|---|
| `GET /iserv/exercise/enter` | 302 → `/iserv/exercise` |
| `GET /iserv/exercise` | aktuelle Aufgaben (Liste `table#crud-table`; in der Aufzeichnung leer → `table-empty`) |
| `GET /iserv/exercise/past/exercise` | vergangene Aufgaben (6 Zeilen) |
| `GET /iserv/exercise/past/exercise/show/{id}` | Detailseite (z. B. `/show/412`, `/show/1006`) |
| `GET /iserv/exercise/show/{id}` | Detail aktiver Aufgaben (in Aufzeichnung nicht aufgerufen; Link steht in der Listen-Zeile) |
| `GET .../exercise.csv?sort[by]=...&sort[dir]=...` | CSV-Export (nur verlinkt beobachtet) |
| `GET /iserv/fs/file/exercise-dl/{fileId}/{name}` | Anhang öffnen |
| `GET /iserv/fs/download/exercise-dl/{fileId}/{name}` | Anhang herunterladen |

Query-Filter der Listen: `filter[search]` (Titelsuche) und `filter[tag][]`
(Tag-IDs aus dem `<select name="filter[tag][]">` der Seite, plus `__any` /
`__none`).

DOM-Merkmale der Liste (pro `<tr>`): Aufgaben-Link `.../show/{id}`,
Abgabetermin als `td.iserv-admin-list-field-date` mit `data-sort="YYYYMMDDHHMMSS"`
und maschinenlesbar `<span class="timeAgo" data-date="2026-10-23T09:35:00+02:00">`;
weitere Spalten: Status-Icon (`title="Vergangen"`), Rückmeldungen, Tags
(`div.tags-width`, `keine` = leer).

DOM der Detailseite (Panels mit `h3.panel-title`): „Rückmeldungen der
Lehrkraft“ (Dateitabelle Name/Größe mit `exercise-dl`-Links),
„Aufgabe - {Titel}“ (Status-Alert, Beschreibung in `div.text-break-word`,
Meta-Tabelle `Erstellt von`/`Starttermin`/`Abgabetermin`, Tags als
`a.exercise-tag`, eigene Anhänge), „Abgabe“ (Status in `div.alert`).

## 3. API-Dokumentation

`docs/iserv-web-api.md` — detailliert, mit redacted Beispielen, Cookie-Tabelle,
OAuth-Parameter-Tabelle, `state`-JWT-Struktur, Endpunkt-Tabelle, DOM-Spezifikation
und Python-Client-Skizze.

## 4. Validierung der Dokumentation (Python + simulierte Anfragen)

- `analysis/mock_iserv.py` — lokaler Mock-iServ (nur 127.0.0.1), der exakt die
  dokumentierten Endpunkte/DOM-Strukturen implementiert (synthetische Daten),
  inkl. Cookie-Prüfung und Meta-Refresh-Flow.
- `analysis/validate_api_docs.py` — führt den dokumentierten Handshake Schritt
  für Schritt mit `requests` aus (Status-Codes, Location, Set-Cookie-Namen,
  Meta-Refresh, OAuth-Parameter) und ruft dann Listen/Detail/Filter ab; danach
  zusätzlich der echte Client `iserv_homework` gegen den Mock.
  **Ergebnis: 41/41 Checks bestanden.**
- Zusätzlich wurde der Parser direkt gegen die echten HAR-Seiten geprüft
  (Listen- und Detail-Parsing liefern korrekte IDs, Titel, UTC-Zeitstempel,
  Tags, Anhänge, Abgabestatus).

## 5. Implementierungsplan (vor der Umsetzung erstellt)

1. Neues Modul `iserv_homework.py` (analog `iserv_messenger_rooms.py`):
   stdlib-`html.parser`-basierter Mini-DOM, Parser für Listen- und
   Detailseiten, `fetch_exercise_list`/`fetch_exercise_detail`/`get_homework`
   (Status current/past/all, serverseitige Filter `filter[search]` und
   `filter[tag][]` mit Tag-Namen→ID-Auflösung über das Filter-Select,
   Sortierung nach `due_date` absteigend, `limit`, optional Detail-Merge).
   Zeitstempel wie überall im Server: ISO-8601 UTC mit `Z`.
2. `iserv_mcp_server.py`: neues `web_authenticated_session()` (nur Web-Login,
   kein Matrix-Token — damit `homework` auch ohne Messenger funktioniert) und
   neues Tool **`homework`** (`status`, `search`, `tag`, `include_details`,
   `limit`) gemäß Konventionen: englischer Docstring, deutsche strukturierte
   Fehler `{"error": {"code", "message"}}`, keine Credentials im Ergebnis.
3. Tests in `test_iserv_mcp_server.py` (Parser, Tool mit Fake-Session,
   Parameter-/Fehlerfälle, E2E über lokalen HTTP-MCP-Server + Mock-iServ).
4. `analysis/simulate_mcp_requests.py`: simulierte MCP-Anfragen (initialize,
   tools/list, tools/call) gegen lokalen Server + Plausibilitätsprüfung.
5. Doku aktualisieren (README, API_DOCUMENTATION), Bericht + PR-Draft,
   Branch committen und pushen.

## 6. Implementierung

- `iserv_homework.py` — siehe Plan. Parser-Härtung gegen echtes Markup:
  Datei-Zeilen werden pro `<tr>` genau einmal erfasst (Dropdown-„Öffnen“-
  Links nicht doppelt), Größe = `td` nach der Namens-`td`, Abgabe-Status
  aus dem `div.alert` im „Abgabe“-Panel.
- `iserv_mcp_server.py` — `web_authenticated_session()` und
  `@mcp.tool(name="homework")`; `instructions` ergänzt. Fehler-Codes:
  `invalid_status`, `invalid_search`, `invalid_tag`, `invalid_include_details`,
  `invalid_limit` plus die gemeinsamen (`missing_*`, `invalid_iserv_url`,
  `authentication_error`, `upstream_error`).

## 7. Gefundene Fehler in der Kette und deren Behebung (mit erneutem Test)

1. **Mock: `Secure`-Cookie-Attribut über plain HTTP** — Session-Cookies wurden
   vom Client nicht gesendet → Handshake schlug fehl. behoben (Mock ohne
   `Secure`), danach 32/32.
2. **Mock: doppelt escaped `&amp;` in der Meta-Refresh-URL** → `code`-Param
   nicht dekodierbar. behoben.
3. **`web_authenticated_session` fing `ValueError` aus dem `with`-Body** und
   meldete fälschlich `invalid_iserv_url` statt `invalid_tag`. behoben durch
   Umstrukturierung (nur Setup-Fehler werden im Context-Manager gemappt).
4. **Parser gegen echte HAR-Seiten**: doppelte Datei-Einträge („Öffnen“),
   falsche Größen-Spalte, Abgabe-Text mit Formular-Rauschen. behoben und gegen
   die echten Seiten verifiziert.
5. **Tests**: `requests` merged mehrere `Set-Cookie`-Header; FastMCP liefert
   ein Content-Block pro Listenelement (bei 1 Element nur einer); pydantic
   fängt falsche Typen vor der Tool-Funktion ab (`ToolError`). Tests entsprechend
   angepasst (Typfehler → Schema-Test, Wertefehler → strukturierte Codes).
6. **E2E**: `StreamableHTTPSessionManager` kann pro Prozess nur einmal laufen →
   E2E-Test startet den MCP-Server als echten Subprozess gegen den Mock-iServ
   (realer Handshake über HTTP). Außerdem blockierte eine ungeöffnete
   `stdout=PIPE` des Subprozesses diesen — Logs gehen jetzt in eine Datei.

## 8. Testergebnisse (final)

- `python -m pytest test_iserv_mcp_server.py` → **83 passed** (21 neue
  homework-Tests, inkl. E2E: echter MCP-Server-Prozess + Mock-iServ +
  MCP-over-HTTP: initialize, tools/list, 6× tools/call mit Plausibilitäts-
  asserts, 401 ohne Token).
- `python analysis/validate_api_docs.py` → **41/41**.
- `python analysis/simulate_mcp_requests.py` → **21/21** Plausibilitäts-Checks,
  Exit-Code 0.

## 9. Dateien

```
docs/iserv-web-api.md              neue API-Dokumentation (Handshake + Exercise)
iserv_homework.py                  neuer Client (Parser + Fetch + get_homework)
iserv_mcp_server.py                web_authenticated_session() + Tool "homework"
test_iserv_mcp_server.py           +21 Tests (Parser, Tool, Fehler, E2E)
analysis/extract_har.py            HAR -> redacted Flow-Übersicht
analysis/flow_overview.txt         redacted Übersicht der Aufzeichnung
analysis/mock_iserv.py             lokaler Mock-iServ + synthetische Fixtures
analysis/validate_api_docs.py      Doku-Validierung (41 Checks)
analysis/simulate_mcp_requests.py  simulierte MCP-Anfragen (21 Checks)
README.md, API_DOCUMENTATION.md    Tool-Tabellen/Doku ergänzt
REPORT.md, PR_DRAFT.md             dieser Bericht, PR-Entwurf
```

Raw-Seiten aus dem HAR wurden **nicht** committet ( personenbezogene Inhalte);
die Flow-Übersicht ist geschwärzt.
