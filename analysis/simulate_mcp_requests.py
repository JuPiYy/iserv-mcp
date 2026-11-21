#!/usr/bin/env python3
"""Simulated MCP requests against a local server with plausibility checks.

Starts
  1. a mock iServ backend (analysis/mock_iserv.py) on 127.0.0.1, and
  2. the REAL MCP server (iserv_mcp_server.py) as a local subprocess
     (plain HTTP, bearer token),

then performs real MCP-over-HTTP requests (initialize, tools/list,
tools/call homework with several argument sets) and checks that the
results are plausible (schema, values, error codes, no credential leaks).

Usage:
    python analysis/simulate_mcp_requests.py

Exit code 0 = all plausibility checks passed.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "analysis"))

from mock_iserv import make_mock_server  # noqa: E402

TOKEN = "simulated-mcp-bearer-token"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail and not condition else ""))


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def run_mcp_client(mcp_port: int) -> None:
    url = f"http://127.0.0.1:{mcp_port}/mcp"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            print("== MCP session initialized ==")

            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            check("tools/list contains 'homework' (bare name, no prefix)", "homework" in names, str(names))
            check("tools/list still contains the messenger tools",
                  {"context", "list_rooms", "messages", "unread_messages", "download_media"} <= names)
            tool = next(t for t in tools.tools if t.name == "homework")
            props = set(tool.inputSchema["properties"])
            check("homework schema properties", props == {"status", "search", "tag", "include_details", "limit"}, str(props))
            check("homework has no required params", tool.inputSchema.get("required", []) == [])
            check("homework description is English (docstring convention)",
                  (tool.description or "").startswith("Return iServ exercises"))

            async def call(arguments: dict) -> list:
                result = await session.call_tool("homework", arguments)
                return [json.loads(b.text) for b in result.content]

            # 1) default call: all exercises
            payload = await call({})
            check("homework {} -> list of 4 entries", isinstance(payload, list) and len(payload) == 4, str(payload)[:200])
            if isinstance(payload, list) and len(payload) == 4:
                ids = [e["id"] for e in payload]
                check("sorted by due_date desc", ids == [9001, 101, 202, 303], str(ids))
                check("every entry has id/title/status/url/due_date/tags",
                      all({"id", "title", "status", "url", "due_date", "tags"} <= set(e) for e in payload))
                check("due_date is ISO-8601 UTC with Z",
                      all(e["due_date"].endswith("Z") for e in payload))
                check("status labels current/past present",
                      {e["status"] for e in payload} == {"current", "past"})
                check("urls point at show pages",
                      all(e["url"].startswith("/iserv/exercise") and "/show/" in e["url"] for e in payload))

            # 2) past + details
            payload = await call({"status": "past", "include_details": True, "limit": 1})
            check("past+details+limit=1 -> 1 entry", len(payload) == 1)
            if payload:
                e = payload[0]
                check("detail fields merged (created_by/description/attachments/feedback_files/submission)",
                      e.get("id") == 101
                      and e.get("created_by") == "Herr Muster"
                      and "unit 4" in (e.get("description") or "")
                      and e.get("attachments", [{}])[0].get("filename") == "unit4.pdf"
                      and e.get("feedback_files", [{}])[0].get("filename") == "loesungen.pdf"
                      and bool(e.get("submission")),
                      json.dumps(e)[:300])

            # 3) tag filter
            payload = await call({"status": "past", "tag": "Englisch"})
            check("tag=Englisch -> only id 101", [e["id"] for e in payload] == [101], str(payload)[:200])

            # 4) search filter
            payload = await call({"search": "Aufsatz"})
            check("search=Aufsatz -> only id 303", [e["id"] for e in payload] == [303], str(payload)[:200])

            # 5) limit
            payload = await call({"limit": 2})
            check("limit=2 -> 2 entries", [e["id"] for e in payload] == [9001, 101], str([e["id"] for e in payload]))

            # 6) error cases
            payload = await call({"status": "alles"})
            check("status=alles -> invalid_status",
                  isinstance(payload[0], dict) and payload[0].get("error", {}).get("code") == "invalid_status",
                  str(payload)[:200])
            payload = await call({"tag": "Unbekannt"})
            check("unknown tag -> invalid_tag with German message",
                  payload[0].get("error", {}).get("code") == "invalid_tag"
                  and "Unbekannt" in payload[0]["error"].get("message", ""),
                  str(payload)[:200])
            payload = await call({"limit": 0})
            check("limit=0 -> invalid_limit", payload[0].get("error", {}).get("code") == "invalid_limit")

            # 7) no credential leaks in any result
            result = await session.call_tool("homework", {"include_details": True})
            serialized = json.dumps([b.model_dump(mode="json") for b in result.content], ensure_ascii=False)
            check("no bearer token / cookies / password in tool results",
                  TOKEN not in serialized and "IServSAT" not in serialized
                  and "IServSession" not in serialized and "mockpass" not in serialized
                  and "access_token" not in serialized)


def probe_unauthorized(mcp_port: int) -> None:
    """Unauthorized request must be rejected by the bearer middleware."""
    try:
        r = requests.post(
            f"http://127.0.0.1:{mcp_port}/mcp",
            headers={"Authorization": "Bearer wrong", "Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                             "clientInfo": {"name": "probe", "version": "0"}}},
            timeout=5,
        )
        check("MCP endpoint rejects wrong bearer token with 401", r.status_code == 401, str(r.status_code))
    except requests.RequestException as error:
        check("MCP endpoint rejects wrong bearer token with 401", False, str(error))


def main() -> int:
    iserv = make_mock_server(0)
    iserv_port = iserv.server_port
    threading.Thread(target=iserv.serve_forever, daemon=True).start()
    mcp_port = free_port()
    print(f"mock iServ: http://127.0.0.1:{iserv_port}/iserv/  (user=mockuser pass=mockpass)")

    env = {
        **os.environ,
        "ISERV_URL": f"http://127.0.0.1:{iserv_port}",
        "ISERV_USERNAME": "mockuser",
        "ISERV_PASSWORD": "mockpass",
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(mcp_port),
        "MCP_PATH": "/mcp",
        "MCP_API_TOKEN": TOKEN,
        "MCP_TLS_ENABLED": "false",
    }
    # server logs go to a file (an unread PIPE would block the child once full)
    log_file = open(REPO / "analysis" / "_mcp_server.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(REPO / "iserv_mcp_server.py")],
        cwd=REPO, env=env, stdout=log_file, stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.time() + 30
        up = False
        while time.time() < deadline and proc.poll() is None:
            try:
                requests.get(f"http://127.0.0.1:{mcp_port}/mcp",
                             headers={"Authorization": f"Bearer {TOKEN}"}, timeout=2)
                up = True
                break
            except requests.RequestException:
                time.sleep(0.2)
        if not up:
            log_file.flush()
            out = (REPO / "analysis" / "_mcp_server.log").read_text(encoding="utf-8", errors="replace")
            print("MCP server failed to start:\n", out[-3000:])
            return 1
        print(f"MCP server: http://127.0.0.1:{mcp_port}/mcp (bearer auth)")
        probe_unauthorized(mcp_port)
        asyncio.run(run_mcp_client(mcp_port))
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

    failed = [r for r in RESULTS if not r[1]]
    print()
    print(f"== plausibility summary: {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed ==")
    for name, ok, detail in failed:
        print(f"  FAILED: {name} — {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
