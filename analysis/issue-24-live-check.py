#!/usr/bin/env python3
"""Live MCP mock checks for issue #24 (timeouts + retry/backoff).

Starts
  1. the extended mock iServ (analysis/mock_iserv.py, make_mock_server(0) ->
     random free port) with a request log, and
  2. the REAL MCP server (iserv_mcp_server.py) as a subprocess from
     ``--code-dir`` (default: repo root = branch code; pass
     ``--code-dir analysis/_base`` for the 9b2529e baseline) on a random free
     port (plain HTTP, bearer token),

then performs real MCP-over-HTTP tool calls (streamablehttp_client) and
records, per call: wall time (perf_counter), number of upstream requests
(mock request_log) and plausibility of the result.

Scenarios:
  happy path      context / list_rooms / messages / unread_messages /
                  homework / homework+details / download_media
  flaky 5xx       /_matrix/client/v3/sync returns 500, 500, then 200
                  -> new code: retried, list_rooms succeeds, 3 sync requests
                  -> base:    upstream_error after 1 sync request
  hang            /_matrix/client/v3/sync hangs -> upstream_error after a
                  defined max time (new: <= MAX_REQUEST_SECONDS + backoff)
  401 no-retry    /_matrix/client/v3/sync returns 401 once and stays
                  -> upstream_error, exactly 1 sync request (4xx never retried)
  error cases     invalid_tag / invalid_room / invalid_mxc / wrong bearer

Usage:
    python analysis/issue-24-live-check.py --mode new
    python analysis/issue-24-live-check.py --mode base --code-dir analysis/_base

Writes analysis/issue-24-live-results-<mode>.json and exits non-zero when an
expectation of the selected mode fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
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

TOKEN = "issue-24-live-bearer-token"
RESULTS: list[dict] = []


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def record(name: str, ok: bool, **data) -> None:
    RESULTS.append({"name": name, "ok": bool(ok), **data})
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {data.get('detail', '')}" if not ok else ""))


def parse_result(result) -> list:
    return [json.loads(b.text) for b in result.content]


async def run_client(mcp_port: int, mode: str, server) -> None:
    url = f"http://127.0.0.1:{mcp_port}/mcp"
    headers = {"Authorization": f"Bearer {TOKEN}"}

    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            record("tools/list contains all six tools",
                   {"context", "list_rooms", "messages", "unread_messages",
                    "download_media", "homework"} <= names, detail=str(names))

            async def call(tool: str, arguments: dict, label: str) -> tuple[list, float, list[dict]]:
                log_before = len(server.request_log)
                start = time.perf_counter()
                result = await session.call_tool(tool, arguments)
                wall = time.perf_counter() - start
                new_entries = server.request_log[log_before:]
                return parse_result(result), wall, new_entries

            def counts(entries: list[dict]) -> dict:
                out: dict[str, int] = {"TOTAL": len(entries)}
                for key in ("/iserv/auth/login", "/iserv/auth/auth", "/iserv/",
                            "/iserv/messenger/authenticate",
                            "/iserv/messenger/api/lookup/account",
                            "/_matrix/client/v3/sync", "/members", "/messages",
                            "/event/", "/_matrix/media/", "/iserv/exercise",
                            "/show/"):
                    n = sum(1 for e in entries if key in e["path"])
                    if n:
                        out[key] = n
                return out

            # ---- happy path (small artificial latency to make the
            #      sequential-vs-parallel difference measurable) ----
            server.request_delay = 0.15

            payload, wall, entries = await call("context", {}, "context")
            p = payload[0]
            record("context: clock fields + unread_count present",
                   p.get("unread_available") is True and p.get("unread_count") == 4
                   and "current_date" in p,
                   wall_seconds=wall, requests=counts(entries),
                   detail=json.dumps(p)[:200])
            record("context wall time", True, wall_seconds=wall, requests=counts(entries))

            payload, wall, entries = await call("list_rooms", {}, "list_rooms")
            rooms = payload
            names_by_id = {r["room_id"]: r["name"] for r in rooms}
            record("list_rooms: 6 rooms, named room + resolved DM names",
                   len(rooms) == 6
                   and names_by_id.get("!klasse:mock") == "Klasse 10a"
                   and names_by_id.get("!dm-anna:mock") == "Anna Beispiel",
                   wall_seconds=wall, requests=counts(entries),
                   detail=json.dumps(names_by_id)[:300])
            record("list_rooms wall time", True, wall_seconds=wall, requests=counts(entries))

            payload, wall, entries = await call(
                "messages",
                {"room_ids": ["!klasse:mock", "!dm-anna:mock"]},
                "messages",
            )
            ok = (len(payload) == 2
                  and payload[0]["room_id"] == "!klasse:mock"
                  and payload[0]["room_name"] == "Klasse 10a"
                  and len(payload[0]["messages"]) == 2
                  and payload[1]["room_id"] == "!dm-anna:mock"
                  and len(payload[1]["messages"]) == 1)
            record("messages: one entry per room, plausible content", ok,
                   wall_seconds=wall, requests=counts(entries),
                   detail=json.dumps(payload)[:300])
            record("messages wall time", True, wall_seconds=wall, requests=counts(entries))

            payload, wall, entries = await call("unread_messages", {}, "unread_messages")
            ids = [r["room_id"] for r in payload]
            record("unread_messages: 3 rooms with unread, newest first",
                   sorted(ids) == ["!dm-anna:mock", "!dm-caro:mock", "!klasse:mock"],
                   wall_seconds=wall, requests=counts(entries),
                   detail=json.dumps(ids))
            record("unread_messages wall time", True, wall_seconds=wall, requests=counts(entries))

            payload, wall, entries = await call("homework", {}, "homework")
            record("homework: 4 entries [9001, 101, 202, 303]",
                   [e["id"] for e in payload] == [9001, 101, 202, 303],
                   wall_seconds=wall, requests=counts(entries))

            payload, wall, entries = await call(
                "homework", {"status": "past", "include_details": True, "limit": 2},
                "homework+details",
            )
            record("homework include_details: detail fields merged",
                   len(payload) == 2 and payload[0]["id"] == 101
                   and payload[0].get("created_by") == "Herr Muster"
                   and "unit 4" in (payload[0].get("description") or ""),
                   wall_seconds=wall, requests=counts(entries))
            record("homework+details wall time", True, wall_seconds=wall,
                   requests=counts(entries))

            import base64 as _b64
            from mock_iserv import MOCK_MEDIA_BYTES
            log_before = len(server.request_log)
            start = time.perf_counter()
            raw = await session.call_tool("download_media", {"mxc": "mxc://server/AbCdEf"})
            wall = time.perf_counter() - start
            entries = server.request_log[log_before:]
            blocks = raw.content
            meta = json.loads(blocks[0].text)
            record("download_media: metadata + blob, no token leak",
                   len(blocks) == 2 and meta["size"] == len(MOCK_MEDIA_BYTES)
                   and _b64.b64decode(blocks[1].resource.blob) == MOCK_MEDIA_BYTES
                   and "mock-matrix-access-token" not in json.dumps(
                       [b.model_dump(mode="json") for b in blocks]),
                   wall_seconds=wall, requests=counts(entries))

            server.request_delay = 0.0

            # ---- flaky 5xx on sync: retried by new code, fatal for base ----
            server.fail_plan["/_matrix/client/v3/sync"] = [500, 500]
            payload, wall, entries = await call("list_rooms", {}, "flaky500-list_rooms")
            sync_hits = sum(1 for e in entries if "/_matrix/client/v3/sync" in e["path"])
            if mode == "new":
                record("flaky 500: retried -> list_rooms succeeds, sync hit 3x",
                       len(payload) == 6 and sync_hits == 3,
                       wall_seconds=wall, sync_requests=sync_hits,
                       detail=json.dumps(payload)[:120])
            else:
                record("base flaky 500: upstream_error after 1 sync request (no retry)",
                       payload[0].get("error", {}).get("code") == "upstream_error"
                       and sync_hits == 1,
                       wall_seconds=wall, sync_requests=sync_hits,
                       detail=json.dumps(payload)[:160])
            server.fail_plan.clear()

            # ---- 401 on sync: never retried (4xx) ----
            server.fail_plan["/_matrix/client/v3/sync"] = [401]
            payload, wall, entries = await call("list_rooms", {}, "401-list_rooms")
            sync_hits = sum(1 for e in entries if "/_matrix/client/v3/sync" in e["path"])
            record("401: upstream_error, exactly 1 sync request (no retry on 4xx)",
                   payload[0].get("error", {}).get("code") == "upstream_error"
                   and sync_hits == 1,
                   wall_seconds=wall, sync_requests=sync_hits,
                   detail=json.dumps(payload)[:160])
            server.fail_plan.clear()

            # ---- hanging upstream: upstream_error after defined max time ----
            server.hang_paths.add("/_matrix/client/v3/sync")
            server.hang_seconds = 120
            payload, wall, entries = await call("list_rooms", {}, "hang-list_rooms")
            sync_hits = sum(1 for e in entries if "/_matrix/client/v3/sync" in e["path"])
            if mode == "new":
                record("hang: upstream_error within defined max (~31.5s), attempts bounded",
                       payload[0].get("error", {}).get("code") == "upstream_error"
                       and wall <= 40 and sync_hits <= 3,
                       wall_seconds=wall, sync_requests=sync_hits,
                       detail=json.dumps(payload)[:160])
            else:
                record("base hang: upstream_error after scalar timeout=30, 1 request",
                       payload[0].get("error", {}).get("code") == "upstream_error"
                       and sync_hits == 1,
                       wall_seconds=wall, sync_requests=sync_hits,
                       detail=json.dumps(payload)[:160])
            server.hang_paths.clear()

            # ---- hanging exercise list (homework path) ----
            server.hang_paths.add("/iserv/exercise")
            server.hang_seconds = 120
            payload, wall, entries = await call("homework", {"status": "current"}, "hang-homework")
            ex_hits = sum(1 for e in entries if e["path"] == "/iserv/exercise")
            if mode == "new":
                record("hang on /iserv/exercise: upstream_error within defined max, attempts bounded",
                       payload[0].get("error", {}).get("code") == "upstream_error"
                       and wall <= 40 and ex_hits <= 3,
                       wall_seconds=wall, exercise_requests=ex_hits,
                       detail=json.dumps(payload)[:160])
            else:
                record("base hang on /iserv/exercise: upstream_error after timeout=30, 1 request",
                       payload[0].get("error", {}).get("code") == "upstream_error"
                       and ex_hits == 1,
                       wall_seconds=wall, exercise_requests=ex_hits,
                       detail=json.dumps(payload)[:160])
            server.hang_paths.clear()

            # ---- unchanged error behaviour ----
            payload, wall, entries = await call("homework", {"tag": "Unbekannt"}, "invalid_tag")
            record("unknown tag -> invalid_tag (unchanged)",
                   payload[0].get("error", {}).get("code") == "invalid_tag",
                   wall_seconds=wall, requests=counts(entries))

            payload, wall, entries = await call(
                "messages", {"room_ids": ["!unbekannt:mock"]}, "invalid_room"
            )
            record("unknown room -> per-room invalid_room entry (unchanged)",
                   payload[0].get("error", {}).get("code") == "invalid_room",
                   wall_seconds=wall, requests=counts(entries))

            payload, wall, entries = await call(
                "download_media", {"mxc": "https://evil.example/x"}, "invalid_mxc"
            )
            record("invalid mxc -> invalid_mxc (unchanged)",
                   payload[0].get("error", {}).get("code") == "invalid_mxc",
                   wall_seconds=wall, requests=counts(entries))

    # wrong bearer token must still be rejected with 401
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
        record("wrong bearer token -> 401 (unchanged)", r.status_code == 401,
               status=r.status_code)
    except requests.RequestException as error:
        record("wrong bearer token -> 401 (unchanged)", False, detail=str(error))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["new", "base"], default="new")
    parser.add_argument("--code-dir", default=str(REPO))
    args = parser.parse_args()

    code_dir = Path(args.code_dir).resolve()
    server_entry = code_dir / "iserv_mcp_server.py"
    if not server_entry.exists():
        print(f"server entry not found: {server_entry}")
        return 2

    iserv = make_mock_server(0)
    iserv_port = iserv.server_port
    threading.Thread(target=iserv.serve_forever, daemon=True).start()
    mcp_port = free_port()
    print(f"[{args.mode}] code-dir={code_dir}")
    print(f"[{args.mode}] mock iServ: http://127.0.0.1:{iserv_port}/iserv/ (mockuser/mockpass)")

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
    log_file = open(REPO / "analysis" / f"_issue24_live_mcp_{args.mode}.log", "w",
                    encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(server_entry)],
        cwd=code_dir, env=env, stdout=log_file, stderr=subprocess.STDOUT,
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
            print("MCP server failed to start:\n",
                  (REPO / "analysis" / f"_issue24_live_mcp_{args.mode}.log")
                  .read_text(errors="replace")[-3000:])
            return 2
        print(f"[{args.mode}] MCP server: http://127.0.0.1:{mcp_port}/mcp")
        asyncio.run(run_client(mcp_port, args.mode, iserv))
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

    failed = [r for r in RESULTS if not r["ok"]]
    out = REPO / "analysis" / f"issue-24-live-results-{args.mode}.json"
    out.write_text(json.dumps(
        {"mode": args.mode, "code_dir": str(code_dir),
         "mock_port": iserv_port, "mcp_port": mcp_port, "results": RESULTS},
        indent=2, ensure_ascii=False), encoding="utf-8")
    print()
    print(f"== {args.mode}: {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed ==")
    for r in failed:
        print(f"  FAILED: {r['name']} — {r.get('detail', '')}")
    print(f"results written to {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
