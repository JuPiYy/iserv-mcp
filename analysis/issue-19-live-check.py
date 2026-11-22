#!/usr/bin/env python3
"""Live MCP check for issue #19 (one Matrix sync for all room_ids in `messages`).

Runs TWO phases against the SAME mock iServ (random free port, optional
simulated per-request latency):

  1. "baseline" — the MCP server subprocess runs from ``analysis/_baseline_repo``
     (the unmodified files of commit 9b2529e, materialized via ``git show``),
  2. "branch"   — the MCP server subprocess runs from the worktree (this branch).

Each phase starts the real MCP server as a subprocess (plain HTTP, bearer token,
random free MCP port, MCP_TLS_ENABLED=false) and performs REAL MCP tool calls
over ``mcp.client.streamable_http.streamablehttp_client``:

  * ``list_rooms``                (discover room_ids; plausibility)
  * ``messages`` with 5 room_ids  (4 valid from list_rooms + 1 unknown "!unknown:mock")
  * ``unread_messages``           (plausibility)
  * ``context``                   (plausibility: clock fields + unread_count)

For every tool call the wall time (``time.perf_counter()``) and the number of
upstream requests (from the mock's ``request_log``, categorized) are recorded.

Acceptance criteria of issue #19 are asserted on the branch phase:
  * ``messages`` with N room_ids causes EXACTLY 1 ``/_matrix/client/v3/sync``
    in the mock log (baseline: N syncs),
  * the unknown room_id still yields an ``invalid_room`` error entry without
    aborting the other rooms,
  * the ``messages`` payload is identical to the baseline payload (results
    unchanged) and contains no credentials.

Results (incl. before/after request counts and wall times) are written to
``analysis/issue-19-live-results.json``. Exit code 0 = all checks passed.

Usage:
    python analysis/issue-19-live-check.py [--latency 0.05] [--room-count 5]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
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

BASELINE_COMMIT = "9b2529e"
BASELINE_DIR = REPO / "analysis" / "_baseline_repo"
TOKEN = "issue-19-live-check-bearer-token"
UNKNOWN_ROOM_ID = "!unknown:mock"
RESULTS_PATH = REPO / "analysis" / "issue-19-live-results.json"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(condition), detail))
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail and not condition else ""))


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def categorize(entries: list[dict]) -> dict[str, int]:
    cats = {
        "sync": 0,
        "members": 0,
        "lookup": 0,
        "messages": 0,
        "event": 0,
        "login_setup": 0,
        "other": 0,
    }
    for entry in entries:
        path = entry["path"]
        if path == "/_matrix/client/v3/sync":
            cats["sync"] += 1
        elif re.search(r"/_matrix/client/v3/rooms/[^/]+/members$", path):
            cats["members"] += 1
        elif path == "/iserv/messenger/api/lookup/account":
            cats["lookup"] += 1
        elif re.search(r"/_matrix/client/v3/rooms/[^/]+/messages$", path):
            cats["messages"] += 1
        elif re.search(r"/_matrix/client/v3/rooms/[^/]+/event/[^/]+$", path):
            cats["event"] += 1
        elif path in (
            "/iserv/auth/login",
            "/iserv/auth/auth",
            "/iserv/app/authentication/redirect",
            "/iserv/",
            "/iserv/messenger/authenticate",
        ):
            cats["login_setup"] += 1
        else:
            cats["other"] += 1
    cats["total"] = len(entries)
    return cats


def materialize_baseline() -> Path:
    """Write the unmodified 9b2529e sources into analysis/_baseline_repo."""
    BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    for fname in ("iserv_mcp_server.py", "iserv_messenger_rooms.py", "iserv_homework.py"):
        proc = subprocess.run(
            ["git", "-C", str(REPO), "show", f"{BASELINE_COMMIT}:{fname}"],
            capture_output=True,
            check=True,
        )
        (BASELINE_DIR / fname).write_bytes(proc.stdout)
    return BASELINE_DIR


def start_mcp_subprocess(cwd: Path, iserv_port: int, mcp_port: int) -> subprocess.Popen:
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
    log_file = open(REPO / "analysis" / f"_mcp_server_{cwd.name}.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(cwd / "iserv_mcp_server.py")],
        cwd=cwd,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    # keep the handle so the caller can close it
    proc._log_file = log_file  # type: ignore[attr-defined]
    return proc


def wait_until_up(proc: subprocess.Popen, mcp_port: int) -> bool:
    deadline = time.time() + 30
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


async def run_phase_client(
    mcp_port: int,
    request_log: list[dict],
    room_count: int,
) -> dict[str, Any]:
    """Perform the real MCP tool calls for one phase; return stats + payloads."""
    url = f"http://127.0.0.1:{mcp_port}/mcp"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    out: dict[str, Any] = {}
    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            out["tool_names"] = sorted(t.name for t in tools.tools)

            async def call_tool(name: str, arguments: dict) -> tuple[list, float, dict]:
                mark = len(request_log)
                t0 = time.perf_counter()
                result = await session.call_tool(name, arguments)
                wall = time.perf_counter() - t0
                reqs = categorize(request_log[mark:])
                payload = [json.loads(b.text) for b in result.content]
                return payload, wall, reqs

            # 1) list_rooms — discover room_ids, plausibility
            rooms_payload, wall, reqs = await call_tool("list_rooms", {})
            out["list_rooms"] = {"wall_s": wall, "requests": reqs, "payload": rooms_payload}
            room_ids_all = [r["room_id"] for r in rooms_payload]

            # 2) messages with N room_ids: first N-1 valid + one unknown
            requested = room_ids_all[: room_count - 1] + [UNKNOWN_ROOM_ID]
            messages_payload, wall, reqs = await call_tool(
                "messages", {"room_ids": requested}
            )
            out["messages"] = {
                "wall_s": wall,
                "requests": reqs,
                "requested_room_ids": requested,
                "payload": messages_payload,
            }

            # 3) unread_messages — plausibility
            unread_payload, wall, reqs = await call_tool("unread_messages", {})
            out["unread_messages"] = {"wall_s": wall, "requests": reqs, "payload": unread_payload}

            # 4) context — plausibility (clock + unread count)
            context_payload, wall, reqs = await call_tool("context", {})
            out["context"] = {"wall_s": wall, "requests": reqs, "payload": context_payload}
    return out


def run_phase(
    label: str,
    cwd: Path,
    iserv_port: int,
    request_log: list[dict],
    latency: float,
    room_count: int,
) -> dict[str, Any]:
    mcp_port = free_port()
    proc = start_mcp_subprocess(cwd, iserv_port, mcp_port)
    phase: dict[str, Any] = {"label": label, "cwd": str(cwd), "mcp_port": mcp_port}
    try:
        if not wait_until_up(proc, mcp_port):
            log = (REPO / "analysis" / f"_mcp_server_{cwd.name}.log").read_text(
                encoding="utf-8", errors="replace"
            )
            raise RuntimeError(f"MCP server ({label}) did not start:\n{log[-3000:]}")
        print(f"  MCP server ({label}): http://127.0.0.1:{mcp_port}/mcp  cwd={cwd}")
        phase["result"] = asyncio.run(
            run_phase_client(mcp_port, request_log, room_count)
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        proc._log_file.close()  # type: ignore[attr-defined]
    return phase


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--latency", type=float, default=0.05,
                        help="simulated RTT per upstream request in seconds (default 0.05)")
    parser.add_argument("--room-count", type=int, default=5,
                        help="number of room_ids for the messages call (default 5)")
    args = parser.parse_args()

    t_start = time.perf_counter()
    iserv = make_mock_server(0, latency=args.latency)
    iserv_port = iserv.server_port
    threading.Thread(target=iserv.serve_forever, daemon=True).start()
    print(f"mock iServ (latency={args.latency}s): http://127.0.0.1:{iserv_port}/  "
          f"({len(iserv.matrix_rooms)} rooms, request_log active)")

    baseline_dir = materialize_baseline()
    print(f"baseline {BASELINE_COMMIT} materialized at {baseline_dir}")

    phases: dict[str, Any] = {}
    try:
        print("\n== phase 1: baseline (commit 9b2529e) ==")
        phases["baseline"] = run_phase(
            "baseline", baseline_dir, iserv_port, iserv.request_log, args.latency, args.room_count
        )
        print("\n== phase 2: branch (perf/issue-19-one-sync-for-messages) ==")
        phases["branch"] = run_phase(
            "branch", REPO, iserv_port, iserv.request_log, args.latency, args.room_count
        )
    finally:
        iserv.shutdown()
        iserv.server_close()

    base = phases["baseline"]["result"]
    branch = phases["branch"]["result"]

    print("\n== checks ==")
    check("tools/list contains all 6 tools (branch)",
          set(branch["tool_names"]) == {"context", "list_rooms", "messages",
                                       "unread_messages", "download_media", "homework"},
          str(branch["tool_names"]))

    # list_rooms plausibility
    lr = branch["list_rooms"]["payload"]
    check("list_rooms returns 12 rooms with room_id/name/last_message_sent_at",
          isinstance(lr, list) and len(lr) == 12
          and all({"name", "room_id", "last_message_sent_at"} <= set(r) for r in lr),
          str(lr)[:200])

    # --- messages: acceptance criteria -------------------------------------
    msg_b = base["messages"]
    msg = branch["messages"]
    requested = msg["requested_room_ids"]

    check("baseline messages did N syncs for N room_ids (measurement sanity)",
          msg_b["requests"]["sync"] == len(requested),
          f"syncs={msg_b['requests']['sync']} room_ids={len(requested)}")
    check("AC1: branch messages with N room_ids causes exactly 1 sync in the mock log",
          msg["requests"]["sync"] == 1,
          f"syncs={msg['requests']['sync']} (baseline: {msg_b['requests']['sync']})")

    payload = msg["payload"]
    check("messages returns exactly one entry per requested room_id, in order",
          [e.get("room_id") for e in payload] == requested,
          str([e.get("room_id") for e in payload]))

    unknown_entry = next((e for e in payload if e.get("room_id") == UNKNOWN_ROOM_ID), None)
    check("AC2: unknown room_id -> invalid_room entry (message kept)",
          unknown_entry is not None
          and unknown_entry.get("messages") == []
          and unknown_entry.get("error", {}).get("code") == "invalid_room"
          and f"Kein Raum gefunden: {UNKNOWN_ROOM_ID}" in unknown_entry.get("error", {}).get("message", ""),
          json.dumps(unknown_entry)[:300] if unknown_entry else "missing")

    valid_entries = [e for e in payload if e.get("room_id") != UNKNOWN_ROOM_ID]
    check("AC2: the other rooms are not aborted (room_name + messages present)",
          len(valid_entries) == len(requested) - 1
          and all(e.get("room_name") and e.get("messages") and "error" not in e for e in valid_entries),
          json.dumps([{k: (v if k != 'messages' else f'{len(v)} msgs') for k, v in e.items()} for e in valid_entries])[:300])
    check("message entries are slim (sender/body/sent_at, Z-suffix)",
          all(set(m) <= {"sender", "body", "sent_at", "event_id", "reply_to", "media"}
              and m["sent_at"].endswith("Z")
              for e in valid_entries for m in e["messages"]))

    check("AC3: messages payload identical to baseline (results unchanged)",
          payload == msg_b["payload"],
          "differs" if payload != msg_b["payload"] else "")

    serialized = json.dumps(payload, ensure_ascii=False)
    check("no credentials/tokens in messages result",
          TOKEN not in serialized and "mockpass" not in serialized
          and "access_token" not in serialized and "IServSAT" not in serialized
          and "mock-matrix-access-token" not in serialized)

    # --- unread_messages / context plausibility ------------------------------
    unread = branch["unread_messages"]["payload"]
    check("unread_messages returns room objects with messages",
          isinstance(unread, list) and len(unread) >= 1
          and all({"room_id", "room_name", "messages"} <= set(r) and r["messages"] for r in unread),
          str(unread)[:200])
    ctx = branch["context"]["payload"]
    ctx = ctx[0] if isinstance(ctx, list) and len(ctx) == 1 else ctx
    unread_count = sum(len(r["messages"]) for r in unread)
    check("context has clock fields and unread_count == unread_messages total",
          all(k in ctx for k in ("current_date", "current_time", "weekday", "timezone"))
          and ctx.get("unread_count") == unread_count,
          json.dumps(ctx)[:300])

    # --- timing table ---------------------------------------------------------
    def row(label: str, phase_result: dict, tool: str = "messages") -> str:
        entry = phase_result[tool]
        r = entry["requests"]
        return (f"{label:<32} wall={entry['wall_s']:6.3f}s total={r['total']:3d} "
                f"sync={r['sync']} members={r['members']} lookup={r['lookup']} "
                f"messages={r['messages']} event={r['event']} setup={r['login_setup']} other={r['other']}")

    print("\n== before/after (messages, %d room_ids, latency %.3fs) ==" % (len(requested), args.latency))
    print(row("baseline 9b2529e / messages", base))
    print(row("branch perf/issue-19 / messages", branch))
    for tool in ("list_rooms", "unread_messages", "context"):
        print(row(f"baseline / {tool}", base, tool))
        print(row(f"branch / {tool}", branch, tool))

    speedup = msg_b["wall_s"] / msg["wall_s"] if msg["wall_s"] else float("inf")
    print(f"\nmessages wall-time speedup: {speedup:.2f}x; "
          f"syncs {msg_b['requests']['sync']} -> {msg['requests']['sync']}; "
          f"total requests {msg_b['requests']['total']} -> {msg['requests']['total']}")

    report = {
        "issue": 19,
        "branch": "perf/issue-19-one-sync-for-messages",
        "baseline_commit": BASELINE_COMMIT,
        "latency_s_per_request": args.latency,
        "mock_port": iserv_port,
        "room_count_requested": len(requested),
        "phases": phases,
        "messages_wall_s": {"baseline": msg_b["wall_s"], "branch": msg["wall_s"],
                            "speedup_x": speedup},
        "messages_requests": {"baseline": msg_b["requests"], "branch": msg["requests"]},
        "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in CHECKS],
        "wall_total_s": time.perf_counter() - t_start,
    }
    RESULTS_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nresults written to {RESULTS_PATH}")

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n== summary: {len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed ==")
    for name, ok, detail in failed:
        print(f"  FAILED: {name} — {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
