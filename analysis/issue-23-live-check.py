#!/usr/bin/env python3
"""Live MCP check for issue #23 (faster message pagination).

Starts
  1. the mock iServ backend (analysis/mock_iserv.py, ``make_mock_server(0)``
     = random free port) with Matrix messenger fixtures, a request log and an
     optional artificial per-request delay (``--delay``, simulates RTT), and
  2. the REAL MCP server as a local subprocess (plain HTTP, bearer token,
     ``MCP_TLS_ENABLED=false``, random free MCP port) from ``--code-dir``,

then performs real MCP-over-HTTP tool calls (``mcp.client.streamable_http.
streamablehttp_client``) and checks plausibility + counts upstream requests
per tool call via the mock request log, measuring wall time per call.

Use ``--code-dir analysis/_base`` to measure the BASE commit 9b2529e
("BEFORE") and ``--code-dir .`` for the current branch ("AFTER"); both runs
use the identical mock data, so request counts / wall times are comparable.

Usage:
    python analysis/issue-23-live-check.py --label AFTER --code-dir .
    python analysis/issue-23-live-check.py --label BEFORE --code-dir analysis/_base

Exit code 0 = all plausibility checks passed. A JSON summary is written to
``analysis/issue-23-live-<label>.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

import requests
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "analysis"))

from mock_iserv import (  # noqa: E402
    BIG_ROOM_ID,
    BIG_ROOM_MESSAGE_COUNT,
    MATRIX_ACCESS_TOKEN,
    SMALL_ROOM_ID,
    make_mock_server,
)

TOKEN = "issue-23-live-bearer-token"
RESULTS: list[tuple[str, bool, str]] = []
SUMMARY: dict = {"calls": [], "checks": []}


def check(name: str, condition: bool, detail: str = "") -> bool:
    ok = bool(condition)
    RESULTS.append((name, ok, detail))
    SUMMARY["checks"].append({"name": name, "ok": ok, "detail": detail})
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return ok


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def iso_z(ts_ms: int) -> str:
    return (
        datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def messages_requests(log_slice: list[dict]) -> list[dict]:
    return [e for e in log_slice if e["path"].endswith("/messages")]


async def run_client(mcp_port: int, srv) -> None:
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

            async def call(tool: str, arguments: dict):
                """One MCP tool call with wall-time + upstream-request attribution."""
                before = len(srv.request_log)
                t0 = time.perf_counter()
                result = await session.call_tool(tool, arguments)
                wall = time.perf_counter() - t0
                slice_ = srv.request_log[before:]
                msgs = messages_requests(slice_)
                entry = {
                    "tool": tool,
                    "arguments": arguments,
                    "wall_seconds": round(wall, 4),
                    "upstream_requests_total": len(slice_),
                    "messages_requests": len(msgs),
                    "messages_limits": [e["limit"] for e in msgs],
                    "messages_from_tokens": [
                        (parse_qs(e["query"]).get("from") or [None])[0] for e in msgs
                    ],
                }
                SUMMARY["calls"].append(entry)
                print(f"== {tool} {json.dumps(arguments, ensure_ascii=False)}: "
                      f"{wall:.3f}s, {len(slice_)} upstream requests "
                      f"({len(msgs)} /messages, limits={entry['messages_limits']})")
                return [json.loads(b.text) for b in result.content]

            big = srv.matrix_rooms[BIG_ROOM_ID]
            small = srv.matrix_rooms[SMALL_ROOM_ID]
            big_events = big["events"]

            # -- 1) list_rooms -------------------------------------------------
            payload = await call("list_rooms", {})
            rooms = {r["room_id"]: r for r in payload}
            check("list_rooms returns both rooms",
                  set(rooms) == {BIG_ROOM_ID, SMALL_ROOM_ID}, str(sorted(rooms)))
            check("list_rooms names resolved",
                  rooms.get(BIG_ROOM_ID, {}).get("name") == "Großer Raum"
                  and rooms.get(SMALL_ROOM_ID, {}).get("name") == "Kleiner Raum")

            # -- 2) messages, full history (window_hours=0) --------------------
            payload = await call("messages", {"room_ids": [BIG_ROOM_ID], "window_hours": 0})
            check("full history: exactly one room entry", len(payload) == 1)
            entry = payload[0]
            check("full history: room_id/room_name",
                  entry["room_id"] == BIG_ROOM_ID and entry["room_name"] == "Großer Raum")
            msgs = entry["messages"]
            check("full history: all 5000 messages returned",
                  len(msgs) == BIG_ROOM_MESSAGE_COUNT, f"got {len(msgs)}")
            check("full history: newest first",
                  msgs[0]["body"] == f"Nachricht {BIG_ROOM_MESSAGE_COUNT - 1} im großen Raum"
                  and msgs[-1]["body"] == "Nachricht 0 im großen Raum")
            check("full history: strictly descending sent_at",
                  all(msgs[i]["sent_at"] >= msgs[i + 1]["sent_at"] for i in range(len(msgs) - 1)))
            check("full history: display names resolved via lookup",
                  {m["sender"] for m in msgs} == {"User alice", "User bob"},
                  str({m["sender"] for m in msgs}))
            check("full history: slim message fields",
                  all(set(m) == {"sender", "body", "sent_at"} for m in msgs))
            call_entry = SUMMARY["calls"][-1]
            limit_used = int(call_entry["messages_limits"][0]) if call_entry["messages_limits"] else None
            expected_pages = -(-BIG_ROOM_MESSAGE_COUNT // limit_used) + 1 if limit_used else None
            check("full history: /messages request count == ceil(5000/limit)+1",
                  call_entry["messages_requests"] == expected_pages,
                  f"got {call_entry['messages_requests']}, expected {expected_pages} (limit={limit_used})")
            check("issue #23 acceptance: significantly fewer than 50 data pages for 5000 messages",
                  call_entry["messages_requests"] - 1 < 50,
                  f"data pages = {call_entry['messages_requests'] - 1}, limit={limit_used}")
            full_history_stats = {
                "messages_requests": call_entry["messages_requests"],
                "limit": limit_used,
                "wall_seconds": call_entry["wall_seconds"],
                "total_upstream": call_entry["upstream_requests_total"],
                "message_count": len(msgs),
            }
            SUMMARY["full_history"] = full_history_stats

            # -- 3) messages, default window (24 h) ----------------------------
            now_ms = int(time.time() * 1000)
            expected_24h = sum(
                1 for e in big_events if e["origin_server_ts"] >= now_ms - 24 * 3600 * 1000
            )
            payload = await call("messages", {"room_ids": [BIG_ROOM_ID]})
            msgs24 = payload[0]["messages"]
            window_start = datetime.fromtimestamp(
                (now_ms - 24 * 3600 * 1000) / 1000, tz=timezone.utc
            ) - timedelta(seconds=1)  # 1 s tolerance for clock drift
            check("default window: all messages within last 24 h",
                  all(
                      datetime.fromisoformat(m["sent_at"].replace("Z", "+00:00")) >= window_start
                      for m in msgs24
                  ))
            check("default window: count matches mock data (early stop at lower bound)",
                  abs(len(msgs24) - expected_24h) <= 1,
                  f"got {len(msgs24)}, expected ~{expected_24h}")
            call_entry = SUMMARY["calls"][-1]
            check("default window: early stop — few /messages requests",
                  1 <= call_entry["messages_requests"] <= 2,
                  f"got {call_entry['messages_requests']}")
            SUMMARY["default_window"] = {
                "messages_requests": call_entry["messages_requests"],
                "wall_seconds": call_entry["wall_seconds"],
                "message_count": len(msgs24),
                "expected_24h": expected_24h,
            }

            # -- 4) messages with explicit since/until (semantics exact) -------
            ev_since = big_events[1000]["origin_server_ts"]
            ev_until = big_events[2000]["origin_server_ts"]
            payload = await call("messages", {
                "room_ids": [BIG_ROOM_ID],
                "since": iso_z(ev_since),
                "until": iso_z(ev_until),
            })
            msgs_su = payload[0]["messages"]
            bodies = {m["body"] for m in msgs_su}
            check("since/until: exactly events [since, until) -> indices 1000..1999",
                  len(msgs_su) == 1000, f"got {len(msgs_su)}")
            check("since is INCLUSIVE (event exactly at since included)",
                  "Nachricht 1000 im großen Raum" in bodies)
            check("until is EXCLUSIVE (event exactly at until excluded)",
                  "Nachricht 2000 im großen Raum" not in bodies)
            check("since/until: newest first",
                  msgs_su[0]["body"] == "Nachricht 1999 im großen Raum")
            SUMMARY["since_until"] = {
                "messages_requests": SUMMARY["calls"][-1]["messages_requests"],
                "wall_seconds": SUMMARY["calls"][-1]["wall_seconds"],
                "message_count": len(msgs_su),
            }

            # -- 5) small room: replies + display names -------------------------
            payload = await call("messages", {"room_ids": [SMALL_ROOM_ID]})
            msgs_small = payload[0]["messages"]
            check("small room: 3 messages, newest first",
                  [m["body"] for m in msgs_small]
                  == ["Zweite Nachricht", "Antwort darauf", "Hallo im kleinen Raum"],
                  str([m["body"] for m in msgs_small]))
            reply_msg = next(m for m in msgs_small if m["body"] == "Antwort darauf")
            check("small room: reply_to resolved to full referenced message",
                  isinstance(reply_msg.get("reply_to"), dict)
                  and reply_msg["reply_to"].get("event_id") == "$small0"
                  and reply_msg["reply_to"].get("body") == "Hallo im kleinen Raum"
                  and reply_msg["reply_to"].get("sender") == "User alice",
                  json.dumps(reply_msg.get("reply_to"))[:200])
            orig = next(m for m in msgs_small if m["body"] == "Hallo im kleinen Raum")
            check("small room: referenced message carries event_id",
                  orig.get("event_id") == "$small0")
            check("small room: senders resolved",
                  {m["sender"] for m in msgs_small} == {"User alice", "User bob"})

            # -- 6) unread_messages + context -----------------------------------
            payload = await call("unread_messages", {})
            check("unread_messages: one room with 2 unread",
                  len(payload) == 1 and payload[0]["room_id"] == SMALL_ROOM_ID
                  and len(payload[0]["messages"]) == 2,
                  json.dumps(payload)[:200])
            check("unread_messages: room name", payload and payload[0]["room_name"] == "Kleiner Raum")
            payload = await call("context", {})
            ctx = payload[0]
            check("context: clock fields + unread_count == 2",
                  ctx.get("unread_available") is True and ctx.get("unread_count") == 2
                  and {"current_date", "current_time", "weekday", "timezone"} <= set(ctx),
                  json.dumps(ctx)[:200])

            # -- 7) homework still works (mock exercise module) -----------------
            payload = await call("homework", {"limit": 2})
            check("homework: 2 entries, plausible", isinstance(payload, list) and len(payload) == 2
                  and all(e.get("id") and e["due_date"].endswith("Z") for e in payload))

            # -- 8) no credential leaks ----------------------------------------
            # re-run one messenger call and inspect raw serialized content
            result = await session.call_tool("messages", {"room_ids": [SMALL_ROOM_ID]})
            serialized = json.dumps(
                [b.model_dump(mode="json") for b in result.content], ensure_ascii=False
            )
            check("no token/cookie/password leaks in tool results",
                  MATRIX_ACCESS_TOKEN not in serialized and TOKEN not in serialized
                  and "mockpass" not in serialized and "IServSAT" not in serialized
                  and "IServSession" not in serialized and "access_token" not in serialized)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--code-dir", default=".", help="dir containing iserv_mcp_server.py (default: repo root)")
    parser.add_argument("--label", default="run", help="label for the JSON summary file")
    parser.add_argument("--delay", type=float, default=0.05, help="artificial per-request delay in the mock (s)")
    args = parser.parse_args()

    code_dir = (REPO / args.code_dir).resolve()
    if not (code_dir / "iserv_mcp_server.py").exists():
        print(f"code-dir {code_dir} has no iserv_mcp_server.py")
        return 2

    srv = make_mock_server(0)
    srv.request_delay = args.delay
    iserv_port = srv.server_port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    mcp_port = free_port()
    print(f"[{args.label}] mock iServ: http://127.0.0.1:{iserv_port} (delay={args.delay}s/req)")
    print(f"[{args.label}] code-dir: {code_dir}")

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
    log_path = REPO / "analysis" / f"_mcp_server_issue23_{args.label}.log"
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(code_dir / "iserv_mcp_server.py")],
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
            print("MCP server failed to start:\n", log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
            return 1
        print(f"[{args.label}] MCP server: http://127.0.0.1:{mcp_port}/mcp")
        asyncio.run(run_client(mcp_port, srv))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log_file.close()
        srv.shutdown()
        srv.server_close()

    failed = [r for r in RESULTS if not r[1]]
    print()
    print(f"[{args.label}] == summary: {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed ==")
    for name, ok, detail in failed:
        print(f"  FAILED: {name} — {detail}")
    SUMMARY["label"] = args.label
    SUMMARY["code_dir"] = str(code_dir)
    SUMMARY["mock_delay_seconds"] = args.delay
    SUMMARY["passed"] = len(RESULTS) - len(failed)
    SUMMARY["total"] = len(RESULTS)
    out = REPO / "analysis" / f"issue-23-live-{args.label}.json"
    out.write_text(json.dumps(SUMMARY, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[{args.label}] JSON summary written to {out.name}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
