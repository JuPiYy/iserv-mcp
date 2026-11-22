# iServ MCP Server

Read-only-MCP-Server für den iServ-Messenger. Der Server kommuniziert direkt
mit iServ und stellt die MCP-Kommunikation über **Streamable HTTP** bereit.
Eine REST-API oder ein separater Proxy ist nicht erforderlich.

## Voraussetzungen

- Python 3.10 oder neuer
- gültiger iServ-Benutzeraccount
- Netzwerkzugriff auf die iServ-Instanz

## Installation

```powershell
python -m pip install -e .[dev]
```

Der Schalter `-e` installiert das Paket editierbar aus `src/` (dev-Modus);
`[dev]` enthält zusätzlich die Test-Abhängigkeiten (pytest). Wer nur den
Server betreiben möchte, kann alternativ `python -m pip install .` verwenden.

## Projektstruktur

```text
src/iserv_mcp/   Paket-Code (server, messenger, homework, http, config)
tests/           pytest-Tests (test_server, test_messenger, test_homework, test_http)
scripts/         Hilfsskripte (mock_iserv, simulate_mcp_requests, validate_api_docs, extract_har)
docs/            Dokumentation (mcp-tools.md, iserv-web-api.md)
research/        lokale Livecheck-Artefakte, nicht versioniert (siehe .gitignore)
```

## Konfiguration

### iServ-Zugang

Diese Variablen sind erforderlich:

| Variable | Pflicht | Beschreibung |
|---|---:|---|
| `ISERV_URL` | Ja | URL der iServ-Instanz, z. B. `https://are-intern.de` |
| `ISERV_USERNAME` | Ja | iServ-Benutzername |
| `ISERV_PASSWORD` | Ja | iServ-Passwort |

Diese Variable ist optional:

| Variable | Standard | Beschreibung |
|---|---|---|
| `ISERV_SESSION_CACHE_TTL` | `1800` | Sekunden, die Web-Session-Cookies und Matrix-Access-Token pro Prozess gecacht und über Tool-Calls hinweg wiederverwendet werden (eine `requests.Session` mit Connection-Pooling); bei HTTP 401 wird einmalig automatisch neu authentifiziert. `0` deaktiviert den Cache (frischer Login pro Tool-Call). |

### MCP-Server

| Variable | Standard | Beschreibung |
|---|---|---|
| `MCP_HOST` | `127.0.0.1` | Adresse, auf der der Server lauscht |
| `MCP_PORT` | `8000` | TCP-Port des MCP-Servers |
| `MCP_PATH` | `/mcp` | URL-Pfad für Streamable HTTP |
| `MCP_API_TOKEN` | kein Standardwert | Bearer-Token für MCP-Clients |
| `MCP_DNS_REBIND_PROTECTION` | `true` | DNS-Rebind-Schutz aktivieren |
| `MCP_ALLOWED_HOSTS` | automatisch lokal | Erlaubte `Host`-Header, kommasepariert |
| `MCP_ALLOWED_ORIGINS` | leer | Erlaubte `Origin`-Header, kommasepariert |
| `MCP_PUBLIC_URL` | leer | Öffentliche MCP-URL, z. B. NGROK-URL |
| `MCP_TLS_ENABLED` | `true` | TLS aktivieren; mit `false` reines HTTP verwenden |
| `MCP_TLS_CERTFILE` | automatisch | Pfad zu einem eigenen PEM-Zertifikat |
| `MCP_TLS_KEYFILE` | automatisch | Pfad zum privaten PEM-Schlüssel |
| `MCP_TLS_DIR` | `.mcp-certs` | Speicherort für automatisch erzeugte Zertifikate |

`MCP_TLS_CERTFILE` und `MCP_TLS_KEYFILE` müssen gemeinsam gesetzt werden.
Wenn beide nicht gesetzt sind und TLS aktiviert ist, erzeugt der Server beim
Start ein selbst signiertes Zertifikat und einen privaten Schlüssel in
`MCP_TLS_DIR`.

### Timeouts & Retry für iServ-Requests (optional)

Alle Upstream-Requests laufen über eine gemeinsame HTTP-Schicht
(`src/iserv_mcp/http.py`) mit getrennten Connect-/Read-Timeouts, Retry mit
exponentiellem Backoff bei transienten Fehlern (5xx, ConnectionError,
Timeout — nie bei 4xx), einer harten Maximalzeit pro Request und einem
begrenzten Thread-Pool für unabhängige Requests:

| Variable | Standard | Beschreibung |
|---|---|---|
| `ISERV_CONNECT_TIMEOUT` | `5` | Connect-Timeout in Sekunden |
| `ISERV_READ_TIMEOUT` | `15` | Read-Timeout in Sekunden |
| `ISERV_RETRY_ATTEMPTS` | `3` | Versuche pro Request (1 + 2 Retries) |
| `ISERV_RETRY_BACKOFF_BASE` | `0.5` | Backoff-Basis in Sekunden (0.5, 1.0, ...) |
| `ISERV_MAX_REQUEST_SECONDS` | `30` | harte Deadline pro Request; ein hängender Upstream-Request endet danach mit `upstream_error` |
| `ISERV_MAX_WORKERS` | `4` | maximale parallele Upstream-Requests |
| `ISERV_MEDIA_READ_TIMEOUT` | `30` | Read-Timeout für Media-Downloads |

## Start unter Windows

```powershell
$env:ISERV_URL = "https://ihre-iserv-instanz.de"
$env:ISERV_USERNAME = "benutzername"
$env:ISERV_PASSWORD = "passwort"
$env:MCP_API_TOKEN = "ein-langer-zufälliger-token"

python -m iserv_mcp
```

Standardmäßig ist der MCP-Endpunkt:

```text
https://127.0.0.1:8000/mcp
```

Jede MCP-Anfrage muss den Header `Authorization: Bearer <MCP_API_TOKEN>`
enthalten. Der Server startet nicht, wenn `MCP_API_TOKEN` fehlt.

Für lokales HTTP ohne TLS:

```powershell
$env:MCP_TLS_ENABLED = "false"
python -m iserv_mcp
```

Eigene Zertifikate verwenden:

```powershell
$env:MCP_TLS_CERTFILE = "C:\Zertifikate\iserv-mcp.crt"
$env:MCP_TLS_KEYFILE = "C:\Zertifikate\iserv-mcp.key"
python -m iserv_mcp
```

Bei selbst signierten Zertifikaten muss der MCP-Client das Zertifikat
akzeptieren oder als vertrauenswürdig importieren. Für externe Zugriffe
sollten eigene Zertifikate, eine Firewall und eine Zugriffsbeschränkung
verwendet werden.

## MCP-Client konfigurieren

Ein Client, der Streamable HTTP unterstützt, kann beispielsweise folgende URL
verwenden:

```text
https://127.0.0.1:8000/mcp
```

Beispielkonfiguration:

```json
{
  "mcpServers": {
    "iserv": {
      "url": "https://127.0.0.1:8000/mcp"
    }
  }
}
```

Bei deaktiviertem TLS lautet die URL:

```text
http://127.0.0.1:8000/mcp
```

## Verfügbare MCP-Tools

| Tool | Parameter | Beschreibung |
|---|---|---|
| `context` | keine | Lokale Zeit, Zeitzone und Status ungelesener Nachrichten |
| `list_rooms` | keine | Auflistung der Räume und ihrer `room_id` |
| `messages` | `room_ids`, optional `since`, `until`, `window_hours` | Nachrichten eines oder mehrerer Räume (Default: letzte 24 Stunden); Liste mit `{room_id, room_name, messages, error?}` pro Raum |
| `unread_messages` | optional `since`, `until`, `window_hours` | Ungelesene Nachrichten als Raum-Objekt-Liste (Default: letzte 24 Stunden), ohne sie als gelesen zu markieren |
| `download_media` | `mxc` | Metadaten **und** vollständiger Dateiinhalt (base64 als EmbeddedResource) ohne Weitergabe des Matrix-Tokens |
| `homework` | optional `status` (`current`/`past`/`all`, Default `all`), `search`, `tag`, `include_details`, `limit` | Hausaufgaben aus dem iServ-Aufgabenmodul (`/iserv/exercise`): Liste mit `id`, `title`, `status`, `url`, `due_date` (ISO-8601 UTC, `Z`), `state`, `feedback`, `tags`, sortiert nach Abgabetermin (neueste zuerst); mit `include_details=true` zusätzlich `start_date`, `created_by`, `description`, `task_state`, `attachments`, `feedback_files`, `submission`. Details siehe `docs/iserv-web-api.md` |

Zeitfilter `since` und `until` müssen timezone-aware ISO-8601-Zeitstempel
sein (z. B. `2026-01-01T00:00:00+01:00` oder `2026-01-01T00:00:00Z`); intern
wird nach UTC normalisiert. Räume werden ausschließlich über ihre
eindeutige `room_id` adressiert.

**Default-Zeitfenster:** Ohne Angabe von `since`/`until` liefern
`messages` und `unread_messages` nur die Nachrichten der
letzten 24 Stunden (konfigurierbar über `window_hours`, eine Zahl `>= 0`;
`window_hours: 0` deaktiviert das Fenster und liefert die volle verfügbare
Historie). Sobald `since` **oder** `until` explizit übergeben wird,
überschreibt dieser Wert den Default vollständig — das Default-Fenster wird
dann nicht zusätzlich angewendet.

**Antwortstruktur:** Beide Messenger-Tools liefern eine Liste mit einem
Raum-Objekt pro Raum. `room_id` und `room_name` stehen ausschließlich auf
dieser Raum-Ebene, nicht pro Nachricht. Jede Nachricht enthält nur
`sender`, `body` und `sent_at`; `event_id` wird nur mitgeliefert, wenn es
für die `reply_to`-Referenzierung benötigt wird, und `media` /
`reply_to` sind optional. Der `media`-Block ist auf `mxc_url`,
`filename` und `mimetype` gekürzt (optional zusätzlich `size` und
`download_url`). Alle Zeitstempel (`sent_at`, `last_message_sent_at`)
sind einheitlich ISO-8601 in UTC mit `Z`-Suffix, z. B.
`2026-11-19T08:14:14Z`.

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
      }
    ]
  }
]
```

`messages` erwartet eine nicht-leere Liste von `room_ids`; genau ein
Eintrag verhält sich wie die Abfrage nur dieses Raums. Die Antwort ist eine
Liste mit einem Objekt pro Raum: `{room_id, room_name, messages, error?}`.
Bei leerer oder ungültiger Liste wird ein strukturierter Fehler mit dem Code
`invalid_room_ids` zurückgegeben. Schlägt die Abfrage eines einzelnen Raums
fehl, enthält dessen Eintrag `messages: []` und einen `error` mit dem Code
`invalid_room`, ohne die übrigen Räume zu beeinträchtigen. Ungültige
`since`/`until`-Werte liefern `invalid_timestamp` bzw.
`invalid_timestamp_range`, ein ungültiges `window_hours` den Code
`invalid_window_hours`.

## Empfohlener Aufruf-Flow

Für einen konsumierenden MCP-Agenten empfiehlt sich folgender Ablauf:

1. `context` – **zuerst** aufrufen: lokale Zeit, Zeitzone und Status
   ungelesener Nachrichten (Situational Awareness; `unread_count` zeigt, ob
   sich Schritt 3b lohnt).
2. `list_rooms` – Raumliste mit den stabilen `room_id`-Werten abrufen.
3. `messages` mit den `room_id`-Werten aus Schritt 2 (optional gefiltert
   über `since`/`until`; ohne Zeitparameter werden nur die letzten 24 Stunden
   geliefert, konfigurierbar über `window_hours`) **oder**
   `unread_messages` für ungelesene Nachrichten (gleiches
   Default-Zeitfenster).

`download_media` kann anschließend mit einer `mxc://`-URL aus dem
`media`-Feld einer Nachricht aufgerufen werden. Es liefert neben den
Metadaten (Text-Block mit `filename`, `mime_type`, `size`) immer auch den
vollständigen Dateiinhalt als EmbeddedResource (base64-kodierter Blob,
`uri` = mxc-URI, `mimeType` = tatsächlicher MIME-Typ). Clients sollen die
EmbeddedResource als Datei behandeln (abspeichern/anhängen), nicht als zu
lesenden Text.

## Sprache der Tool-Beschreibungen und Fehlermeldungen

- Tool-Beschreibungen (Docstrings), die `instructions` des MCP-Servers und die
  Modul-Dokumentation sind **englisch**, da MCP-Clients international sind.
- Laufzeit-Fehlermeldungen (`error.message`) bleiben **deutsch**; der
  maschinenlesbare `error.code` ist sprachneutral. Fehler werden immer
  strukturiert als `{"error": {"code": ..., "message": ...}}` zurückgegeben
  (`context` bettet den Fehler stattdessen in sein Ergebnis-Objekt ein).

## Medien

`download_media` lädt ein Medium serverseitig authentifiziert
vollständig im Speicher (in-memory, ohne temporäre Dateien) und liefert
**Metadaten und Inhalt**: Das Tool-Result enthält immer zwei
Inhaltsblöcke — einen Text-Block mit den Metadaten (`mxc`, `filename`,
`mime_type`, `size` in Bytes) und eine EmbeddedResource mit
`BlobResourceContents` (`blob` = base64-kodierter Dateiinhalt, `uri` =
mxc-URI, `mimeType` = tatsächlicher MIME-Typ), analog zum offiziellen
MCP-Filesystem-Referenz-Server. Die Download-Größe ist auf 10 MiB begrenzt
(harte Grenze; größere Dateien liefern `media_too_large` ohne partiellen
Blob). Eine Textextraktion aus Dokumenten findet nicht statt. Access-Token
und Cookies werden ausschließlich serverseitig verwendet und erscheinen
niemals im Tool-Result. Clients sollen die EmbeddedResource als Datei
behandeln (abspeichern/anhängen), nicht als in das Kontextfenster zu
lesenden Text.

## Sicherheit

- Nur read-only-Funktionen sind implementiert.
- Passwörter, Cookies und Matrix-Access-Tokens werden nicht als Tool-Ergebnis
  zurückgegeben.
- Zugangsdaten niemals in Quellcode, Logs oder öffentliche Konfigurationsdateien
  schreiben.
- Der Standard-Bind ist auf `127.0.0.1` beschränkt.
- Bei Netzwerkbetrieb TLS, Firewall-Regeln und vertrauenswürdige Clients
  verwenden.

Weitere technische Details stehen in
[`docs/mcp-tools.md`](docs/mcp-tools.md). Die zugrunde liegende iServ-Web-API
des Aufgabenmoduls ist in [`docs/iserv-web-api.md`](docs/iserv-web-api.md)
dokumentiert.

## Docker

Docker und Docker Compose müssen installiert sein. Die Compose-Datei startet
den MCP-Server als nicht privilegierten Benutzer, veröffentlicht den
Host-Port aus `MCP_PORT` und persistiert automatisch erzeugte Zertifikate in
dem Volume `iserv_mcp_certs`.

### Docker Compose (empfohlen)

Konfiguration anlegen:

```powershell
Copy-Item .env.example .env
notepad .env
```

In `.env` mindestens `ISERV_URL`, `ISERV_USERNAME`, `ISERV_PASSWORD` und
`MCP_API_TOKEN` anpassen. Danach starten:

```powershell
docker compose up --build -d
docker compose ps
docker compose logs -f iserv-mcp
```

Der MCP-Endpunkt ist standardmäßig:

```text
https://127.0.0.1:8000/mcp
```

Stoppen und Volume entfernen:

```powershell
docker compose down
docker compose down -v
```

`docker compose down -v` löscht auch das gespeicherte selbst signierte
Zertifikat. Beim nächsten Start wird ein neues Zertifikat erzeugt.

### Docker ohne TLS für lokale Tests

In `.env` setzen:

```dotenv
MCP_TLS_ENABLED=false
MCP_PORT=8000
```

Dann neu starten:

```powershell
docker compose up --build -d
```

Der Endpunkt lautet dann `http://127.0.0.1:8000/mcp`.

### Eigenes Zertifikat im Container

Eigene Zertifikate müssen in den Container eingehängt werden. Ergänze
beispielsweise in `docker-compose.yml`:

```yaml
    environment:
      MCP_TLS_CERTFILE: /run/tls/iserv-mcp.crt
      MCP_TLS_KEYFILE: /run/tls/iserv-mcp.key
    volumes:
      - iserv_mcp_certs:/var/lib/iserv-mcp/certs
      - ./certs:/run/tls:ro
```

Beide Dateien müssen vorhanden sein; automatische Zertifikaterzeugung wird
dann für diese Pfade nicht verwendet.

### Docker mit NGROK

Wenn NGROK auf den Docker-Port weiterleitet, muss die öffentliche URL in `.env`
freigegeben werden:

```dotenv
MCP_PUBLIC_URL=https://ihre-subdomain.ngrok-free.app
```

Beispiel für einen Tunnel auf den veröffentlichten HTTP-Port:

```powershell
docker compose up --build -d
ngrok http 8000
```

Bei aktiviertem TLS muss NGROK den HTTPS-Dienst erreichen oder TLS muss für
den lokalen Tunnel deaktiviert werden. Der MCP-Client verwendet anschließend:

```text
https://ihre-subdomain.ngrok-free.app/mcp
```

Der `Authorization: Bearer <MCP_API_TOKEN>`-Header bleibt erforderlich.

### Image direkt bauen und starten

```powershell
docker build -t iserv-mcp:local .
docker run --rm `
  --env-file .env `
  -e MCP_HOST=0.0.0.0 `
  -e MCP_TLS_DIR=/var/lib/iserv-mcp/certs `
  -p 8000:8000 `
  -v iserv_mcp_certs:/var/lib/iserv-mcp/certs `
  iserv-mcp:local
```

Das Dockerfile setzt standardmäßig `MCP_HOST=0.0.0.0`,
`MCP_PORT=8000` und `MCP_TLS_DIR=/var/lib/iserv-mcp/certs`. Alle übrigen
Variablen werden über `--env-file` oder `-e` gesetzt.
