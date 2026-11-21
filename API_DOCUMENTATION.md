# iServ Messenger Read-only MCP Server

Der Server stellt ausschließlich read-only MCP-Tools für den iServ-Messenger
bereit. Die Kommunikation zwischen MCP-Client und Server erfolgt über
Streamable HTTP. Es gibt keinen Flask-Prozess, keine REST-Endpunkte und keinen
separaten Proxy-Prozess.

## Voraussetzungen

- Python 3.10 oder neuer
- ein autorisierter iServ-Zugang
- Netzwerkzugriff auf die iServ-Instanz

Installation:

```powershell
python -m pip install -r requirements.txt
```

## Konfiguration

Für den iServ-Zugriff:

```powershell
$env:ISERV_URL = "https://ihre-iserv-instanz.de"
$env:ISERV_USERNAME = "benutzername"
$env:ISERV_PASSWORD = "passwort"
```

Für den MCP-HTTP-Server:

| Variable | Standard | Bedeutung |
|---|---|---|
| `MCP_HOST` | `127.0.0.1` | Bind-Adresse |
| `MCP_PORT` | `8000` | TCP-Port |
| `MCP_PATH` | `/mcp` | Streamable-HTTP-Pfad |
| `MCP_API_TOKEN` | kein Standardwert | Bearer-Token für MCP-Clients |
| `MCP_DNS_REBIND_PROTECTION` | `true` | DNS-Rebind-Schutz |
| `MCP_ALLOWED_HOSTS` | automatisch lokal | Erlaubte `Host`-Header, kommasepariert |
| `MCP_ALLOWED_ORIGINS` | leer | Erlaubte `Origin`-Header, kommasepariert |
| `MCP_PUBLIC_URL` | leer | Öffentliche MCP-URL, z. B. NGROK-URL |
| `MCP_TLS_ENABLED` | `true` | `false` deaktiviert TLS |
| `MCP_TLS_CERTFILE` | automatisch | Pfad zum eigenen PEM-Zertifikat |
| `MCP_TLS_KEYFILE` | automatisch | Pfad zum privaten PEM-Schlüssel |
| `MCP_TLS_DIR` | `.mcp-certs` | Verzeichnis für automatisch erzeugte Zertifikate |

`MCP_TLS_CERTFILE` und `MCP_TLS_KEYFILE` müssen gemeinsam gesetzt werden.
Wenn beide fehlen und TLS aktiviert ist, erzeugt der Server beim ersten Start
ein selbst signiertes Zertifikat und speichert es in `MCP_TLS_DIR`.

## Start

Es muss nur eine Datei gestartet werden:

```powershell
$env:ISERV_URL = "https://ihre-iserv-instanz.de"
$env:ISERV_USERNAME = "benutzername"
$env:ISERV_PASSWORD = "passwort"
$env:MCP_API_TOKEN = "ein-langer-zufälliger-token"
python .\iserv_mcp_server.py
```

Mit den Standardwerten ist der MCP-Endpunkt:

```text
https://127.0.0.1:8000/mcp
```

MCP-Clients müssen jede Anfrage mit
`Authorization: Bearer <MCP_API_TOKEN>` authentifizieren. Der Server startet
nicht ohne `MCP_API_TOKEN`.

Für lokales HTTP ohne Zertifikat:

```powershell
$env:MCP_TLS_ENABLED = "false"
python .\iserv_mcp_server.py
```

Ein selbst signiertes Zertifikat muss im MCP-Client als vertrauenswürdig
akzeptiert werden. Für Netzwerkbetrieb sollten eigene Zertifikate, eine
Firewall-Regel und eine zusätzliche Zugriffsbeschränkung verwendet werden.

### NGROK und DNS-Rebind-Schutz

Bei NGROK muss die öffentliche URL freigegeben werden, damit der von NGROK
weitergeleitete `Host`-Header nicht mit HTTP 421 abgewiesen wird:

```powershell
$env:MCP_PUBLIC_URL = "https://beispiel.ngrok-free.app"
```

Alternativ:

```powershell
$env:MCP_ALLOWED_HOSTS = "beispiel.ngrok-free.app"
$env:MCP_ALLOWED_ORIGINS = "https://beispiel.ngrok-free.app"
```

Der Schutz kann für einen anderweitig abgesicherten Tunnel mit
`MCP_DNS_REBIND_PROTECTION=false` deaktiviert werden. Dies sollte nicht für
öffentlich erreichbare, ungeschützte Server verwendet werden.

Beispiel für einen MCP-Client:

```json
{
  "mcpServers": {
    "iserv": {
      "url": "https://127.0.0.1:8000/mcp"
    }
  }
}
```

## Read-only-MCP-Tools

| Tool | Parameter | Funktion |
|---|---|---|
| `context` | keine | Lokale Zeit, Zeitzone und Status ungelesener Nachrichten |
| `list_rooms` | keine | Räume mit eindeutiger `room_id` und `last_message_sent_at` (ISO-8601 UTC, `Z`) |
| `messages` | `room_ids`, optional `since`/`until`/`window_hours` | Nachrichten eines oder mehrerer Räume (Default: letzte 24 Stunden); Liste mit `{room_id, room_name, messages, error?}` pro Raum |
| `unread_messages` | optional `since`/`until`/`window_hours` | Ungelesene Nachrichten als Raum-Objekt-Liste (Default: letzte 24 Stunden), ohne sie als gelesen zu markieren |
| `download_media` | `mxc` | Medienmetadaten **und** vollständiger Dateiinhalt (base64-EmbeddedResource), ohne Matrix-Token |
| `homework` | optional `status`, `search`, `tag`, `include_details`, `limit` | Hausaufgaben (Aufgabenmodul): Liste `{id, title, status, url, due_date, state, feedback, tags}`, nach `due_date` absteigend; mit `include_details=true` plus Detailfelder (`start_date`, `created_by`, `description`, `task_state`, `attachments`, `feedback_files`, `submission`) |

Raum-Namen sind keine stabilen Identifikatoren; Nachrichtenabfragen verwenden ausschließlich `room_id`.

### Empfohlener Aufruf-Flow

1. `context` **zuerst** aufrufen (lokale Zeit, Zeitzone, Status
   ungelesener Nachrichten). Der Aufruf schlägt nicht hart fehl; bei einem
   iServ-Fehler enthält das Ergebnis zusätzlich `unread_available: null`,
   `unread_count: null` und ein eingebettetes `error`-Objekt.
2. `list_rooms` aufrufen, um die stabilen `room_id`-Werte aller
   beigetretenen Räume zu erhalten.
3. `messages` mit `room_ids` aus Schritt 2 aufrufen, optional gefiltert
   über `since` und `until` (timezone-aware ISO-8601, z. B.
   `2026-01-01T00:00:00+01:00`; `Z` als UTC-Suffix ist zulässig; intern wird
   nach UTC normalisiert) **oder** `unread_messages` aufrufen, wenn nur
   ungelesene Nachrichten benötigt werden.

**Default-Zeitfenster:** Ohne Angabe von `since`/`until` liefern beide Tools
nur Nachrichten der letzten 24 Stunden (`window_hours`, Default `24`,
Zahl `>= 0`; `window_hours: 0` deaktiviert das Fenster). Sobald `since`
**oder** `until` explizit übergeben wird, überschreibt dieser Wert den
Default vollständig — das Default-Fenster wird dann nicht zusätzlich
angewendet; eine fehlende Grenze bleibt unbeschränkt. Untergrenze inklusiv,
Obergrenze exklusiv.

Optional kann anschließend `download_media` mit einer `mxc://`-URL aus
dem `media`-Feld einer Nachricht aufgerufen werden. Es liefert Metadaten
**und** den vollständigen Dateiinhalt (siehe Abschnitt „Medien“).

### Beispiel-Flow: Nachrichten aus Räumen abrufen

Die Antwort von `messages` ist eine Liste mit einem Eintrag pro
angefragtem Raum. Ein Aufruf mit genau einer `room_id` verhält sich wie die
Abfrage nur dieses Raums. `room_id` und `room_name` stehen einmalig auf der
Raum-Ebene; jede Nachricht enthält nur `sender`, `body` und `sent_at`
(ISO-8601 in UTC mit `Z`-Suffix, z. B. `2026-11-19T08:14:14Z`):

```json
[
  {
    "room_id": "!abc:server",
    "room_name": "Beispielraum",
    "messages": [
      {
        "sender": "Max Mustermann",
        "body": "Hallo zusammen",
        "sent_at": "2026-11-19T08:14:14Z"
      },
      {
        "sender": "Erika Musterfrau",
        "body": "Antwort mit Anhang",
        "sent_at": "2026-11-19T08:15:00Z",
        "reply_to": {"event_id": "$event1"},
        "media": {
          "mxc_url": "mxc://server/AbCdEf",
          "filename": "bild.png",
          "mimetype": "image/png",
          "size": 12345,
          "download_url": "/api/media/download?mxc=mxc%3A%2F%2Fserver%2FAbCdEf"
        }
      }
    ]
  },
  {
    "room_id": "!def:server",
    "room_name": null,
    "messages": [],
    "error": {
      "code": "invalid_room",
      "message": "Kein Raum gefunden: !def:server"
    }
  }
]
```

**Nachrichtenfelder im Detail:** Pro Nachricht werden nur `sender`
(Display-Name), `body` und `sent_at` zurückgegeben. `room_name` und
`room_id` erscheinen ausschließlich auf der Raum-Ebene. `event_id` wird nur
mitgeliefert, wenn es für die `reply_to`-Referenzierung benötigt wird (z. B.
bei einer Nachricht, auf die eine andere Nachricht des Ergebnisses antwortet,
oder als eingebettete `reply_to`-Zielnachricht). `reply_to` enthält die
referenzierte `event_id`. Der `media`-Block ist auf `mxc_url`, `filename`
und `mimetype` gekürzt; `size` und `download_url` werden optional
beibehalten. Alle Zeitstempel in den Tool-Ausgaben (`sent_at`,
`last_message_sent_at`) sind einheitlich ISO-8601 in UTC mit `Z`-Suffix.

`unread_messages` liefert dieselbe Raum-Objekt-Struktur
(`[{room_id, room_name, messages}]`), allerdings nur für Räume mit
ungelesenen Nachrichten innerhalb des Zeitfensters; innerhalb eines Raums
sind die Nachrichten neueste zuerst sortiert.

Leere oder ungültige `room_ids` liefern stattdessen einen einzelnen
strukturierten Fehler mit dem Code `invalid_room_ids`.

Die verfügbaren Nachrichten werden serverseitig direkt über die iServ-Web-
und Matrix-Schnittstellen geladen. iServ-Passwörter, Cookies und Matrix-
Access-Tokens werden nicht als Tool-Ergebnis zurückgegeben. Schreibende
Aktionen sind nicht implementiert.

## Medien

`download_media` lädt das Medium serverseitig authentifiziert
vollständig im Speicher (in-memory, ohne temporäre Dateien, begrenzt auf
10 MiB) und liefert **Metadaten und Inhalt**. Das Tool-Result enthält immer
exakt zwei Inhaltsblöcke:

1. einen **Text-Block** mit den Metadaten als JSON:
   `{"mxc": ..., "filename": ..., "mime_type": ..., "size": ...}`
   (`size` = Größe in Bytes);
2. eine **EmbeddedResource** mit `BlobResourceContents`:
   `blob` = base64-kodierter Dateiinhalt, `uri` = die `mxc://`-URI,
   `mimeType` = der tatsächliche MIME-Typ der Datei (analog zum offiziellen
   MCP-Filesystem-Referenz-Server).

```json
[
  {
    "type": "text",
    "text": "{\n  \"mxc\": \"mxc://server/AbCdEf\",\n  \"filename\": \"bild.png\",\n  \"mime_type\": \"image/png\",\n  \"size\": 12345\n}"
  },
  {
    "type": "resource",
    "resource": {
      "uri": "mxc://server/AbCdEf",
      "mimeType": "image/png",
      "blob": "aVZCT1JXSU5H..."
    }
  }
]
```

Clients sollen die EmbeddedResource als **Datei** behandeln
(abspeichern/anhängen), nicht als zu lesenden Text, damit das
Kontextfenster nicht gesprengt wird. Die 10-MiB-Grenze ist eine harte
Grenze: Größere Dateien liefern `media_too_large` und **keinen** partiellen
Blob. Es gibt keinen separaten Modus und keine zusätzlichen Parameter — der
Inhalt wird immer mitgeliefert. Eine Textextraktion aus Dokumenten ist nicht
implementiert. Matrix-Access-Token und Cookies werden ausschließlich
serverseitig verwendet und erscheinen niemals im Tool-Result. Bei einem
Fehler besteht das Result aus einem einzelnen Text-Block mit dem
strukturierten `{"error": {"code", "message"}}`-Objekt (kein
EmbeddedResource).

## Fehler, Datenschutz und Sprache

Fehler werden als strukturierte Tool-Antwort mit `error.code` und
`error.message` zurückgegeben (`context` bettet das `error`-Objekt
stattdessen in sein Ergebnis ein). Mögliche Codes:

| Code | Bedeutung | Typische Tools |
|---|---|---|
| `missing_iserv_url` / `missing_iserv_username` / `missing_iserv_password` | Umgebungsvariable fehlt | alle |
| `invalid_iserv_url` | `ISERV_URL` ist ungültig | alle |
| `authentication_error` | Anmeldung an iServ fehlgeschlagen | alle |
| `upstream_error` | iServ-Anfrage (Netzwerk/HTTP) fehlgeschlagen | alle |
| `invalid_room_ids` | `room_ids` leer, keine Liste oder mit Leer-/Nicht-String-Einträgen | `messages` |
| `invalid_timestamp` | `since`/`until` fehlerhaft oder ohne Zeitzone | `messages`, `unread_messages` |
| `invalid_timestamp_range` | `since` liegt nicht vor `until` | `messages`, `unread_messages` |
| `invalid_window_hours` | `window_hours` ist keine Zahl `>= 0` | `messages`, `unread_messages` |
| `invalid_room` | pro Raum: unbekannte `room_id` (Eintrag mit `messages: []`) | `messages` |
| `invalid_mxc` | `mxc` ist keine gültige `mxc://`-URL | `download_media` |
| `media_too_large` | Medium größer als 10 MiB | `download_media` |
| `invalid_status` | `status` ist nicht `current`/`past`/`all` | `homework` |
| `invalid_search` | `search` ist kein nicht-leerer Text | `homework` |
| `invalid_tag` | `tag` leer oder unbekannter Tag (nicht in der Tag-Auswahl der Listenseite) | `homework` |
| `invalid_include_details` | `include_details` ist kein Boolean | `homework` |
| `invalid_limit` | `limit` ist keine ganze Zahl >= 1 | `homework` |

### homework (Aufgabenmodul)

`homework` liest das iServ-Aufgabenmodul read-only über die Web-Session
(Login-Handshake siehe `docs/iserv-web-api.md`, Abschnitt 2; Endpunkte und
HTML-Struktur siehe Abschnitt 3 ebenda). Die Listenseiten
(`/iserv/exercise`, `/iserv/exercise/past/exercise`) werden als HTML geparst
(`table#crud-table`), Detailseiten (`/iserv/exercise/.../show/{id}`) liefern
bei `include_details=true` die zusätzlichen Felder. Filter werden
serverseitig über `filter[search]` und `filter[tag][]` (Tag-ID aus dem
`select[name="filter[tag][]"]` der Listenseite) angewendet. Anhänge
verweisen auf `/iserv/fs/(file|download)/exercise-dl/{fileId}/{name}`.
Passwörter, Cookies und Tokens erscheinen niemals im Tool-Ergebnis.

**Sprachentscheidung:** Tool-Beschreibungen (Docstrings), die
`instructions` des MCP-Servers und die Modul-Dokumentation sind englisch,
da MCP-Clients international sind. Laufzeit-Fehlermeldungen
(`error.message`) sind deutsch; der `error.code` ist sprachneutral.

Zugangsdaten und Nachrichteninhalte dürfen
nicht in Logs oder Quellcode gespeichert werden. Der Server sollte nur für das
eigene autorisierte iServ-Konto und nur für vertrauenswürdige MCP-Clients
erreichbar sein.

## Docker und Docker Compose

Das Image kann direkt gebaut werden:

```powershell
docker build -t iserv-mcp:local .
```

Für den empfohlenen Betrieb mit persistentem Zertifikatsvolume:

```powershell
Copy-Item .env.example .env
# .env anpassen
docker compose up --build -d
docker compose logs -f iserv-mcp
```

`docker-compose.yml` bindet den Server im Container auf `0.0.0.0:8000`,
veröffentlicht den Host-Port aus `MCP_PORT` und speichert automatisch erzeugte
Zertifikate im Volume `iserv_mcp_certs`. `MCP_PORT` ist dabei der veröffentlichte
Host-Port; der interne Container-Port bleibt `8000`.

Das mitgelieferte `.env.example` enthält ein vollständiges Konfigurations-
Beispiel. Erforderlich sind `ISERV_URL`, `ISERV_USERNAME`,
`ISERV_PASSWORD` und `MCP_API_TOKEN`. Für NGROK wird zusätzlich
`MCP_PUBLIC_URL=https://<hostname>` empfohlen. Eigene Zertifikate können über
`MCP_TLS_CERTFILE` und `MCP_TLS_KEYFILE` verwendet werden, wenn sie in den
Container eingehängt werden.
