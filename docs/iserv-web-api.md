# iServ Web-API: Authentifizierungs-Handshake und Aufgabenmodul (Exercise)

Diese Dokumentation beschreibt, wie ein Browser (bzw. ein programmatischer
Client) mit einer iServ-Instanz kommuniziert, um

1. einen **Authentifizierungs-Handshake** durchzuführen (Login + OAuth2/OIDC-
   App-Session), und
2. anschließend auf das **Aufgabenmodul** (`/iserv/exercise`) zuzugreifen.

Sie wurde aus einer Browser-Aufzeichnung (HAR, `are-intern.de.har`:
Anmeldung eines Benutzers, danach Navigation durch das Aufgabenmodul mit
mehreren Aufgaben-Detailseiten) rekonstruiert und mit simulierten Anfragen
gegen einen lokalen Mock-Server verifiziert (`scripts/validate_api_docs.py`).

Alle Beispiele unten sind **redacted** — echte Cookie-Werte, `code`-Parameter
und `state`-JWTs wurden gekürzt. Die Struktur (Namen, Pfade, Parameter,
Header, DOM-Merkmale) ist vollständig.

---

## 1. Überblick

| Ebene | Basis | Mechanismus |
|---|---|---|
| Web-Session | `https://<host>/iserv/...` | HTTP-Cookies (`IServSession`, `IServSAT`, `IServSATId`) nach dem Login-Handshake |
| Auth-Handshake | `/iserv/auth/login`, `/iserv/auth/auth`, `/iserv/app/authentication/redirect` | Form-Login + OAuth2/OIDC-artiger Authorization-Code-Flow mit `state`-JWT |
| Messenger (Matrix) | `/iserv/messenger/authenticate`, `/_matrix/...` | POST nach dem Web-Login liefert `access_token` (Bearer) — siehe `docs/mcp-tools.md` |
| Aufgabenmodul | `/iserv/exercise/...` | einfache cookie-authentifizierte **GET**-Requests, Antworten sind serverseitig gerenderte **HTML**-Seiten (kein JSON-API für Listen/Detail beobachtet); zusätzlich CSV-Export |

Basis-URL im Beispiel: `https://are-intern.de`. Alle iServ-Pfade liegen unter
dem Präfix `/iserv`.

---

## 2. Authentifizierungs-Handshake

Der Handshake besteht aus **vier HTTP-Schritten** plus einem abschließenden
Abruf der Startseite. Schematisch:

```
GET  /iserv/auth/login?_target_path=<urlkodierte authorize-URL>     -> 200 Login-Formular
POST /iserv/auth/login?_target_path=...   (Form: _username,_password) -> 302 /iserv/auth/auth?...
GET  /iserv/auth/auth?...                                             -> 200 HTML mit <meta refresh> auf redirect_uri?state&code
GET  /iserv/app/authentication/redirect?state=...&code=...            -> 302 /iserv/  + Set-Cookie IServSession/IServSAT/IServSATId
GET  /iserv/                                                          -> 200 Portal (mit Cookies authentifiziert)
```

### Schritt 0: Login-Seite laden (Ziel-URL steht in `_target_path`)

Ein nicht authentifizierter Aufruf von `/iserv/` wird auf die Login-Seite
umgeleitet. Die Login-URL enthält den Parameter `_target_path`, der selbst
die (URL-kodierte) **Authorization-URL** des iServ-eigenen OAuth2/OIDC-Flows
ist:

```
GET /iserv/auth/login?_target_path=/iserv/auth/auth?_iserv_app_url%3D%2Fiserv%2F%26client_id%3D...%26...
```

 Dekodiert lautet `_target_path`:

```
/iserv/auth/auth?_iserv_app_url=/iserv/
  &client_id=4ccb5a7e-1155-4d4e-94a0-3187ecf27f67
  &nonce=459f0e87-4d9b-40db-a5ef-c8975e6207ac
  &redirect_uri=https%3A//are-intern.de/iserv/app/authentication/redirect
  &response_type=code
  &scope=openid%20uuid%20iserv%3Asession-id%20iserv%3Aweb-ui%20iserv%3A2fa%3Aconfiguration%20iserv%3Aaccess-groups
  &state=eyJ0eXAiOiJKV1QiLCJhbGciOiJFUzI1NiIsImtpZCI6IjEifQ....
```

| Parameter | Bedeutung |
|---|---|
| `_iserv_app_url` | Pfad der iServ-App (`/iserv/`) |
| `client_id` | UUID des Web-UI-Clients (pro Installation konstant, hier `4ccb5a7e-…`) |
| `nonce` | Zufalls-UUID, wird im `state`-JWT gespiegelt |
| `redirect_uri` | `https://<host>/iserv/app/authentication/redirect` |
| `response_type` | immer `code` |
| `scope` | `openid uuid iserv:session-id iserv:web-ui iserv:2fa:configuration iserv:access-groups` |
| `state` | ES256-signiertes JWT (siehe unten) |

Der `state`-JWT (Header `{"typ":"JWT","alg":"ES256","kid":"1"}`) hat z. B.
folgendes Payload:

```json
{
  "redirect_url": "https://are-intern.de/iserv/",
  "nonce": "459f0e87-...",
  "admin": false,
  "iss": "https://are-intern.de/iserv/",
  "exp": 1803074445,
  "nbf": 1795298385,
  "iat": 1795298445,
  "sid": ""
}
```

Antwort: `200 text/html` — die Login-Seite mit dem Formular
`<form id="login-form" method="post">`.

**Wichtig für Clients:** Man muss `_target_path` nicht selbst konstruieren.
Reicht man es nicht mit, funktioniert der gleiche Flow; der Server hängt die
Authorization-URL dann an den Portal-Abruf an (siehe Schritt "Portal-Abruf"
und die Meta-Refresh-Auswertung in `iserv_mcp.messenger.login()`).

### Schritt 1: Credentials per Form-POST senden

```
POST /iserv/auth/login?_target_path=<wie oben>
Content-Type: application/x-www-form-urlencoded
Cookie: IServAuthSID=...; IServAuthSession=...

_username=<benutzername>&_password=<passwort>&_remember_me=on
```

Antwort bei Erfolg: **`302 Found`**

```
Location: /iserv/auth/auth?_iserv_app_url=/iserv/&client_id=...&nonce=...&redirect_uri=...&response_type=code&scope=...&state=...
Set-Cookie: IServAuthRemember=<wert>; expires=...; Max-Age=2678400; path=/iserv/auth; secure; httponly; samesite=lax
Set-Cookie: IServAuthSession=<neuer wert>; path=/iserv/auth; secure; httponly; samesite=lax
```

Bei **fehlgeschlagener Anmeldung** liefert der POST statt einer Umleitung
eine `200`-Seite, deren HTML den Text `Anmeldung fehlgeschlagen` enthält
(dieser Text wird vom MCP-Server als Fehler erkannt).

### Schritt 2: Authorization-Endpunkt aufrufen

Der `Location`-Header aus Schritt 1 wird per GET aufgerufen (das ist der
iServ-eigene Authorization-Endpunkt — ein OAuth2/OIDC-Authorize mit den
Parametern aus der Tabelle oben):

```
GET /iserv/auth/auth?_iserv_app_url=/iserv/&client_id=...&nonce=...&redirect_uri=...&response_type=code&scope=...&state=...
Cookie: IServAuthSID=...; IServAuthRemember=...; IServAuthSession=...
```

Antwort: **`200 text/html`** — eine Zwischenseite, die per
**Meta-Refresh** (kein HTTP-Redirect!) auf die `redirect_uri` weiterleitet:

```html
<meta http-equiv="refresh" content="0;url=https://are-intern.de/iserv/app/authentication/redirect?state=eyJ0eXAi...&amp;code=SDhmam9Y...%3D">
```

Außerdem wird gesetzt:

```
Set-Cookie: IServAuthSID=<wert>; expires=...; Max-Age=2678400; path=/iserv/auth; secure; httponly; samesite=lax
```

**Wichtig:** HTTP-Clients wie `requests` folgen Meta-Refresh **nicht**
automatisch. Der `url=`-Parameter muss per Regex aus dem HTML extrahiert und
manuell per GET aufgerufen werden (genau so macht es `login()` in
`src/iserv_mcp/messenger.py`: `re.search(r"url=([^\"'\s>]+)", html)`).

### Schritt 3: Code an der redirect_uri einlösen

```
GET /iserv/app/authentication/redirect?state=<state>&code=<code>
```

Antwort: **`302 Found`** zur Portal-Startseite, dabei werden die
eigentlichen Web-Session-Cookies gesetzt:

```
Location: https://are-intern.de/iserv/
Set-Cookie: IServSession=<wert>; Path=/iserv; Secure; HttpOnly; SameSite=None
Set-Cookie: IServSAT=<wert>; Path=/iserv; Secure; HttpOnly; SameSite=None
Set-Cookie: IServSATId=<wert>; Path=/iserv; Secure; HttpOnly; SameSite=None
```

### Schritt 4: Authentifizierte Requests

Ab jetzt genügen die Cookies. Beispiel:

```
GET /iserv/
Cookie: IServSession=...; IServSAT=...; IServSATId=...
```

Antwort: `200 text/html` (Portal/Dashboard, ca. 30 kB).

### Cookie-Übersicht

| Cookie | gesetzt in | Pfad | Attribute | Zweck |
|---|---|---|---|---|
| `IServAuthSID` | GET `/iserv/auth/auth` | `/iserv/auth` | Secure, HttpOnly, SameSite=Lax | Auth-Zwischensession |
| `IServAuthSession` | GET/POST `/iserv/auth/login` | `/iserv/auth` | Secure, HttpOnly, SameSite=Lax | Auth-Zwischensession |
| `IServAuthRemember` | POST `/iserv/auth/login` (bei `_remember_me=on`) | `/iserv/auth` | Secure, HttpOnly, SameSite=Lax, Max-Age=2678400 (31 Tage) | Remember-Me |
| `IServSession` | GET `/iserv/app/authentication/redirect` | `/iserv` | Secure, HttpOnly, SameSite=None | **eigentliche Web-Session** |
| `IServSAT` | GET `/iserv/app/authentication/redirect` | `/iserv` | Secure, HttpOnly, SameSite=None | Session-Auth-Token der App |
| `IServSATId` | GET `/iserv/app/authentication/redirect` | `/iserv` | Secure, HttpOnly, SameSite=None | zugehörige Session-ID |

Erkennungsmerkmal einer erfolgreichen Anmeldung: mindestens eines der
Cookies `IServSAT`, `IServSATId`, `IServSession` ist gesetzt (so prüft es
auch der MCP-Server).

### Handshake aus Client-Sicht (Python/`requests`)

```python
session = requests.Session()
session.get(f"{base}/iserv/auth/login", timeout=20)                      # Formular + Auth-Cookies
r = session.post(f"{base}/iserv/auth/login", data={"_username": user,
                   "_password": pw, "_remember_me": "on"}, allow_redirects=True)
# r landet auf /iserv/auth/auth?... (200) ODER direkt auf /iserv/ mit Meta-Refresh
home = session.get(f"{base}/iserv/", allow_redirects=True)
m = re.search(r"url=([^\"'\s>]+)", home.text)                             # Meta-Refresh auslesen
if m:
    session.get(urljoin(home.url, m.group(1).replace("&amp;", "&")), allow_redirects=True)
# jetzt sind IServSession/IServSAT/IServSATId gesetzt
```

Fehlerfälle: `Anmeldung fehlgeschlagen` im HTML → falsche Credentials;
fehlende Session-Cookies danach → abweichender Login (SSO/2FA/CAPTCHA).

---

## 3. Aufgabenmodul (`/iserv/exercise`)

Alle beobachteten Zugriffe auf das Aufgabenmodul sind **einfache GET-Requests
mit den Session-Cookies** (keine CSRF-Header, keine XHR/JSON-Aufrufe — die
Inhalte stecken im serverseitig gerenderten HTML). Typische Request-Header:
`Accept: text/html,...`, `Cookie: IServSession=...; IServSAT=...; IServSATId=...`.

### 3.1 Endpunkte

| Endpunkt | Methode | Bedeutung |
|---|---|---|
| `/iserv/exercise/enter` | GET | Einstieg; antwortet `302 Location: /iserv/exercise` |
| `/iserv/exercise` | GET | **Aktuelle Aufgaben** (offene/eigene Liste), HTML-Tabelle |
| `/iserv/exercise/past/exercise` | GET | **Vergangene Aufgaben**, HTML-Tabelle |
| `/iserv/exercise/past/exercise/show/{id}` | GET | Detailseite einer vergangenen Aufgabe (`{id}` numerisch) |
| `/iserv/exercise/show/{id}` | GET | Detailseite einer aktuellen Aufgabe (analoge Struktur; in der Aufzeichnung nicht aufgerufen, da die aktuelle Liste leer war — der jeweilige `show`-Link steht direkt in der Listen-Zeile) |
| `/iserv/exercise.csv?sort[by]=submissionStatus&sort[dir]=ASC` | GET | CSV-Export der aktuellen Aufgaben (nur verlinkt beobachtet) |
| `/iserv/exercise/past/exercise.csv?sort[by]=enddate&sort[dir]=DESC` | GET | CSV-Export der vergangenen Aufgaben (nur verlinkt beobachtet) |
| `/iserv/fs/file/exercise-dl/{fileId}/{filename}` | GET | Anhang **öffnen** (im Browser) |
| `/iserv/fs/download/exercise-dl/{fileId}/{filename}` | GET | Anhang **herunterladen** (`download`-Attribut) |

### 3.2 Listen-Endpunkte: Query-Parameter (Filter/Sortierung)

Beide Listen (`/iserv/exercise`, `/iserv/exercise/past/exercise`) akzeptieren
ein GET-Formular mit folgenden Feldern (in der Aufzeichnung beobachtet):

| Parameter | Typ | Bedeutung |
|---|---|---|
| `filter[search]` | String | Volltext-/Titelsuche (`placeholder="Titel"`, `title="In Titel suchen"`) |
| `filter[tag][]` | Mehrfach | Tag-Filter; Werte sind **Tag-IDs** (aus dem `<select name="filter[tag][]">` der Seite), plus die Sonderwerte `__any` („[Mit Tags]“) und `__none` („[Ohne Tags]“) |
| `sort[by]`, `sort[dir]` | String | Sortierung (nur im CSV-Export-Link beobachtet: `enddate`/`DESC` bzw. `submissionStatus`/`ASC`); Spalten-Header tragen `data-order-dir`/`data-order-inverse` |

Beispiel (beobachtet): `/iserv/exercise/past/exercise?filter[search]=...&filter[tag][]=3`

Die verfügbaren Tags samt IDs stehen im Filter-Formular der Listenseite:

```html
<select name="filter[tag][]" multiple>
  <option value="3">Englisch</option>
  <option value="__any">[Mit Tags]</option>
  <option value="__none">[Ohne Tags]</option>
</select>
```

### 3.3 DOM-Struktur der Listenseite

Die Liste ist eine Tabelle mit `id="crud-table"`:

```html
<table id="crud-table" class="table table-striped table-hover ..." data-table="false">
  <thead><tr>
    <th class="list-header list-nosort all"></th>
    <th class="list-header all">Aufgabe</th>
    <th class="list-header list-order all" data-order-dir="desc" data-order-inverse>Abgabetermin</th>
    <th class="list-header">Rückmeldungen</th>
    <th class="list-header">Tags</th>
    <th></th>
  </tr></thead>
  <tbody>
    <tr class="text-muted">
      <td class="iserv-admin-list-field iserv-admin-list-field-text" data-sort="D">
        <span class="text-center text-large" title="Vergangen"><span class="fal fa-folder-closed"></span></span>
      </td>
      <td class="iserv-admin-list-field iserv-admin-list-field-textarea">
        <a href="https://are-intern.de/iserv/exercise/past/exercise/show/1176">Beispielaufgabe A</a>
      </td>
      <td class="iserv-admin-list-field iserv-admin-list-field-date" data-sort="20261023093500">
        <ul class="list-unstyled deadline-width mb-0">
          <li>23.10.2026 09:35</li>
          <li class="text-small text-secondary">
            <span class="timeAgo" data-date="2026-10-23T09:35:00+02:00">23.10.2026 09:35</span>
          </li>
        </ul>
      </td>
      <td class="iserv-admin-list-field iserv-admin-list-field-text" data-sort="..."><i>keine</i></td>
      <td class="iserv-admin-list-field iserv-admin-list-field-text"><div class="tags-width"><i>keine</i></div></td>
      <td></td>
    </tr>
    ...
  </tbody>
</table>
```

Wichtige Extraktionsmerkmale pro Zeile (`<tr>` im `<tbody>`):

- **Aufgaben-ID und Detail-URL**: `href` des `<a>` in der Spalte „Aufgabe“
  endet auf `/show/{id}` (z. B. `/iserv/exercise/past/exercise/show/1176`);
  Linktext = Titel.
- **Abgabetermin**: `td.iserv-admin-list-field-date` mit `data-sort="YYYYMMDDHHMMSS"`
  **und** maschinenlesbar als ISO-8601 mit Zeitzone im Attribut
  `data-date` des `<span class="timeAgo">` (z. B. `2026-10-23T09:35:00+02:00`).
  Anzeigeformat: `DD.MM.YYYY HH:MM`.
- **Status-Spalte**: `title`-Attribut des Icons, z. B. `Vergangen`
  (`fa-folder-closed`) bei vergangenen Aufgaben.
- **Rückmeldungen**: Text der 4. Spalte (`keine` = keine).
- **Tags**: Text von `div.tags-width` (`keine` = keine Tags; sonst kommagetrennt).
- Leere Liste: `<table id="crud-table" class="... table-empty">` mit leerem `<tbody>`.

### 3.4 DOM-Struktur der Detailseite (`.../show/{id}`)

Die Seite enthält drei Panels (`div.panel` mit `h3.panel-title`):

1. **„Rückmeldungen der Lehrkraft“** — Tabelle der Feedback-Dateien
   (Spalten `Name`, `Größe`, Aktionen). Gruppierungszeilen
   `<tr class="group info"><td colspan="3">Musterlösungen</td></tr>`.
   Dateilinks:
   - Öffnen: `/iserv/fs/file/exercise-dl/{fileId}/{dateiname}`
   - Herunterladen: `/iserv/fs/download/exercise-dl/{fileId}/{dateiname}`
2. **„Aufgabe - {Titel}“** — Kern der Aufgabe:
   - Status-Alert: `<div class="alert alert-info">Die Aufgabe ist beendet.</div>`
   - Beschreibung: HTML in `<div class="text-break-word pb-0">` (Absätze `<p>`,
     `<strong>` etc.)
   - Metadaten-Tabelle (`table.table-condensed`) mit Headern
     `Erstellt von` | `Starttermin` | `Abgabetermin`; die Datumszellen
     enthalten wieder `<span class="timeAgo" data-date="2025-09-17T14:10:00+02:00">`
   - Tags: `<a class="label label-info exercise-tag" data-content="...">Englisch</a>`
3. **„Abgabe“** — eigener Abgabestatus als Text, z. B.
   „Sie hatten Ihre Abgabe nicht als erledigt markiert und keinen Inhalt
   eingereicht.“ (plus ggf. eigene Abgabe-Dateien in derselben Tabellenform
   wie oben; schreibende Aktionen z. B. `POST /iserv/exercise/savein/{id}`
   existieren, sind hier aber nicht relevant, da der MCP-Server read-only ist).

Beispiel-Metadatentabelle einer Detailseite:

```html
<table class="table table-condensed b0 mb-0">
  <thead><tr><th class="pl-0">Erstellt von</th><th>Starttermin</th><th>Abgabetermin</th></tr></thead>
  <tbody><tr>
    <td class="bt0 pt-0 pl-0"><img ...>Lehrkraft Name</td>
    <td class="bt0 pt-0">17.09.2025 08:15</td>
    <td class="bt0 pt-0"><ul class="list-unstyled">
      <li>17.09.2025 14:10</li>
      <li class="text-small text-secondary"><span class="timeAgo" data-date="2025-09-17T14:10:00+02:00">17.09.2025 14:10</span></li>
    </ul></td>
  </tr></tbody>
</table>
```

### 3.5 Beispiel-Ablauf nach dem Login

```
GET /iserv/exercise/enter                      -> 302 /iserv/exercise
GET /iserv/exercise                            -> 200 (aktuelle Aufgaben, hier: leer, table-empty)
GET /iserv/exercise/past/exercise              -> 200 (Liste, 6 Zeilen, s. o.)
GET /iserv/exercise/past/exercise/show/412     -> 200 (Detail „Beispielaufgabe 1“)
GET /iserv/exercise/past/exercise              -> 200 (erneuter Listenaufruf)
GET /iserv/exercise/past/exercise/show/1006    -> 200 (Detail „Beispielaufgabe 2")
```

In der Aufzeichnung zusätzlich (Rahmenwerk, nicht aufgabenbezogen):
`GET /iserv/app/navigation/badges`, `GET /iserv/notification/api/v1/notifications`,
`GET /iserv/notification/api/v1/notifications/sse?since=...&lastId=...` (EventSource).

---

## 4. Umsetzung im MCP-Server

Der MCP-Server implementiert genau diesen Flow read-only:

- `iserv_mcp.messenger.login()` führt den Handshake aus Abschnitt 2 aus
  (inkl. Meta-Refresh-Auswertung und Cookie-Prüfung).
- Das Modul `src/iserv_mcp/homework.py` ruft die Endpunkte aus Abschnitt 3 ab
  und parst die HTML-Antworten (Listen-Tabelle `#crud-table`, Detail-Panels)
  mit einem stdlib-`HTMLParser`.
- Das MCP-Tool **`homework`** in `src/iserv_mcp/server.py` kapselt das als
  read-only Tool; Zeitstempel werden wie überall im Server als ISO-8601 UTC
  mit `Z`-Suffix ausgegeben.

Verifikation der Dokumentation: `python scripts/validate_api_docs.py`
startet einen lokalen Mock-iServ, der exakt die oben dokumentierten Endpunkte
und DOM-Strukturen liefert, und prüft Handshake + Aufgabenabruf simuliert.
