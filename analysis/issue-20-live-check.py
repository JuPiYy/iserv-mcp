#!/usr/bin/env python3
"""Live MCP mock check for issue #20 (lightweight `context`).

Starts
  1. the extended mock iServ backend (analysis/mock_iserv.py,
     make_mock_server(0) -> randomized free port) with a per-request log, and
  2. the REAL MCP server (iserv_mcp_server.py) as a local subprocess on a
     randomized free port (plain HTTP, bearer token, MCP_TLS_ENABLED=false),

then performs real MCP-over-HTTP tool calls via streamablehttp_client and
measures, per tool call:

  * wall time (time.perf_counter around session.call_tool),
  * number of upstream requests (diff of the mock's server.request_log),
  * sync payload size (response_bytes of /_matrix/client/v3/sync entries),
  * lookup / members / reply-event request counts.

Usage:

    python analysis/issue-20-live-check.py                      # this branch
    python analysis/issue-20-live-check.py --server-dir analysis/_base_snapshot --label base-9b2529e

The second form measures the BASE commit (9b2529e) for the
before/after comparison. Results are printed and written to
analysis/issue-20-live-check-results.json.

Exit code 0 = all plausibility/acceptance checks passed.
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

from mock_iserv import make_mock_server  # noqa: E402

TOKEN = "issue-20-live-check-bearer-token"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail and not condition else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def dead_port() -> int:
    """A port on which nothing listens (for the unreachable-iServ error case)."""
    port = free_port()
    return port


def start_mcp_subprocess(server_dir: Path, iserv_url: str, mcp_port: int,
                         log_path: Path) -> subprocess.Popen:
    env = {
        **os.environ,
        "ISERV_URL": iserv_url,
        "ISERV_USERNAME": "mockuser",
        "ISERV_PASSWORD": "mockpass",
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(mcp_port),
        "MCP_PATH": "/mcp",
        "MCP_API_TOKEN": TOKEN,
        "MCP_TLS_ENABLED": "false",
    }
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(server_dir / "iserv_mcp_server.py")],
        cwd=server_dir,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    proc._issue20_log_file = log_file  # type: ignore[attr-defined]
    return proc


def wait_until_up(mcp_port: int, proc: subprocess.Popen, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline and proc.poll() is None:
        try:
            requests.get(
                f"http://127.0.0.1:{mcp_port}/mcp",
                headers={"Authorization": f"Bearer {TOKEN}"},
                timeout=2,
            )
            return True
        except requests.RequestException:
            time.sleep(0.2)
    return False


def stop_mcp_subprocess(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
    log_file = getattr(proc, "_issue20_log_file", None)
    if log_file is not None:
        log_file.close()


def summarize_requests(entries: list[dict[str, Any]]) -> dict[str, Any]:
    sync_entries = [e for e in entries if e["path"] == "/_matrix/client/v3/sync"]
    return {
        "total": len(entries),
        "paths": [f"{e['method']} {e['path']}" for e in entries],
        "sync_count": len(sync_entries),
        "sync_payload_bytes": sum(e["response_bytes"] for e in sync_entries),
        "lookup_count": sum(
            1 for e in entries if e["path"] == "/iserv/messenger/api/lookup/account"
        ),
        "members_count": sum(1 for e in entries if e["path"].endswith("/members")),
        "reply_event_count": sum(
            1 for e in entries if "/event/" in e["path"]
        ),
        "messages_count": sum(1 for e in entries if e["path"].endswith("/messages")),
    }


async def call_and_measure(session: ClientSession, request_log: list[dict[str, Any]],
                           tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    mark = len(request_log)
    start = time.perf_counter()
    result = await session.call_tool(tool, arguments)
    wall = time.perf_counter() - start
    entries = request_log[mark:]
    payloads = []
    for block in result.content:
        if getattr(block, "type", None) == "text":
            try:
                payloads.append(json.loads(block.text))
            except (ValueError, TypeError):
                payloads.append(block.text)
        else:
            payloads.append({"resource": str(getattr(block, "type", "?"))})
    return {
        "tool": tool,
        "arguments": arguments,
        "wall_seconds": round(wall, 4),
        "requests": summarize_requests(entries),
        "result": payloads[0] if len(payloads) == 1 else payloads,
    }


async def run_tool_calls(mcp_port: int, request_log: list[dict[str, Any]],
                         calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    url = f"http://127.0.0.1:{mcp_port}/mcp"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    measured: list[dict[str, Any]] = []
    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            check("tools/list contains all six tools",
                  {"context", "list_rooms", "messages", "unread_messages",
                   "download_media", "homework"} <= names, str(names))
            for tool, arguments in calls:
                print(f"  -> call_tool {tool} {json.dumps(arguments)[:80]}")
                measured.append(await call_and_measure(session, request_log, tool, arguments))
    return measured


def check_context_result(call: dict[str, Any], label: str, expect_unread: int) -> None:
    result = call["result"]
    ok_fields = all(
        key in result
        for key in ("current_date", "current_time", "weekday", "timezone", "timezone_offset")
    )
    check(f"[{label}] context: clock fields present", ok_fields, json.dumps(result)[:200])
    check(f"[{label}] context: unread_available == {expect_unread > 0}",
          result.get("unread_available") is (expect_unread > 0), json.dumps(result)[:200])
    check(f"[{label}] context: unread_count == {expect_unread}",
          result.get("unread_count") == expect_unread, json.dumps(result)[:200])
    check(f"[{label}] context: no error object on success", "error" not in result,
          json.dumps(result)[:200])
    req = call["requests"]
    check(f"[{label}] context: exactly 1 sync request", req["sync_count"] == 1,
          json.dumps(req))
    check(f"[{label}] context: no lookup/members/reply-event/messages requests",
          req["lookup_count"] == 0 and req["members_count"] == 0
          and req["reply_event_count"] == 0 and req["messages_count"] == 0,
          json.dumps(req))
    print(f"    [{label}] context: {req['total']} upstream requests, "
          f"sync payload {req['sync_payload_bytes']} B, wall {call['wall_seconds']} s")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server-dir", default=str(REPO),
                        help="directory containing iserv_mcp_server.py to run "
                             "(default: repo = this branch; use analysis/_base_snapshot for base)")
    parser.add_argument("--label", default=None)
    args = parser.parse_args()

    server_dir = Path(args.server_dir).resolve()
    label = args.label or server_dir.name
    print(f"== issue-20 live check: label={label} server_dir={server_dir}")

    iserv = make_mock_server(0)  # port 0 = randomized free port
    iserv_port = iserv.server_port
    threading.Thread(target=iserv.serve_forever, daemon=True).start()
    request_log: list[dict[str, Any]] = iserv.request_log  # type: ignore[attr-defined]
    print(f"mock iServ: http://127.0.0.1:{iserv_port}/iserv/ (user=mockuser pass=mockpass)")

    mcp_port = free_port()
    proc = start_mcp_subprocess(
        server_dir, f"http://127.0.0.1:{iserv_port}", mcp_port,
        REPO / "analysis" / "_mcp_server_issue20.log",
    )
    summary: dict[str, Any] = {"label": label, "server_dir": str(server_dir),
                               "iserv_port": iserv_port, "mcp_port": mcp_port, "calls": []}
    try:
        if not wait_until_up(mcp_port, proc):
            log = (REPO / "analysis" / "_mcp_server_issue20.log").read_text(
                encoding="utf-8", errors="replace")
            print("MCP server failed to start:\n", log[-3000:])
            return 1
        print(f"MCP server: http://127.0.0.1:{mcp_port}/mcp (bearer auth)")

        calls = [
            ("context", {}),
            ("context", {}),  # second call: same lightweight pattern
            ("unread_messages", {}),
            ("messages", {"room_ids": ["!alpha:server"]}),
            ("list_rooms", {}),
            ("homework", {}),
        ]
        measured = asyncio.run(run_tool_calls(mcp_port, request_log, calls))
        summary["calls"] = measured

        print("\n== plausibility checks ==")
        context_calls = [c for c in measured if c["tool"] == "context"]
        # Mock data: !alpha count=3 (in window), !beta count=2 (in window),
        # !delta count=2 but newest event 30h old (outside 24h window) -> 5
        EXPECT_UNREAD = 5
        for i, call in enumerate(context_calls):
            check_context_result(call, f"{label} context#{i + 1}", EXPECT_UNREAD)

        # context must be cheaper than the full unread resolution
        unread_call = next(c for c in measured if c["tool"] == "unread_messages")
        ctx = context_calls[0]
        check(f"[{label}] context uses fewer requests than unread_messages",
              ctx["requests"]["total"] < unread_call["requests"]["total"],
              f"context={ctx['requests']['total']} unread_messages={unread_call['requests']['total']}")
        check(f"[{label}] context sync payload smaller than unread_messages sync payload",
              0 < ctx["requests"]["sync_payload_bytes"] < unread_call["requests"]["sync_payload_bytes"],
              f"context={ctx['requests']['sync_payload_bytes']}B "
              f"unread_messages={unread_call['requests']['sync_payload_bytes']}B")

        # unread_messages: full resolution still works (2 rooms, names resolved,
        # reply resolved, 5 messages total)
        unread_result = unread_call["result"]
        check(f"[{label}] unread_messages returns a list of rooms",
              isinstance(unread_result, list) and len(unread_result) == 2,
              json.dumps(unread_result)[:300])
        if isinstance(unread_result, list) and len(unread_result) == 2:
            by_id = {r["room_id"]: r for r in unread_result}
            check(f"[{label}] unread_messages: alpha has 3 messages, name 'Klasse 8a'",
                  len(by_id.get("!alpha:server", {}).get("messages", [])) == 3
                  and by_id["!alpha:server"]["room_name"] == "Klasse 8a",
                  json.dumps(by_id.get("!alpha:server"))[:300])
            check(f"[{label}] unread_messages: beta name resolved via members+lookup",
                  by_id.get("!beta:server", {}).get("room_name") == "Anna Beispiel, Ben Muster",
                  json.dumps(by_id.get("!beta:server"))[:200])
            alpha_msgs = by_id["!alpha:server"]["messages"]
            check(f"[{label}] unread_messages: senders resolved to display names",
                  all(m["sender"] in ("Anna Beispiel", "Ben Muster") for m in alpha_msgs),
                  json.dumps(alpha_msgs)[:300])
            check(f"[{label}] unread_messages: reply_to resolved on the reply message",
                  any(isinstance(m.get("reply_to"), dict) and m["reply_to"].get("body") == "ungelesen eins"
                      for m in alpha_msgs),
                  json.dumps(alpha_msgs)[:400])
            total_msgs = sum(len(r["messages"]) for r in unread_result)
            check(f"[{label}] unread_messages total messages == {EXPECT_UNREAD} (matches context)",
                  total_msgs == EXPECT_UNREAD, str(total_msgs))

        # messages on !alpha:server -> 3 in-window messages (single room may be
        # serialized as one dict block instead of a one-element list)
        messages_call = next(c for c in measured if c["tool"] == "messages")
        msgs_result = messages_call["result"]
        msg_entries = msgs_result if isinstance(msgs_result, list) else [msgs_result]
        check(f"[{label}] messages !alpha -> 1 room entry with 3 messages",
              len(msg_entries) == 1 and len(msg_entries[0]["messages"]) == 3,
              json.dumps(msgs_result)[:300])

        # list_rooms: 4 rooms with names
        rooms_call = next(c for c in measured if c["tool"] == "list_rooms")
        rooms_result = rooms_call["result"]
        check(f"[{label}] list_rooms returns 4 rooms with room_id+name",
              isinstance(rooms_result, list) and len(rooms_result) == 4
              and all("room_id" in r and "name" in r for r in rooms_result),
              json.dumps(rooms_result)[:300])

        # homework still works through the same mock (web endpoints untouched)
        hw_call = next(c for c in measured if c["tool"] == "homework")
        hw_result = hw_call["result"]
        check(f"[{label}] homework returns the 4 mock exercises",
              isinstance(hw_result, list) and [e["id"] for e in hw_result] == [9001, 101, 202, 303],
              json.dumps(hw_result)[:200])

        # no credential leaks anywhere
        serialized = json.dumps(summary["calls"], ensure_ascii=False, default=str)
        check(f"[{label}] no tokens/cookies/passwords in tool results",
              TOKEN not in serialized and "IServSAT" not in serialized
              and "IServSession" not in serialized and "mockpass" not in serialized
              and "mock-matrix-access-token" not in serialized)

        # ---- error case: iServ unreachable -> clock fields + error object ----
        print("\n== error case: iServ unreachable ==")
        stop_mcp_subprocess(proc)
        dead = dead_port()
        err_port = free_port()
        err_proc = start_mcp_subprocess(
            server_dir, f"http://127.0.0.1:{dead}", err_port,
            REPO / "analysis" / "_mcp_server_issue20_err.log",
        )
        try:
            if not wait_until_up(err_port, err_proc):
                print("error-case MCP server failed to start")
                return 1
            err_measured = asyncio.run(run_tool_calls(
                err_port, request_log, [("context", {})]))
            err_call = err_measured[0]
            summary["error_case"] = err_call
            res = err_call["result"]
            check(f"[{label}] context (iServ down): clock fields present",
                  all(k in res for k in ("current_date", "current_time", "weekday",
                                         "timezone", "timezone_offset")),
                  json.dumps(res)[:300])
            check(f"[{label}] context (iServ down): unread_available/unread_count null",
                  res.get("unread_available") is None and res.get("unread_count") is None,
                  json.dumps(res)[:300])
            check(f"[{label}] context (iServ down): embedded error object, no hard failure",
                  isinstance(res.get("error"), dict) and res["error"].get("code"),
                  json.dumps(res)[:300])
            print(f"    [{label}] error case result: {json.dumps(res, ensure_ascii=False)[:300]}")
        finally:
            stop_mcp_subprocess(err_proc)
    finally:
        stop_mcp_subprocess(proc) if proc.poll() is None else None
        iserv.shutdown()
        iserv.server_close()

    out_path = REPO / "analysis" / "issue-20-live-check-results.json"
    results = {"label": label, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "summary": summary, "checks": RESULTS}
    try:
        existing = json.loads(out_path.read_text(encoding="utf-8")) if out_path.exists() else {}
    except ValueError:
        existing = {}
    existing[label] = results
    out_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2, default=str),
                        encoding="utf-8")

    failed = [r for r in RESULTS if not r[1]]
    print()
    print(f"== [{label}] summary: {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed ==")
    for name, ok, detail in failed:
        print(f"  FAILED: {name} — {detail}")
    print("\n== per-call measurements ==")
    for call in summary["calls"]:
        req = call["requests"]
        print(f"  {call['tool']:<16} wall={call['wall_seconds']:>7}s  requests={req['total']:>2}  "
              f"sync={req['sync_count']} ({req['sync_payload_bytes']}B)  "
              f"lookup={req['lookup_count']} members={req['members_count']} "
              f"reply_events={req['reply_event_count']} messages={req['messages_count']}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
