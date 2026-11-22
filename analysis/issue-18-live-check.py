#!/usr/bin/env python3
"""Live MCP mock check for issue #18 (bundled reply resolution).

Starts
  1. the mock iServ server (analysis/mock_iserv.py, now with Matrix endpoints
     and a request log) on a RANDOM free port (make_mock_server(0)), and
  2. the REAL MCP server (iserv_mcp_server.py) as a subprocess on a random
     free port (plain HTTP, dummy bearer token, dummy credentials via env),

then performs real MCP-over-HTTP tool calls (initialize, tools/list,
tools/call) with mcp.client.streamable_http.streamablehttp_client:

  - context
  - messages  {"room_ids": [MOCK_ROOM_ID], "window_hours": 0}   (full history)
  - unread_messages {}

For every tool call it measures the wall time (time.perf_counter) and counts
the upstream requests the mock logged during that call, grouped by category —
in particular GET /_matrix/client/v3/rooms/{id}/event/{eventId} (the reply
event GETs of issue #18).

Usage:
    python analysis/issue-18-live-check.py                      # current branch code
    python analysis/issue-18-live-check.py --server-dir base    # base commit 9b2529e
    python analysis/issue-18-live-check.py --latency-ms 150     # simulated RTT
    python analysis/issue-18-live-check.py --max-event-gets 1   # assert acceptance

Exit code 0 = all plausibility + acceptance checks passed.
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
from typing import Any

import requests
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "analysis"))

from mock_iserv import MOCK_ROOM_ID, make_mock_server  # noqa: E402

BASE_COMMIT = "9b2529e"
TOKEN = "issue-18-live-check-bearer-token"  # dummy, tests only
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail and not condition else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def materialize_base(dest: Path) -> Path:
    """Write the base-commit (9b2529e) server files into dest via git show."""
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("iserv_mcp_server.py", "iserv_messenger_rooms.py", "iserv_homework.py"):
        proc = subprocess.run(
            ["git", "show", f"{BASE_COMMIT}:{name}"],
            cwd=REPO, capture_output=True, check=True,
        )
        (dest / name).write_bytes(proc.stdout)
    return dest


def categorize(entry: dict[str, str]) -> str:
    method, path = entry["method"], entry["path"]
    if path == "/_matrix/client/v3/sync":
        return "sync"
    if "/rooms/" in path and path.endswith("/messages"):
        return "messages_pages"
    if "/rooms/" in path and "/event/" in path:
        return "reply_event_gets"
    if "/rooms/" in path and path.endswith("/members"):
        return "members"
    if path == "/iserv/messenger/authenticate":
        return "messenger_authenticate"
    if path == "/iserv/messenger/api/lookup/account":
        return "displayname_lookup"
    if path.startswith(("/iserv/auth", "/iserv/app")) or path == "/iserv/":
        return "login_handshake"
    return f"other:{method} {path}"


def breakdown(entries: list[dict[str, str]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in entries:
        category = categorize(entry)
        counts[category] = counts.get(category, 0) + 1
    counts["TOTAL"] = len(entries)
    return counts


async def run_mcp_client(
    mcp_port: int,
    log: list[dict[str, str]],
    lock: threading.Lock,
    num_messages: int,
    num_replies: int,
) -> dict[str, Any]:
    """Run the MCP tool calls and return per-call metrics + payloads."""
    metrics: dict[str, Any] = {"calls": {}}

    def snapshot() -> int:
        with lock:
            return len(log)

    def new_entries(since: int) -> list[dict[str, str]]:
        with lock:
            return list(log[since:])

    url = f"http://127.0.0.1:{mcp_port}/mcp"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            check("tools/list contains messenger tools",
                  {"context", "list_rooms", "messages", "unread_messages"} <= names,
                  str(names))

            async def call(name: str, arguments: dict[str, Any]) -> tuple[Any, float, dict[str, int]]:
                before = snapshot()
                t0 = time.perf_counter()
                result = await session.call_tool(name, arguments)
                wall = time.perf_counter() - t0
                entries = new_entries(before)
                payload = [json.loads(block.text) for block in result.content]
                return payload, wall, breakdown(entries)

            # 1) context (uses get_unread_messages internally)
            payload, wall, counts = await call("context", {})
            metrics["calls"]["context"] = {"wall_s": round(wall, 4), "requests": counts}
            ctx = payload[0] if isinstance(payload, list) and payload and isinstance(payload[0], dict) else {}
            check("context: clock fields present",
                  {"current_date", "current_time", "weekday", "timezone"} <= set(ctx), str(ctx)[:200])
            check("context: unread_count == 3 (plausible)",
                  ctx.get("unread_count") == 3, str(ctx.get("unread_count")))
            check("context: no error object", "error" not in ctx, str(ctx.get("error")))

            # 2) messages with window_hours=0 -> full history (issue scenario)
            payload, wall, counts = await call(
                "messages", {"room_ids": [MOCK_ROOM_ID], "window_hours": 0}
            )
            metrics["calls"]["messages_window0"] = {"wall_s": round(wall, 4), "requests": counts}
            check("messages: one room entry", isinstance(payload, list) and len(payload) == 1, str(payload)[:200])
            room_entry = payload[0] if isinstance(payload, list) and payload else {}
            check("messages: room_id/room_name plausible",
                  room_entry.get("room_id") == MOCK_ROOM_ID and room_entry.get("room_name") == "Mockraum",
                  str({k: room_entry.get(k) for k in ("room_id", "room_name", "error")}))
            messages = room_entry.get("messages", [])
            check(f"messages: all {num_messages} events returned",
                  len(messages) == num_messages, f"got {len(messages)}")
            replies = [m for m in messages if isinstance(m.get("reply_to"), dict)]
            resolved = [m for m in replies if set(m["reply_to"]) != {"event_id"}]
            unresolved = [m for m in replies if set(m["reply_to"]) == {"event_id"}]
            check(f"messages: {num_replies + 1} replies present", len(replies) == num_replies + 1,
                  f"got {len(replies)}")
            check(f"messages: {num_replies} replies fully resolved (reply_to with event_id+sender+body+sent_at)",
                  len(resolved) == num_replies, f"got {len(resolved)}")
            check("messages: resolved reply_to keeps event_id and is backward compatible",
                  all({"event_id", "sender", "body", "sent_at"} <= set(m["reply_to"]) for m in resolved),
                  json.dumps(resolved[0]["reply_to"], ensure_ascii=False)[:200] if resolved else "")
            check("messages: exactly the ghost reply stays {'event_id': ...} (404 tolerated)",
                  len(unresolved) == 1 and unresolved[0]["reply_to"].get("event_id") == "$ghost-event",
                  json.dumps([m["reply_to"] for m in unresolved])[:200])
            check("messages: display names resolved in sender fields",
                  any(m["sender"] == "Alice Beispiel" for m in messages),
                  str(sorted({m["sender"] for m in messages})))
            event_gets = counts.get("reply_event_gets", 0)
            metrics["calls"]["messages_window0"]["reply_event_gets"] = event_gets
            print(f"  .. messages(window_hours=0): {len(messages)} msgs, {len(replies)} replies "
                  f"({len(resolved)} resolved), reply_event_gets={event_gets}, "
                  f"total_requests={counts.get('TOTAL')}, wall={wall:.3f}s")

            # 3) unread_messages
            payload, wall, counts = await call("unread_messages", {})
            metrics["calls"]["unread_messages"] = {"wall_s": round(wall, 4), "requests": counts}
            check("unread_messages: one room with 3 messages",
                  isinstance(payload, list) and len(payload) == 1
                  and len(payload[0].get("messages", [])) == 3,
                  str(payload)[:300])
            unread_replies = [m for room in payload if isinstance(room, dict)
                              for m in room.get("messages", []) if isinstance(m.get("reply_to"), dict)]
            unread_resolved = [m for m in unread_replies if set(m["reply_to"]) != {"event_id"}]
            check("unread_messages: reply in timeline resolved without event GET",
                  len(unread_replies) >= 1 and len(unread_resolved) == len(unread_replies)
                  and counts.get("reply_event_gets", 0) == 0,
                  f"replies={len(unread_replies)} resolved={len(unread_resolved)} "
                  f"event_gets={counts.get('reply_event_gets', 0)}")
            metrics["calls"]["unread_messages"]["reply_event_gets"] = counts.get("reply_event_gets", 0)
            print(f"  .. unread_messages: event_gets={counts.get('reply_event_gets', 0)}, "
                  f"total_requests={counts.get('TOTAL')}, wall={wall:.3f}s")

            # 4) no credential leaks
            result = await session.call_tool("messages", {"room_ids": [MOCK_ROOM_ID], "window_hours": 1})
            serialized = json.dumps([b.model_dump(mode="json") for b in result.content], ensure_ascii=False)
            check("no bearer token / password / access_token / cookies in results",
                  TOKEN not in serialized and "mockpass" not in serialized
                  and "access_token" not in serialized and "IServSAT" not in serialized
                  and "mock-matrix-access-token" not in serialized)

    return metrics


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-dir", choices=("repo", "base"), default="repo",
                        help="'repo' = current worktree code, 'base' = materialize 9b2529e via git show")
    parser.add_argument("--latency-ms", type=float, default=0.0, help="simulated RTT per mock request")
    parser.add_argument("--num-messages", type=int, default=500)
    parser.add_argument("--num-replies", type=int, default=100)
    parser.add_argument("--max-event-gets", type=int, default=None,
                        help="assert reply_event_gets of messages(window_hours=0) <= this value")
    parser.add_argument("--label", default=None, help="label for the results JSON file")
    parser.add_argument("--out", default=None, help="path of the results JSON (default: analysis/issue-18-live-results-<label>.json)")
    args = parser.parse_args()

    server_dir = REPO if args.server_dir == "repo" else materialize_base(REPO / "analysis" / f"_base_{BASE_COMMIT}")
    label = args.label or args.server_dir

    iserv = make_mock_server(
        0, num_messages=args.num_messages, num_replies=args.num_replies, latency_ms=args.latency_ms
    )
    iserv_port = iserv.server_port
    threading.Thread(target=iserv.serve_forever, daemon=True).start()
    mcp_port = free_port()
    print(f"mock iServ (web+matrix, {args.num_messages} msgs / {args.num_replies} replies, "
          f"latency={args.latency_ms} ms): http://127.0.0.1:{iserv_port}/iserv/  (mockuser/mockpass)")
    print(f"MCP server code: {server_dir}")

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
    log_file = open(REPO / "analysis" / "_issue18_mcp_server.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(server_dir / "iserv_mcp_server.py")],
        cwd=server_dir, env=env, stdout=log_file, stderr=subprocess.STDOUT,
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
            out = (REPO / "analysis" / "_issue18_mcp_server.log").read_text(encoding="utf-8", errors="replace")
            print("MCP server failed to start:\n", out[-3000:])
            return 1
        print(f"MCP server: http://127.0.0.1:{mcp_port}/mcp (bearer auth)")

        t0 = time.perf_counter()
        metrics = asyncio.run(run_mcp_client(
            mcp_port, iserv.request_log, iserv.request_lock,
            args.num_messages, args.num_replies,
        ))
        metrics["total_client_wall_s"] = round(time.perf_counter() - t0, 4)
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

    metrics["config"] = {
        "server_dir": str(server_dir),
        "base_commit": BASE_COMMIT if args.server_dir == "base" else None,
        "latency_ms": args.latency_ms,
        "num_messages": args.num_messages,
        "num_replies": args.num_replies,
        "mock_port": iserv_port,
        "mcp_port": mcp_port,
    }
    metrics["mock_request_log_total"] = len(iserv.request_log)
    metrics["mock_request_log_breakdown"] = breakdown(list(iserv.request_log))

    # acceptance: reply event GETs for the full-history messages call
    event_gets = metrics["calls"]["messages_window0"].get("reply_event_gets")
    if args.max_event_gets is not None:
        check(f"ACCEPTANCE: reply_event_gets ({event_gets}) <= {args.max_event_gets} (was O(R)={args.num_replies + 1})",
              event_gets is not None and event_gets <= args.max_event_gets, str(event_gets))

    out_path = Path(args.out) if args.out else REPO / "analysis" / f"issue-18-live-results-{label}.json"
    out_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nresults written to {out_path}")

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n== plausibility summary: {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed ==")
    for name, ok, detail in failed:
        print(f"  FAILED: {name} — {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
