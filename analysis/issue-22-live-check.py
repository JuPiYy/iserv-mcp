#!/usr/bin/env python3
"""Live MCP mock check for Issue #22 (displayname lookup cache + batching).

Starts
  1. a Matrix-capable mock iServ backend (subclass of analysis/mock_iserv.py's
     MockIservHandler, extended with /iserv/messenger/authenticate,
     /_matrix/client/v3/sync, /rooms/{id}/messages|members|event/{id} and
     POST /iserv/messenger/api/lookup/account) on a randomized port, with a
     request log and artificial per-request latency, and
  2. the REAL MCP server (iserv_mcp_server.py) as a subprocess (plain HTTP,
     bearer token) with ISERV_URL pointing at the mock,

then performs real MCP-over-HTTP tool calls (streamablehttp_client) and
measures, per tool call, the number of upstream requests (total + lookup
POSTs, taken from the mock request log) and the wall time.

Usage:
    python analysis/issue-22-live-check.py --server-dir . --label after
    python analysis/issue-22-live-check.py --server-dir analysis/_base --label before

`--server-dir analysis/_base` runs the BASE commit (9b2529e) code for the
before/after comparison; `--server-dir .` runs the current branch.

Writes analysis/issue-22-live-<label>.json with the raw measurements.
Exit code 0 = all plausibility + acceptance checks passed.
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
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "analysis"))

from mock_iserv import HOST, MockIservHandler  # noqa: E402

TOKEN = "issue22-live-bearer-token"
LOOKUP_PATH = "/iserv/messenger/api/lookup/account"
REQUEST_DELAY = 0.05  # simulated RTT per upstream request

OWN = "@mockuser:server"
NAMES = {
    "@alice:server": "Alice A.",
    "@bob:server": "Bob B.",
    "@carol:server": "Carol C.",
}

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail and not condition else ""))


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# ---------------------------------------------------------------------------
# Mock data
# ---------------------------------------------------------------------------


def _ts(minutes_ago: float) -> int:
    return int((time.time() - minutes_ago * 60) * 1000)


def _msg(event_id: str, minutes_ago: float, sender: str, body: str, reply_to: str | None = None) -> dict:
    content: dict = {"msgtype": "m.text", "body": body}
    if reply_to:
        content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
    return {
        "type": "m.room.message",
        "event_id": event_id,
        "sender": sender,
        "origin_server_ts": _ts(minutes_ago),
        "content": content,
    }


def _member(user_id: str) -> dict:
    return {"type": "m.room.member", "state_key": user_id, "content": {"membership": "join"}}


def _name(name: str) -> dict:
    return {"type": "m.room.name", "state_key": "", "content": {"name": name}}


def build_world() -> tuple[dict, dict]:
    """Returns (sync_payload, events_by_id)."""
    a1 = _msg("$a1", 180, "@alice:server", "Hallo Bob")
    a2 = _msg("$a2", 120, "@bob:server", "Hi Alice")
    a3 = _msg("$a3", 90, "@carol:server", "Original A")
    a4 = _msg("$a4", 60, "@bob:server", "Re: Original A", reply_to="$a3")
    b1 = _msg("$b1", 40, "@alice:server", "Lernziel heute")
    b2 = _msg("$b2", 10, "@alice:server", "Verstanden!", reply_to="$b1")
    c1 = _msg("$c1", 300, "@carol:server", "Meeting morgen 8h")

    rooms = {
        "!a:server": {
            "members": [_member(OWN), _member("@alice:server"), _member("@bob:server")],
            "messages": [a1, a2, a3, a4],
            "name_event": None,
            "unread": 2,
        },
        "!b:server": {
            "members": [_member(OWN), _member("@alice:server")],
            "messages": [b1, b2],
            "name_event": _name("Klasse 10a"),
            "unread": 1,
        },
        "!c:server": {
            "members": [_member(OWN), _member("@carol:server")],
            "messages": [c1],
            "name_event": _name("Team"),
            "unread": 0,
        },
    }
    sync = {
        "next_batch": "s1",
        "rooms": {
            "join": {
                room_id: {
                    "state": {"events": ([r["name_event"]] if r["name_event"] else []) + r["members"]},
                    "timeline": {"events": r["messages"]},
                    "unread_notifications": {"notification_count": r["unread"]},
                    "account_data": {"events": []},
                }
                for room_id, r in rooms.items()
            }
        },
    }
    events = {e["event_id"]: e for r in rooms.values() for e in r["messages"]}
    return sync, events


# ---------------------------------------------------------------------------
# Matrix-capable mock handler
# ---------------------------------------------------------------------------


class MatrixMockHandler(MockIservHandler):
    """MockIservHandler + messenger/Matrix endpoints + request log."""

    def _delay(self) -> None:
        delay = getattr(self.server, "request_delay", 0)
        if delay:
            time.sleep(delay)

    def _log(self, method: str, identifiers: list[str] | None = None) -> None:
        entry: dict = {"method": method, "path": urlparse(self.path).path}
        if identifiers is not None:
            entry["identifiers"] = identifiers
        self.server.request_log.append(entry)

    def _send_json(self, payload: dict, status: int = 200) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def do_GET(self) -> None:  # noqa: N802
        self._delay()
        path = urlparse(self.path).path

        if path == "/_matrix/client/v3/sync":
            self._log("GET")
            self._send_json(self.server.sync_payload)
            return
        m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/event/([^/]+)", path)
        if m:
            self._log("GET")
            event = self.server.events_by_id.get(unquote(m.group(2)))
            self._send_json(event or {})
            return
        m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/members", path)
        if m:
            self._log("GET")
            room = self.server.rooms.get(unquote(m.group(1)), {})
            self._send_json({"chunk": room.get("members", [])})
            return
        m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/messages", path)
        if m:
            self._log("GET")
            room = self.server.rooms.get(unquote(m.group(1)), {})
            chunk = sorted(room.get("messages", []), key=lambda e: e["origin_server_ts"], reverse=True)[:100]
            self._send_json({"chunk": chunk, "start": "s0", "end": None})
            return

        self._log("GET")
        super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        self._delay()
        path = urlparse(self.path).path

        if path == "/iserv/messenger/authenticate":
            self._log("POST")
            self._send_json(
                {
                    "access_token": "mock-matrix-token",
                    "user_id": OWN,
                    "home_server": "server",
                }
            )
            return
        if path == LOOKUP_PATH:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8", "replace")
            identifiers = sorted(json.loads(body or "{}").get("identifiers", []))
            self._log("POST", identifiers)
            accounts = {
                uid: {"displayName": NAMES[uid]} for uid in identifiers if uid in NAMES
            }
            self._send_json({"accounts": accounts})
            return

        self._log("POST")
        super().do_POST()


def make_matrix_mock(port: int = 0, delay: float = REQUEST_DELAY) -> ThreadingHTTPServer:
    sync, events = build_world()
    rooms = {}
    # rebuild room lookup identical to build_world's structure
    for room_id, room_data in sync["rooms"]["join"].items():
        rooms[room_id] = {
            "members": [e for e in room_data["state"]["events"] if e["type"] == "m.room.member"],
            "messages": room_data["timeline"]["events"],
        }
    server = ThreadingHTTPServer((HOST, port), MatrixMockHandler)
    server.request_log = []  # type: ignore[attr-defined]
    server.request_delay = delay  # type: ignore[attr-defined]
    server.sync_payload = sync  # type: ignore[attr-defined]
    server.events_by_id = events  # type: ignore[attr-defined]
    server.rooms = rooms  # type: ignore[attr-defined]
    return server


# ---------------------------------------------------------------------------
# MCP client run
# ---------------------------------------------------------------------------

MASK_KEYS = {"sent_at", "current_date", "current_time", "weekday", "timezone", "timezone_offset"}


def mask(value):
    if isinstance(value, dict):
        return {k: ("<masked>" if k in MASK_KEYS else mask(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask(v) for v in value]
    return value


CALLS = [
    ("unread_messages", {}),
    ("messages", {"room_ids": ["!a:server", "!b:server"]}),
    ("unread_messages", {}),  # repetition -> cache hit expected after the fix
    ("list_rooms", {}),
    ("context", {}),
]


async def run_client(mcp_port: int, mock) -> list[dict]:
    url = f"http://127.0.0.1:{mcp_port}/mcp"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    records: list[dict] = []
    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            check("tools/list contains all messenger tools",
                  {"context", "list_rooms", "messages", "unread_messages", "download_media", "homework"} <= names,
                  str(names))
            for name, args in CALLS:
                mark = len(mock.request_log)
                t0 = time.perf_counter()
                result = await session.call_tool(name, args)
                wall = time.perf_counter() - t0
                delta = mock.request_log[mark:]
                lookups = [e for e in delta if e["path"] == LOOKUP_PATH and e["method"] == "POST"]
                payload = [json.loads(b.text) for b in result.content if getattr(b, "type", "") == "text"]
                records.append(
                    {
                        "tool": name,
                        "arguments": args,
                        "wall_s": round(wall, 4),
                        "upstream_requests": len(delta),
                        "lookup_posts": len(lookups),
                        "lookup_identifiers": [i for e in lookups for i in e.get("identifiers", [])],
                        "result": mask(payload),
                        "raw_serialized": json.dumps(
                            [b.model_dump(mode="json") for b in result.content], ensure_ascii=False
                        ),
                    }
                )
                print(f"  call {name} {args or ''}: wall={wall:.3f}s requests={len(delta)} lookup_posts={len(lookups)}")
    return records


# ---------------------------------------------------------------------------
# plausibility + acceptance checks on the recorded results
# ---------------------------------------------------------------------------


def verify(records: list[dict], label: str) -> None:
    by_call = {(r["tool"], i): r for i, r in enumerate(records) for _ in [0]}
    unread1, messages1, unread2, rooms_list, ctx = records

    # -- unread_messages (first call) --------------------------------------
    rooms = unread1["result"]
    if isinstance(rooms, list) and len(rooms) == 1 and isinstance(rooms[0], list):
        rooms = rooms[0]
    check("unread_messages returns 2 rooms", isinstance(rooms, list) and len(rooms) == 2, str(rooms)[:200])
    if isinstance(rooms, list) and len(rooms) == 2:
        by_id = {r["room_id"]: r for r in rooms}
        check("unread room !a is unnamed -> member display names joined",
              by_id.get("!a:server", {}).get("room_name") == "Alice A., Bob B.",
              str(by_id.get("!a:server", {}).get("room_name")))
        check("unread room !b keeps explicit name",
              by_id.get("!b:server", {}).get("room_name") == "Klasse 10a")
        a_msgs = by_id["!a:server"]["messages"]
        check("unread !a has 2 messages with display-name senders",
              len(a_msgs) == 2 and {m["sender"] for m in a_msgs} == {"Carol C.", "Bob B."},
              str([m["sender"] for m in a_msgs]))
        reply = next((m.get("reply_to") for m in a_msgs if isinstance(m.get("reply_to"), dict) and m["reply_to"].get("event_id")), None)
        check("reply_to resolved with event_id + display name sender",
              reply is not None and reply.get("sender") == "Carol C." and reply.get("body") == "Original A",
              str(reply))
        check("no error objects in unread result",
              all("error" not in r for r in rooms))

    # -- messages -----------------------------------------------------------
    entries = messages1["result"]
    if isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], list):
        entries = entries[0]
    check("messages returns one entry per requested room", isinstance(entries, list) and len(entries) == 2)
    if isinstance(entries, list) and len(entries) == 2:
        by_id = {e["room_id"]: e for e in entries}
        check("messages room !a name from members", by_id["!a:server"]["room_name"] == "Alice A., Bob B.")
        check("messages room !b name explicit", by_id["!b:server"]["room_name"] == "Klasse 10a")
        check("messages !a returns 4 messages, display-name senders",
              len(by_id["!a:server"]["messages"]) == 4
              and all(not m["sender"].startswith("@") for m in by_id["!a:server"]["messages"]),
              str([m["sender"] for m in by_id["!a:server"]["messages"]]))
        check("messages sorted newest first",
              [m["sent_at"] for m in by_id["!a:server"]["messages"]] == sorted((m["sent_at"] for m in by_id["!a:server"]["messages"]), reverse=True))

    # -- context ------------------------------------------------------------
    ctx_payload = ctx["result"]
    if isinstance(ctx_payload, list) and len(ctx_payload) == 1:
        ctx_payload = ctx_payload[0]
    check("context reports unread_count == 3",
          isinstance(ctx_payload, dict) and ctx_payload.get("unread_count") == 3,
          str(ctx_payload)[:200])

    # -- list_rooms ----------------------------------------------------------
    rl = rooms_list["result"]
    if isinstance(rl, list) and len(rl) == 1 and isinstance(rl[0], list):
        rl = rl[0]
    names = {r.get("name") for r in rl} if isinstance(rl, list) else set()
    check("list_rooms returns 3 named rooms incl. member-derived name",
          names == {"Alice A., Bob B.", "Klasse 10a", "Team"}, str(names))

    # -- no credential leaks --------------------------------------------------
    leaked = [r["tool"] for r in records
              if any(s in r["raw_serialized"] for s in (TOKEN, "mockpass", "access_token", "IServSAT", "IServSession", "mock-matrix-token"))]
    check("no credentials/tokens/cookies in any tool result", not leaked, str(leaked))

    # -- acceptance criteria (Issue #22) ------------------------------------
    if label == "after":
        check("ACCEPTANCE: first unread_messages = exactly 1 lookup POST (O(1) statt O(rooms))",
              unread1["lookup_posts"] == 1, f"lookup_posts={unread1['lookup_posts']}")
        check("ACCEPTANCE: batched lookup contains the union of all sender/member/reply ids",
              sorted(set(unread1["lookup_identifiers"])) == ["@alice:server", "@bob:server", "@carol:server"],
              str(unread1["lookup_identifiers"]))
        check("ACCEPTANCE: repeated unread_messages = 0 lookups (cache hit)",
              unread2["lookup_posts"] == 0, f"lookup_posts={unread2['lookup_posts']}")
        check("ACCEPTANCE: total lookups over all 5 calls == 1",
              sum(r["lookup_posts"] for r in records) == 1,
              str([r["lookup_posts"] for r in records]))
        check("ACCEPTANCE: repeated calls return identical results",
              unread1["result"] == unread2["result"])
    else:
        check("baseline sanity: first unread_messages causes multiple lookups (O(rooms))",
              unread1["lookup_posts"] >= 4, f"lookup_posts={unread1['lookup_posts']}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server-dir", default=".", help="directory containing iserv_mcp_server.py (default: repo root = branch code)")
    parser.add_argument("--label", default="after")
    parser.add_argument("--delay", type=float, default=REQUEST_DELAY)
    args = parser.parse_args()

    server_dir = (REPO / args.server_dir).resolve()
    mock = make_matrix_mock(0, delay=args.delay)
    mock_port = mock.server_port
    threading.Thread(target=mock.serve_forever, daemon=True).start()
    mcp_port = free_port()
    print(f"[{args.label}] mock iServ+Matrix: http://{HOST}:{mock_port}  (user=mockuser pass=mockpass, delay={args.delay}s/req)")
    print(f"[{args.label}] MCP server dir: {server_dir}")

    env = {
        **os.environ,
        "ISERV_URL": f"http://{HOST}:{mock_port}",
        "ISERV_USERNAME": "mockuser",
        "ISERV_PASSWORD": "mockpass",
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(mcp_port),
        "MCP_PATH": "/mcp",
        "MCP_API_TOKEN": TOKEN,
        "MCP_TLS_ENABLED": "false",
    }
    log_path = REPO / "analysis" / f"_live-{args.label}.log"
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(server_dir / "iserv_mcp_server.py")],
        cwd=server_dir, env=env, stdout=log_file, stderr=subprocess.STDOUT,
    )
    records: list[dict] = []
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
        records = asyncio.run(run_client(mcp_port, mock))
        verify(records, args.label)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log_file.close()
        mock.shutdown()
        mock.server_close()

    out = {
        "label": args.label,
        "server_dir": str(server_dir),
        "mock_port": mock_port,
        "delay_per_request_s": args.delay,
        "calls": records,
        "totals": {
            "upstream_requests": sum(r["upstream_requests"] for r in records),
            "lookup_posts": sum(r["lookup_posts"] for r in records),
            "wall_s": round(sum(r["wall_s"] for r in records), 4),
        },
    }
    out_path = REPO / "analysis" / f"issue-22-live-{args.label}.json"
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[{args.label}] totals: requests={out['totals']['upstream_requests']} "
          f"lookup_posts={out['totals']['lookup_posts']} wall={out['totals']['wall_s']}s")
    print(f"[{args.label}] raw measurements written to {out_path.name}")

    failed = [r for r in RESULTS if not r[1]]
    print(f"== {args.label}: {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed ==")
    for name, ok, detail in failed:
        print(f"  FAILED: {name} — {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
