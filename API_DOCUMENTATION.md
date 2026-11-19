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
| `iserv_get_situational_context` | keine | Lokale Zeit, Zeitzone und Status ungelesener Nachrichten |
| `iserv_list_rooms` | keine | Räume mit eindeutiger `room_id` |
| `iserv_messages` | `room_ids`, optional `since`/`until` | Nachrichten eines oder mehrerer Räume; Liste mit `{room_id, messages, error?}` pro Raum |
| `iserv_get_unread_messages` | keine | Ungelesene Nachrichten, ohne sie als gelesen zu markieren |
| `iserv_download_media` | `mxc` | Sichere Medienmetadaten ohne Matrix-Token |
| `iserv_extract_media_text` | `mxc`, optional `max_bytes`/`max_text_chars` | Lokale Textextraktion aus unterstützten Dokumenten |

Für Situational Awareness sollte ein MCP-Client zuerst
`iserv_get_situational_context` aufrufen. Raum-Namen sind keine stabilen
Identifikatoren; Nachrichtenabfragen verwenden ausschließlich `room_id`.

### Beispiel-Flow: Nachrichten aus Räumen abrufen

1. `iserv_get_situational_context` aufrufen (lokale Zeit, Zeitzone, Status
   ungelesener Nachrichten).
2. `iserv_list_rooms` aufrufen, um die gewünschten `room_id`-Werte zu erhalten.
3. `iserv_messages` mit `room_ids` aufrufen, optional gefiltert über `since`
   und `until` (timezone-aware ISO-8601, z. B. `2026-01-01T00:00:00+01:00`).

Die Antwort von `iserv_messages` ist eine Liste mit einem Eintrag pro
angefragtem Raum. Ein Aufruf mit genau einer `room_id` verhält sich wie die
Abfrage nur dieses Raums:

```json
[
  {
    "room_id": "!abc:server",
    "messages": [
      {
        "room_id": "!abc:server",
        "room_name": "Beispielraum",
        "sender": "Max Mustermann",
        "body": "Hallo zusammen",
        "sent_at": "2026-01-01T12:00:00+01:00",
        "event_id": "$event1"
      }
    ]
  },
  {
    "room_id": "!def:server",
    "messages": [],
    "error": {
      "code": "invalid_room",
      "message": "Kein Raum gefunden: !def:server"
    }
  }
]
```

Leere oder ungültige `room_ids` liefern stattdessen einen einzelnen
strukturierten Fehler mit dem Code `invalid_room_ids`.

Die verfügbaren Nachrichten werden serverseitig direkt über die iServ-Web-
und Matrix-Schnittstellen geladen. iServ-Passwörter, Cookies und Matrix-
Access-Tokens werden nicht als Tool-Ergebnis zurückgegeben. Schreibende
Aktionen sind nicht implementiert.

## Medienverarbeitung

Medien werden nur im Speicher verarbeitet. Die Standardgrenze beträgt 10 MiB
Eingabedaten und 100.000 Zeichen Text. Unterstützt werden PDF, DOCX, XLSX,
PPTX sowie UTF-8-Text und Markdown. Bilder, Audio und Video werden nicht per
OCR oder Transkodierung verarbeitet und liefern leeren Text.

## Fehler und Datenschutz

Fehler werden als strukturierte Tool-Antwort mit `error.code` und
`error.message` zurückgegeben. Mögliche Codes von `iserv_messages`:
`invalid_room_ids` (leere oder ungültige `room_ids`), `invalid_timestamp`
und `invalid_timestamp_range` (ungültige Zeitfilter `since`/`until`),
`invalid_room` (pro Raum, z. B. unbekannte `room_id`) sowie
`authentication_error` und `upstream_error` bei Anmelde- bzw. iServ-Problemen.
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
