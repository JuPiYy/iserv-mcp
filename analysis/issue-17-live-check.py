#!/usr/bin/env python3
"""Live MCP check for issue #17 (session cache) — real MCP-over-HTTP tool
calls against a local mock iServ, measuring upstream request counts and
wall time per tool call.

Runs:
  1. a mock iServ backend (analysis/mock_iserv.py, random port, with
     request log + matrix endpoints) and
  2. the REAL MCP server as a subprocess (plain HTTP, bearer token,
     random MCP port) from --server-dir (default: this repo = patched
     branch; use analysis/_base_src for the unpatched base 9b2529e),

then performs real MCP tool calls (context, list_rooms, messages,
unread_messages, homework, download_media, context again) and checks
plausibility + counts every upstream request in the mock log.

Afterwards:
  * re-auth phase: the mock invalidates the Matrix token AND the web
    session (401); the next tool call must still succeed and must trigger
    exactly ONE re-login handshake in the mock log.
  * TTL phase: a second MCP server instance with ISERV_SESSION_CACHE_TTL=1;
    three homework calls (t, t+0.2, t+1.7) -> within the TTL no re-login,
    after expiry exactly one re-login.

Usage:
    python analysis/issue-17-live-check.py [--server-dir DIR] [--label NAME]

Output: analysis/issue-17-live-results-<label>.json + printed table.
Exit code 0 = all plausibility checks passed.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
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

from mock_iserv import MEDIA_CONTENT, MEDIA_MXC, make_mock_server  # noqa: E402

TOKEN = "issue17-live-bearer-token"
ALPHA_ROOM = "!alpha:mock-server"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not condition else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def count_login(entries: list[tuple[str, str, int]]) -> int:
    return sum(1 for _m, p, _s in entries if p.startswith("/iserv/auth/login"))


def count_authenticate(entries: list[tuple[str, str, int]]) -> int:
    return sum(1 for _m, p, _s in entries if p == "/iserv/messenger/authenticate")


def count_401(entries: list[tuple[str, str, int]]) -> int:
    return sum(1 for _m, _p, s in entries if s == 401)


def start_mcp_server(server_dir: Path, iserv_port: int, extra_env: dict[str, str] | None = None):
    mcp_port = free_port()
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
        **(extra_env or {}),
    }
    log_path = server_dir / "_issue17_mcp_server.log"
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(server_dir / "iserv_mcp_server.py")],
        cwd=server_dir,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )

    deadline = time.time() + 30
    up = False
    while time.time() < deadline and proc.poll() is None:
        try:
            requests.get(
                f"http://127.0.0.1:{mcp_port}/mcp",
                headers={"Authorization": f"Bearer {TOKEN}"},
                timeout=2,
            )
            up = True
            break
        except requests.RequestException:
            time.sleep(0.2)
    if not up:
        log_file.flush()
        out = log_path.read_text(encoding="utf-8", errors="replace")
        raise RuntimeError(f"MCP server did not start (port {mcp_port}):\n{out[-3000:]}")
    return proc, mcp_port, log_file


class CallRecorder:
    """Wraps the mock request log: snapshot before/after each tool call."""

    def __init__(self, iserv) -> None:
        self.iserv = iserv
        self.calls: list[dict[str, Any]] = []
        self.phase = "main"

    def snapshot(self) -> int:
        return len(self.iserv.request_log)

    def record(self, tool: str, args: dict, mark_before: int, wall: float,
               summary: str, checks: list[tuple[str, bool, str]]) -> dict[str, Any]:
        entries = self.iserv.request_log[mark_before:]
        entry = {
            "phase": self.phase,
            "tool": tool,
            "args": args,
            "wall_seconds": round(wall, 4),
            "upstream_requests": len(entries),
            "login_requests": count_login(entries),
            "authenticate_requests": count_authenticate(entries),
            "status_401": count_401(entries),
            "paths": [f"{m} {p} -> {s}" for m, p, s in entries],
            "result_summary": summary,
            "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in checks],
        }
        self.calls.append(entry)
        print(f"    {tool}{json.dumps(args) if args else ''}: "
              f"{wall:.3f}s, upstream={len(entries)} "
              f"(login={entry['login_requests']}, auth={entry['authenticate_requests']}, "
              f"401={entry['status_401']})")
        return entry


async def run_phase(iserv, mcp_port: int, rec: CallRecorder) -> dict[str, Any]:
    """Clean implementation: every call snapshots the log mark itself."""
    url = f"http://127.0.0.1:{mcp_port}/mcp"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    phase: dict[str, Any] = {}
    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            check("tools/list has all six tools",
                  {"context", "list_rooms", "messages", "unread_messages",
                   "download_media", "homework"} == names, str(names))

            async def call(tool: str, args: dict):
                mark = rec.snapshot()
                t0 = time.perf_counter()
                result = await session.call_tool(tool, args)
                wall = time.perf_counter() - t0
                return result, wall, mark

            def texts(result) -> list[Any]:
                return [json.loads(b.text) for b in result.content if b.type == "text"]

            # 1) context
            result, wall, mark = await call("context", {})
            payload = texts(result)[0]
            ok = (isinstance(payload, dict) and "current_date" in payload
                  and payload.get("unread_available") is True
                  and payload.get("unread_count") == 2)
            check("context plausible (clock + unread_count==2)", ok, json.dumps(payload)[:200])
            rec.record("context", {}, mark, wall, json.dumps(payload)[:160],
                       [("context plausible", ok, json.dumps(payload)[:160])])
            phase["context"] = payload

            # 2) list_rooms
            result, wall, mark = await call("list_rooms", {})
            rooms = texts(result)
            room_ids = {r["room_id"] for r in rooms} if isinstance(rooms, list) else set()
            ok = (isinstance(rooms, list) and len(rooms) == 2
                  and room_ids == {ALPHA_ROOM, "!beta:mock-server"}
                  and {r["name"] for r in rooms} == {"Alpha", "Beta"})
            check("list_rooms plausible (2 rooms Alpha/Beta)", ok, json.dumps(rooms)[:200])
            rec.record("list_rooms", {}, mark, wall, json.dumps(rooms)[:160],
                       [("list_rooms plausible", ok, json.dumps(rooms)[:160])])
            phase["rooms"] = rooms

            # 3) messages
            result, wall, mark = await call("messages", {"room_ids": [ALPHA_ROOM]})
            entry = texts(result)[0]
            messages = entry.get("messages", [])
            ok = (entry.get("room_id") == ALPHA_ROOM and len(messages) == 3
                  and messages[0]["sender"] == "Lehrer Test"
                  and messages[0].get("media", {}).get("mxc_url") == MEDIA_MXC)
            check("messages plausible (3 msgs newest first, media mxc)", ok,
                  json.dumps(entry)[:300])
            rec.record("messages", {"room_ids": [ALPHA_ROOM]}, mark, wall,
                       json.dumps(entry)[:160], [("messages plausible", ok, "")])
            phase["messages"] = entry

            # 4) unread_messages
            result, wall, mark = await call("unread_messages", {})
            unread = texts(result)
            ok = (isinstance(unread, list) and len(unread) == 1
                  and unread[0]["room_id"] == ALPHA_ROOM
                  and len(unread[0]["messages"]) == 2)
            check("unread_messages plausible (alpha, 2 msgs)", ok, json.dumps(unread)[:300])
            rec.record("unread_messages", {}, mark, wall, json.dumps(unread)[:160],
                       [("unread plausible", ok, "")])
            phase["unread"] = unread

            # 5) homework
            result, wall, mark = await call("homework", {})
            hw = texts(result)
            ok = isinstance(hw, list) and [e["id"] for e in hw] == [9001, 101, 202, 303]
            check("homework plausible (ids 9001,101,202,303)", ok, json.dumps(hw)[:200])
            rec.record("homework", {}, mark, wall, json.dumps(hw)[:160],
                       [("homework plausible", ok, "")])
            phase["homework"] = hw

            # 6) download_media
            result, wall, mark = await call("download_media", {"mxc": MEDIA_MXC})
            blocks = result.content
            meta = json.loads(blocks[0].text) if blocks and blocks[0].type == "text" else {}
            blob_ok = (len(blocks) == 2 and blocks[1].type == "resource"
                       and base64.b64decode(blocks[1].resource.blob) == MEDIA_CONTENT)
            serialized = json.dumps([b.model_dump(mode="json") for b in blocks],
                                    ensure_ascii=False)
            ok = (meta.get("mxc") == MEDIA_MXC and meta.get("size") == len(MEDIA_CONTENT)
                  and blob_ok and "access_token" not in serialized
                  and "IServSAT" not in serialized and "mockpass" not in serialized)
            check("download_media plausible (bytes ok, no credential leak)", ok,
                  json.dumps(meta)[:200])
            rec.record("download_media", {"mxc": MEDIA_MXC}, mark, wall,
                       json.dumps(meta), [("download_media plausible", ok, "")])
            phase["media"] = meta

            # 7) context again
            result, wall, mark = await call("context", {})
            payload2 = texts(result)[0]
            ok = payload2.get("unread_count") == 2 and "current_date" in payload2
            check("second context plausible", ok, json.dumps(payload2)[:200])
            rec.record("context#2", {}, mark, wall, json.dumps(payload2)[:160],
                       [("context#2 plausible", ok, "")])
            phase["context2"] = payload2
    return phase


async def run_reauth_phase(iserv, mcp_port: int, rec: CallRecorder) -> dict[str, Any]:
    """Invalidate token + web session server-side; next call must re-auth
    exactly once and still return plausible data."""
    url = f"http://127.0.0.1:{mcp_port}/mcp"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    out: dict[str, Any] = {}
    iserv.expire_tokens = True
    iserv.web_expire = True
    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            mark = rec.snapshot()
            t0 = time.perf_counter()
            result = await session.call_tool("messages", {"room_ids": [ALPHA_ROOM]})
            wall = time.perf_counter() - t0
            entry = [json.loads(b.text) for b in result.content if b.type == "text"][0]
            messages = entry.get("messages", [])
            ok = entry.get("room_id") == ALPHA_ROOM and len(messages) == 3
            check("messages after 401 still plausible (3 msgs)", ok, json.dumps(entry)[:300])
            rec_entry = rec.record("messages-after-401", {"room_ids": [ALPHA_ROOM]},
                                   mark, wall, json.dumps(entry)[:160],
                                   [("plausible after 401", ok, "")])
            out["entry"] = rec_entry
            out["plausible"] = ok
    iserv.expire_tokens = False
    iserv.web_expire = False
    return out


async def run_ttl_phase(iserv, server_dir: Path, rec: CallRecorder, ttl: float) -> dict[str, Any]:
    """Second MCP server with a tiny TTL: 3 homework calls at t, t+0.2, t+ttl+0.5.
    Within the TTL: no re-login. After expiry: exactly one re-login."""
    proc, mcp_port, log_file = start_mcp_server(
        server_dir, iserv.server_port, {"ISERV_SESSION_CACHE_TTL": str(ttl)}
    )
    out: dict[str, Any] = {"ttl": ttl}
    try:
        url = f"http://127.0.0.1:{mcp_port}/mcp"
        headers = {"Authorization": f"Bearer {TOKEN}"}
        async with streamablehttp_client(url, headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                for i, delay in enumerate([0.0, 0.2, ttl + 0.6]):
                    if delay:
                        time.sleep(delay)
                    mark = rec.snapshot()
                    t0 = time.perf_counter()
                    result = await session.call_tool("homework", {})
                    wall = time.perf_counter() - t0
                    hw = [json.loads(b.text) for b in result.content if b.type == "text"]
                    ok = isinstance(hw, list) and [e["id"] for e in hw] == [9001, 101, 202, 303]
                    check(f"ttl-phase homework call {i + 1} plausible", ok, "")
                    entry = rec.record(f"homework-ttl-{i + 1}", {}, mark, wall,
                                       f"{len(hw)} entries", [("plausible", ok, "")])
                    out[f"call{i + 1}"] = entry
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log_file.close()
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server-dir", default=str(REPO))
    parser.add_argument("--label", default="patched")
    parser.add_argument("--skip-ttl-phase", action="store_true")
    parser.add_argument("--rtt-ms", type=float, default=0.0,
                        help="simulated RTT per upstream request (mock sleeps this long)")
    args = parser.parse_args()

    server_dir = Path(args.server_dir).resolve()
    label = args.label
    out_path = REPO / "analysis" / f"issue-17-live-results-{label}.json"

    t_start = time.perf_counter()
    iserv = make_mock_server(0)
    iserv.rtt_ms = args.rtt_ms  # type: ignore[attr-defined]
    iserv_port = iserv.server_port
    threading.Thread(target=iserv.serve_forever, daemon=True).start()
    print(f"mock iServ: http://127.0.0.1:{iserv_port}/iserv/ (log entries: request_log)")

    proc, mcp_port, log_file = start_mcp_server(server_dir, iserv_port)
    print(f"MCP server ({label}, dir={server_dir.name}): http://127.0.0.1:{mcp_port}/mcp")

    rec = CallRecorder(iserv)
    report: dict[str, Any] = {"label": label, "server_dir": str(server_dir),
                              "mock_port": iserv_port, "mcp_port": mcp_port,
                              "rtt_ms": args.rtt_ms}
    try:
        phase = asyncio.run(run_phase(iserv, mcp_port, rec))
        report["main_phase"] = phase
        report["calls"] = rec.calls

        # acceptance: within the TTL no repeated login handshake
        log = iserv.request_log
        total_login = count_login(log)
        total_auth = count_authenticate(log)
        total_401 = count_401(log)
        report["main_phase_totals"] = {
            "upstream_requests": len(log),
            "login_requests": total_login,
            "authenticate_requests": total_auth,
            "status_401": total_401,
        }
        print(f"== main phase totals: upstream={len(log)} login={total_login} "
              f"authenticate={total_auth} 401={total_401} ==")
        if label == "patched":
            check("AC1: exactly ONE login handshake (GET+POST) for 7 tool calls",
                  total_login == 2, f"login_requests={total_login}")
            check("AC1: exactly ONE messenger authenticate for 6 messenger calls",
                  total_auth == 1, f"authenticate_requests={total_auth}")

        # re-auth phase (401)
        rec.phase = "reauth-401"
        reauth = asyncio.run(run_reauth_phase(iserv, mcp_port, rec))
        report["reauth_phase"] = reauth
        e = reauth["entry"]
        if label == "patched":
            check("AC2: after 401 exactly one re-login handshake (GET+POST)",
                  e["login_requests"] == 2, f"login_requests={e['login_requests']}")
            check("AC2: at least one 401 was answered and retried",
                  e["status_401"] >= 1, f"401={e['status_401']}")
            check("AC2: call still plausible after re-auth", reauth["plausible"])

        # TTL phase
        if not args.skip_ttl_phase:
            rec.phase = "ttl"
            ttl_report = asyncio.run(run_ttl_phase(iserv, server_dir, rec, ttl=1.0))
            report["ttl_phase"] = ttl_report
            logins = [c["login_requests"] for c in rec.calls if c.get("phase") == "ttl"]
            if label == "patched":
                check("AC1b: within TTL no re-login, after TTL exactly one re-login "
                      "(login counts [2,0,2])",
                      logins == [2, 0, 2], f"login_requests per call={logins}")
            print(f"== ttl phase login_requests per call: {logins} ==")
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

    report["wall_seconds_total"] = round(time.perf_counter() - t_start, 3)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str),
                        encoding="utf-8")

    failed = [r for r in RESULTS if not r[1]]
    print()
    print(f"== summary ({label}): {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed ==")
    print(f"results written to {out_path}")
    for name, ok, detail in failed:
        print(f"  FAILED: {name} — {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
