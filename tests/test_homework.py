from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import requests
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

import iserv_mcp.server as iserv_mcp_server
import iserv_mcp.homework as iserv_homework
import iserv_mcp.http as iserv_http
from mock_iserv import (
    CURRENT_EXERCISES,
    DETAILS,
    PAST_EXERCISES,
    TAGS,
    detail_page_html,
    list_page_html,
)

from conftest import _call_tool, _call_tool_list, _free_port


# ---------------------------------------------------------------------------
# homework: iServ-Aufgabenmodul (Exercise) — Parser, Tool, Fehler, E2E
# ---------------------------------------------------------------------------

class _FakeWebResponse:
    def __init__(self, text: str, *, error: Exception | None = None) -> None:
        self.text = text
        self._error = error

    def raise_for_status(self) -> None:
        if self._error is not None:
            raise self._error

class _FakeWebSession:
    """Minimal fake of requests.Session serving the mock-iServ fixtures."""

    def __init__(self, *, error: Exception | None = None, fail_details: bool = False) -> None:
        self.headers: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []
        self._error = error
        self._fail_details = fail_details
        self.closed = False

    def get(self, url: str, **kwargs: Any) -> _FakeWebResponse:
        self.requests.append({"url": url, **kwargs})
        if self._error is not None:
            raise self._error
        from urllib.parse import urlparse

        path = urlparse(url).path
        params = kwargs.get("params") or {}
        if path == "/iserv/exercise":
            exercises = _apply_filters(CURRENT_EXERCISES, params)
            return _FakeWebResponse(list_page_html(exercises, "/iserv/exercise.csv"))
        if path == "/iserv/exercise/past/exercise":
            exercises = _apply_filters(PAST_EXERCISES, params)
            return _FakeWebResponse(
                list_page_html(exercises, "/iserv/exercise/past/exercise.csv")
            )
        for ex_id in DETAILS:
            if path.endswith(f"/show/{ex_id}"):
                if self._fail_details:
                    return _FakeWebResponse(
                        "<html><body>not found</body></html>",
                        error=requests.HTTPError("404 Not Found"),
                    )
                return _FakeWebResponse(detail_page_html(ex_id))
        return _FakeWebResponse(
            "<html><body>not found</body></html>",
            error=requests.HTTPError("404 Not Found"),
        )

    def close(self) -> None:
        self.closed = True

def _apply_filters(exercises: list[dict], params: dict) -> list[dict]:
    result = exercises
    search = (params.get("filter[search]") or "").strip().casefold()
    if search:
        result = [e for e in result if search in e["title"].casefold()]
    tag_id = params.get("filter[tag][]")
    if tag_id:
        wanted = TAGS.get(tag_id, tag_id)
        result = [e for e in result if wanted in e["tags"]]
    return result

def _install_homework_backend(monkeypatch, session: _FakeWebSession) -> None:
    """Echte web_authenticated_session, aber Login ohne Netzwerk."""
    monkeypatch.setenv("ISERV_URL", "https://example.test")
    monkeypatch.setenv("ISERV_USERNAME", "user")
    monkeypatch.setenv("ISERV_PASSWORD", "pass")
    monkeypatch.setattr(iserv_mcp_server, "login", lambda *a, **k: None)
    monkeypatch.setattr(iserv_mcp_server.requests, "Session", lambda: session)

def _call_homework(arguments: dict[str, Any]) -> list[Any]:
    """homework liefert eine Liste -> ein Content-Block pro Listenelement."""
    return _call_tool_list("homework", arguments)

def _call_homework_error(arguments: dict[str, Any]) -> Any:
    """Fehlerfall: genau ein Text-Block mit {"error": ...}."""
    return _call_tool("homework", arguments)

# --- Parser-Einheitstests ---------------------------------------------------

def test_parse_exercise_list_extracts_rows_and_tag_options() -> None:
    html = list_page_html(PAST_EXERCISES, "/iserv/exercise/past/exercise.csv")
    entries, tag_options = iserv_homework.parse_exercise_list(html)
    assert tag_options == {name: tid for tid, name in TAGS.items()}
    assert [e["id"] for e in entries] == [e["id"] for e in PAST_EXERCISES]
    first = entries[0]
    assert first["title"] == PAST_EXERCISES[0]["title"]
    assert first["url"] == PAST_EXERCISES[0]["show_path"]
    assert first["due_date"] == "2026-11-18T13:10:00Z"  # +01:00 -> UTC Z
    assert first["state"] == "Vergangen"
    assert first["tags"] == ["Englisch"]
    assert entries[1]["tags"] == [] and entries[1]["feedback"] is None
    assert entries[0]["feedback"] == "1 Rückmeldung"

def test_parse_exercise_list_empty_table() -> None:
    html = list_page_html([], "/iserv/exercise.csv")
    entries, tag_options = iserv_homework.parse_exercise_list(html)
    assert entries == []
    assert tag_options == {name: tid for tid, name in TAGS.items()}

def test_parse_exercise_detail_extracts_all_panels() -> None:
    detail = iserv_homework.parse_exercise_detail(detail_page_html(101))
    assert detail["title"] == DETAILS[101]["title"]
    assert detail["task_state"] == "Die Aufgabe ist beendet."
    assert "unit 4" in detail["description"]
    assert detail["created_by"] == "Herr Muster"
    assert detail["due_date"] == "2026-11-18T13:10:00Z"
    assert detail["start_date"] == "2026-11-17T07:15:00Z"
    assert detail["tags"] == ["Englisch"]
    assert detail["attachments"][0]["filename"] == "unit4.pdf"
    assert detail["attachments"][0]["download_url"].startswith(
        "/iserv/fs/download/exercise-dl/4675/"
    )
    assert detail["feedback_files"][0]["filename"] == "loesungen.pdf"
    assert detail["submission"] == DETAILS[101]["submission"]

def test_html_to_text_keeps_paragraph_breaks() -> None:
    root = iserv_homework.parse_html(
        "<div><p>Hello <strong>world</strong></p><p>zwei</p></div>"
    )
    assert iserv_homework.html_to_text(root) == "Hello world\nzwei"

# --- Tool-Tests mit simuliertem iServ-Backend -------------------------------

def test_homework_returns_all_entries_sorted_by_due_date(monkeypatch) -> None:
    session = _FakeWebSession()
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({})
    assert "error" not in json.dumps(payload)
    assert [e["id"] for e in payload] == [9001, 101, 202, 303]
    assert {e["status"] for e in payload} == {"current", "past"}
    for entry in payload:
        assert set(entry) >= {"id", "title", "status", "url", "due_date", "tags"}
        assert entry["due_date"].endswith("Z")
    current = next(e for e in payload if e["status"] == "current")
    assert current["url"] == "/iserv/exercise/show/9001"
    assert all("description" not in e for e in payload)

def test_homework_status_filter_current_and_past(monkeypatch) -> None:
    _install_homework_backend(monkeypatch, _FakeWebSession())
    current = _call_homework({"status": "current"})
    assert [e["id"] for e in current] == [9001]
    assert all(e["status"] == "current" for e in current)
    past = _call_homework({"status": "past"})
    assert [e["id"] for e in past] == [101, 202, 303]
    assert all(e["status"] == "past" for e in past)

def test_homework_search_is_passed_as_filter_param(monkeypatch) -> None:
    session = _FakeWebSession()
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({"status": "past", "search": "Vokabeln"})
    assert [e["id"] for e in payload] == [101]
    assert any(
        r["params"] and r["params"].get("filter[search]") == "Vokabeln"
        for r in session.requests
    )

def test_homework_tag_is_resolved_to_id_via_filter_select(monkeypatch) -> None:
    session = _FakeWebSession()
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({"status": "past", "tag": "englisch"})  # case-insensitive
    assert [e["id"] for e in payload] == [101]
    assert any(
        r["params"] and r["params"].get("filter[tag][]") == "3"
        for r in session.requests
    )

def test_homework_unknown_tag_returns_invalid_tag(monkeypatch) -> None:
    _install_homework_backend(monkeypatch, _FakeWebSession())
    payload = _call_homework_error({"tag": "Unbekannt"})
    assert payload["error"]["code"] == "invalid_tag"
    assert "Unbekannt" in payload["error"]["message"]

def test_homework_include_details_merges_detail_fields(monkeypatch) -> None:
    _install_homework_backend(monkeypatch, _FakeWebSession())
    payload = _call_homework({"status": "past", "include_details": True, "limit": 1})
    assert len(payload) == 1
    entry = payload[0]
    assert entry["id"] == 101
    assert entry["created_by"] == "Herr Muster"
    assert entry["due_date"] == "2026-11-18T13:10:00Z"
    assert "unit 4" in entry["description"]
    assert entry["attachments"][0]["filename"] == "unit4.pdf"
    assert entry["feedback_files"][0]["filename"] == "loesungen.pdf"
    assert entry["submission"] == DETAILS[101]["submission"]
    assert entry["task_state"] == "Die Aufgabe ist beendet."

def test_homework_limit_truncates_after_sorting(monkeypatch) -> None:
    _install_homework_backend(monkeypatch, _FakeWebSession())
    payload = _call_homework({"limit": 2})
    assert [e["id"] for e in payload] == [9001, 101]

@pytest.mark.parametrize(
    "arguments,code",
    [
        ({"status": "alles"}, "invalid_status"),
        ({"search": "   "}, "invalid_search"),
        ({"tag": ""}, "invalid_tag"),
        ({"tag": None}, None),  # None ist erlaubt (kein Filter)
        ({"limit": 0}, "invalid_limit"),
        ({"limit": -3}, "invalid_limit"),
    ],
)
def test_homework_rejects_invalid_parameters(monkeypatch, arguments, code) -> None:
    _install_homework_backend(monkeypatch, _FakeWebSession())
    if code is None:
        payload = _call_homework(arguments)
        assert isinstance(payload, list) and payload
        return
    payload = _call_homework_error(arguments)
    assert payload["error"]["code"] == code

def test_homework_wrong_types_are_rejected_by_the_mcp_schema() -> None:
    """Falsche Typen werden bereits vom MCP/pydantic-Schema abgewiesen."""
    from mcp.server.fastmcp.exceptions import ToolError

    for arguments in (
        {"status": 5},
        {"search": 42},
        {"include_details": "ja"},
        {"limit": 2.5},
    ):
        with pytest.raises(ToolError):
            asyncio.run(iserv_mcp_server.mcp.call_tool("homework", arguments))

def test_homework_missing_credentials_is_structured_error(monkeypatch) -> None:
    monkeypatch.delenv("ISERV_URL", raising=False)
    monkeypatch.delenv("ISERV_USERNAME", raising=False)
    monkeypatch.delenv("ISERV_PASSWORD", raising=False)
    result = asyncio.run(iserv_mcp_server.mcp.call_tool("homework", {}))
    assert "missing_iserv_url" in result[0].text

def test_homework_login_failure_maps_to_authentication_error(monkeypatch) -> None:
    monkeypatch.setenv("ISERV_URL", "https://example.test")
    monkeypatch.setenv("ISERV_USERNAME", "user")
    monkeypatch.setenv("ISERV_PASSWORD", "wrong")

    def failing_login(*_args, **_kwargs):
        raise RuntimeError("Anmeldung fehlgeschlagen.")

    monkeypatch.setattr(iserv_mcp_server, "login", failing_login)
    payload = _call_homework_error({})
    assert payload["error"]["code"] == "authentication_error"

def test_homework_upstream_error_maps_to_upstream_error(monkeypatch) -> None:
    session = _FakeWebSession(error=requests.ConnectionError("kaputt"))
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework_error({})
    assert payload["error"]["code"] == "upstream_error"

def test_homework_detail_404_is_skipped_per_entry(monkeypatch) -> None:
    session = _FakeWebSession(fail_details=True)
    _install_homework_backend(monkeypatch, session)
    # Liste funktioniert, Detail-URLs liefern im Fake 404: der Aufruf darf
    # nicht hart fehlschlagen, Detail-Felder fehlen dann pro Eintrag
    payload = _call_homework({"status": "past", "include_details": True})
    assert isinstance(payload, list) and len(payload) == 3
    assert all("description" not in e for e in payload)

class _TrackingWebSession(_FakeWebSession):
    """_FakeWebSession, das Detail-GETs künstlich verzögert und die maximale
    gleichzeitige Anzahl laufender Detail-GETs protokolliert (Beweis, dass
    die Detailseiten parallel geladen werden — issue #21)."""

    def __init__(self, *, detail_delay: float = 0.08, fail_ids: set[int] | None = None) -> None:
        super().__init__()
        self.detail_delay = detail_delay
        self.fail_ids = fail_ids or set()
        self._lock = threading.Lock()
        self._running = 0
        self.max_concurrent_details = 0

    def get(self, url: str, **kwargs: Any) -> _FakeWebResponse:
        from urllib.parse import urlparse

        path = urlparse(url).path
        if "/show/" not in path:
            return super().get(url, **kwargs)
        with self._lock:
            self._running += 1
            self.max_concurrent_details = max(self.max_concurrent_details, self._running)
        try:
            time.sleep(self.detail_delay)  # simuliertes RTT pro Detail-GET
            if any(path.endswith(f"/show/{ex_id}") for ex_id in self.fail_ids):
                return _FakeWebResponse(
                    "<html><body>not found</body></html>",
                    error=requests.HTTPError("404 Not Found"),
                )
            ex_id = int(path.rsplit("/show/", 1)[1])
            return _FakeWebResponse(detail_page_html(ex_id))
        finally:
            with self._lock:
                self._running -= 1

def test_homework_include_details_fetches_details_in_parallel(monkeypatch) -> None:
    """include_details=true lädt die Detailseiten parallel (Thread-Pool) —
    Reihenfolge und Merge-Logik bleiben wie sequentiell (issue #21)."""
    session = _TrackingWebSession(detail_delay=0.08)
    _install_homework_backend(monkeypatch, session)
    started = time.perf_counter()
    payload = _call_homework({"include_details": True})
    elapsed = time.perf_counter() - started
    # Reihenfolge unverändert (due_date absteigend)
    assert [e["id"] for e in payload] == [9001, 101, 202, 303]
    # alle Detail-Felder gemergt
    assert all("description" in e for e in payload)
    assert payload[1]["created_by"] == "Herr Muster"
    assert payload[1]["attachments"][0]["filename"] == "unit4.pdf"
    # Parallelität: mehrere gleichzeitige Detail-GETs, aber nie mehr als im Pool
    assert session.max_concurrent_details > 1
    assert session.max_concurrent_details <= iserv_homework.DETAIL_FETCH_MAX_WORKERS
    # Wall-Zeit deutlich unter der sequentiellen Summe (4 x 80 ms = 320 ms)
    assert elapsed < 3 * session.detail_delay, f"sequentiell? {elapsed:.3f}s"

def test_homework_include_details_selective_404_skips_only_that_entry(monkeypatch) -> None:
    """Ein einzelnes 404-Detail überspringt nur diesen Eintrag; alle anderen
    behalten ihre gemergten Detail-Felder, die Reihenfolge bleibt stabil."""
    session = _TrackingWebSession(fail_ids={202})
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({"include_details": True})
    assert [e["id"] for e in payload] == [9001, 101, 202, 303]
    by_id = {e["id"]: e for e in payload}
    assert "description" in by_id[9001]
    assert "description" in by_id[101]
    assert "description" not in by_id[202]  # 404 -> nur dieser Eintrag ohne Details
    assert "description" in by_id[303]
    assert by_id[101]["feedback_files"][0]["filename"] == "loesungen.pdf"
    # leere Detail-Felder (z. B. attachments=[]) überschreiben nichts
    assert "attachments" not in by_id[303]
    assert by_id[303]["tags"] == []

def test_homework_result_never_contains_credentials(monkeypatch) -> None:
    session = _FakeWebSession()
    _install_homework_backend(monkeypatch, session)
    result = asyncio.run(
        iserv_mcp_server.mcp.call_tool("homework", {"include_details": True})
    )
    serialized = json.dumps(
        [b.model_dump(mode="json") for b in result], ensure_ascii=False
    )
    assert "access_token" not in serialized
    assert "IServSession" not in serialized
    assert "IServSAT" not in serialized
    assert "mockpass" not in serialized

def test_get_homework_rejects_unknown_status() -> None:
    with pytest.raises(ValueError):
        iserv_homework.get_homework(object(), "https://example.test", status="alles")

# --- End-to-End: echter MCP-Server-Prozess (HTTP) + simuliertes iServ ------

def test_homework_end_to_end_over_local_http() -> None:
    """Startet den echten MCP-Server als lokalen Prozess (plain HTTP) und
    ein simuliertes iServ-Backend (scripts/mock_iserv) und prueft homework
    ueber echtes MCP-over-HTTP (initialize, tools/list, tools/call)."""
    import subprocess

    from mock_iserv import make_mock_server

    e2e_token = "e2e-bearer-token-for-local-test"

    iserv = make_mock_server(0)
    iserv_port = iserv.server_port
    iserv_thread = threading.Thread(target=iserv.serve_forever, daemon=True)
    iserv_thread.start()

    mcp_port = _free_port()
    env = {
        **os.environ,
        "ISERV_URL": f"http://127.0.0.1:{iserv_port}",
        "ISERV_USERNAME": "mockuser",
        "ISERV_PASSWORD": "mockpass",
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(mcp_port),
        "MCP_PATH": "/mcp",
        "MCP_API_TOKEN": e2e_token,
        "MCP_TLS_ENABLED": "false",
    }
    repo = Path(__file__).resolve().parent.parent
    # Server-Logs in eine Datei (eine ungeöffnete PIPE wuerde den Child
    # blockieren, sobald der Puffer voll ist)
    log_file = open(repo / "scripts" / "_mcp_server_e2e.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "iserv_mcp"],
        cwd=repo,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    try:
        # warten, bis der MCP-Endpunkt antwortet
        deadline = time.time() + 30
        up = False
        while time.time() < deadline and proc.poll() is None:
            try:
                probe = requests.get(
                    f"http://127.0.0.1:{mcp_port}/mcp",
                    headers={"Authorization": f"Bearer {e2e_token}"},
                    timeout=2,
                )
                up = True
                break
            except requests.RequestException:
                time.sleep(0.2)
        assert up, "lokaler MCP-Server ist nicht gestartet"

        async def run_client() -> None:
            url = f"http://127.0.0.1:{mcp_port}/mcp"
            headers = {"Authorization": f"Bearer {e2e_token}"}
            async with streamablehttp_client(url, headers=headers) as (read, write, _):
                async with ClientSession(read, write) as mcp_session:
                    await mcp_session.initialize()

                    tools = await mcp_session.list_tools()
                    names = {t.name for t in tools.tools}
                    assert "homework" in names
                    tool = next(t for t in tools.tools if t.name == "homework")
                    assert set(tool.inputSchema["properties"]) == {
                        "status", "search", "tag", "include_details", "limit",
                    }

                    # 1) homework ohne Argumente -> alle Aufgaben, plausibel
                    # (ein Content-Block pro Listenelement)
                    result = await mcp_session.call_tool("homework", {})
                    payload = [json.loads(b.text) for b in result.content]
                    assert isinstance(payload, list) and len(payload) == 4
                    assert [e["id"] for e in payload] == [9001, 101, 202, 303]
                    for entry in payload:
                        assert isinstance(entry["id"], int)
                        assert entry["title"]
                        assert entry["status"] in ("current", "past")
                        assert entry["due_date"].endswith("Z")
                        assert entry["url"].startswith("/iserv/exercise")
                        assert isinstance(entry["tags"], list)
                    serialized = json.dumps(
                        [b.model_dump(mode="json") for b in result.content],
                        ensure_ascii=False,
                    )
                    assert e2e_token not in serialized
                    assert "IServSAT" not in serialized
                    assert "mockpass" not in serialized

                    # 2) nur vergangene Aufgaben mit Details
                    result = await mcp_session.call_tool(
                        "homework",
                        {"status": "past", "include_details": True, "limit": 1},
                    )
                    payload = [json.loads(b.text) for b in result.content]
                    assert len(payload) == 1
                    entry = payload[0]
                    assert entry["id"] == 101
                    assert entry["created_by"] == "Herr Muster"
                    assert "unit 4" in entry["description"]
                    assert entry["attachments"][0]["filename"] == "unit4.pdf"
                    assert entry["feedback_files"][0]["filename"] == "loesungen.pdf"
                    assert entry["submission"]

                    # 3) Tag-Filter ueber echtes MCP
                    result = await mcp_session.call_tool(
                        "homework", {"status": "past", "tag": "Englisch"}
                    )
                    payload = [json.loads(b.text) for b in result.content]
                    assert [e["id"] for e in payload] == [101]

                    # 4) Suche ueber echtes MCP
                    result = await mcp_session.call_tool(
                        "homework", {"search": "Aufsatz"}
                    )
                    payload = [json.loads(b.text) for b in result.content]
                    assert [e["id"] for e in payload] == [303]

                    # 5) ungueliger Status -> strukturierter Fehler
                    result = await mcp_session.call_tool(
                        "homework", {"status": "alles"}
                    )
                    assert (
                        json.loads(result.content[0].text)["error"]["code"]
                        == "invalid_status"
                    )

                    # 6) unbekannter Tag -> invalid_tag
                    result = await mcp_session.call_tool(
                        "homework", {"tag": "Unbekannt"}
                    )
                    assert (
                        json.loads(result.content[0].text)["error"]["code"]
                        == "invalid_tag"
                    )

        asyncio.run(run_client())
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log_file.close()
        iserv.shutdown()
        iserv.server_close()

class _FlakyWebResponse:
    def __init__(self, text: str, status_code: int) -> None:
        self.text = text
        self.status_code = status_code
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)

class _FlakyWebSession:
    """Listenseiten liefern die geplanten Statuscodes (500/401/...), dann 200."""

    def __init__(self, planned_statuses: list[int]) -> None:
        self.planned = list(planned_statuses)
        self.statuses: list[int] = []
        self.headers: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> _FlakyWebResponse:
        from urllib.parse import urlparse

        self.requests.append({"url": url, **kwargs})
        path = urlparse(url).path
        params = kwargs.get("params") or {}
        if path == "/iserv/exercise":
            status = self.planned.pop(0) if self.planned else 200
            self.statuses.append(status)
            return _FlakyWebResponse(
                list_page_html(_apply_filters(CURRENT_EXERCISES, params), "/c.csv"),
                status,
            )
        if path == "/iserv/exercise/past/exercise":
            status = self.planned.pop(0) if self.planned else 200
            self.statuses.append(status)
            return _FlakyWebResponse(
                list_page_html(_apply_filters(PAST_EXERCISES, params), "/p.csv"),
                status,
            )
        return _FlakyWebResponse("not found", 404)

    def close(self) -> None:
        pass

def test_homework_retries_transient_5xx_and_then_succeeds(monkeypatch) -> None:
    monkeypatch.setattr(iserv_http, "_sleep", lambda _s: None)
    session = _FlakyWebSession([500, 500])  # aktuelle Liste: 500, 500, dann 200
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({})
    assert [e["id"] for e in payload] == [9001, 101, 202, 303]
    assert session.statuses == [500, 500, 200, 200]  # Retry nur bei 5xx

def test_homework_does_not_retry_4xx(monkeypatch) -> None:
    # Stack-Semantik (Kontrakt B): die Transportschicht retried 4xx nie;
    # bei finaler 401-Antwort gibt es genau einmal Re-Auth + genau 1 Replay.
    # Der Mock antwortet deshalb dauerhaft 401 -> nach initial + Replay ist
    # Schluss mit upstream_error und genau 2 Requests.
    monkeypatch.setattr(iserv_http, "_sleep", lambda _s: None)
    session = _FlakyWebSession([401, 401])
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework_error({})
    assert payload["error"]["code"] == "upstream_error"
    assert session.statuses == [401, 401]  # initial + genau 1 Replay, kein Transport-Retry bei 4xx

class _DetailConnErrorSession(_FakeWebSession):
    def get(self, url: str, **kwargs: Any) -> _FakeWebResponse:
        from urllib.parse import urlparse

        if "/show/" in urlparse(url).path:
            self.requests.append({"url": url, **kwargs})
            raise requests.ConnectionError("Detail-Endpunkt kaputt")
        return super().get(url, **kwargs)

def test_homework_detail_connection_error_is_retried_then_skipped_per_entry(
    monkeypatch,
) -> None:
    monkeypatch.setattr(iserv_http, "_sleep", lambda _s: None)
    session = _DetailConnErrorSession()
    _install_homework_backend(monkeypatch, session)
    payload = _call_homework({"status": "past", "include_details": True})
    assert isinstance(payload, list) and len(payload) == 3
    assert all("description" not in e for e in payload)
    show_requests = [r for r in session.requests if "/show/" in r["url"]]
    # 3 Detailseiten x 3 Versuche (1 + 2 Retries), dann pro Eintrag uebersprungen
    assert len(show_requests) == 9
