# Integrations-Kontrakt perf-Stack (Hub-Abstimmung der Sub-Agenten #17-#24)

## A. resolve_replies() — #18 + #22 (iserv_messenger_rooms.py)
- Einziger Einstieg: resolve_replies(session, matrix_base_url, auth, messages, room, known_events: dict | None = None); alte 5-Arg-Signatur bleibt aufrufbar (known_events=None).
- Ablauf: (1) Reply-IDs sammeln (collect_reply_ids), (2) aus known_events aufloesen (0 Requests), (3) fehlende per begrenztem Thread-Pool nachladen (REPLY_FETCH_MAX_WORKERS = 8), (4) ALLE Sender-IDs einmalig an resolve_display_names uebergeben, (5) apply_resolved_replies.
- resolve_display_names(session, base_url, user_ids): Signatur unveraendert; intern TTL-Cache + gebuendelter Lookup-POST (aus #22); O(1) Lookup-POSTs pro Tool-Call; clear_displayname_cache() existiert.
- Invarianten #18: reply_to startet als {"event_id": ...}, Aufloesung ueber message_from_event(..., include_event_id=True); O(1) Reply-GETs. Invarianten #22: Cache-Hit innerhalb TTL, Ergebnisstruktur unveraendert.

## B. Transport vs. Session — #24 + #17 (iserv_http.py / iserv_mcp_server.py)
- iserv_http.py (#24) ist die einzige Transportschicht: request_with_retry(session, method, url, ...) + get/post/run_parallel. Retry nur bei 5xx, ConnectionError, Timeout — nie 4xx (inkl. 401). Deadline MAX_REQUEST_SECONDS=30 pro logischem Request.
- Session-Cache (#17) liegt darueber in iserv_mcp_server.py: _SessionState haelt (session, auth, base_url) zusammen; _ReauthSession-Proxy faengt 401 genau einmalig ab -> Re-Auth + genau 1 Replay; Replay laeuft erneut durch iserv_http (bounded). Kein close() auf gecachter Session; Lock schuetzt den Cache.
- Reihenfolge: Transport-Retries (iserv_http) -> bei finaler 401-Antwort einmalige Re-Auth -> einmaliger Replay. Nie Re-Auth vor Transport-Retries, hartes Limit 1 Replay.

## C. messages-Tool — #19 + #24 (iserv_mcp_server.py)
- Zweiphasig: Phase 1 sequenziell genau einmal list_rooms_by_id(...) (ueber iserv_http-Retry, single-threaded -> garantiert 1 Sync); Phase 2 pro Raum get_last_messages parallel via run_parallel; Ergebnisse in urspruenglicher room_ids-Reihenfolge; ValueError -> invalid_room pro Raum unveraendert.
