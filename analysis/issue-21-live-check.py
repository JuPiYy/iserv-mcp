#!/usr/bin/env python3
"""Live MCP check for issue #21 (parallel homework detail pages).

Starts
  1. a mock iServ backend (analysis/mock_iserv.py) on a RANDOM free port,
     with a simulated RTT (request_delay=0.15 s, like the issue's
     "150 ms RTT/Request") and a request log, plus synthetic extra
     exercises so that ``homework include_details=true`` has to load
     many detail pages (one of them answers 404), and
  2. the REAL MCP server (iserv_mcp_server.py) as a local subprocess on a
     RANDOM free port (plain HTTP, bearer token, MCP_TLS_ENABLED=false),

then performs real MCP-over-HTTP tool calls (initialize, tools/list,
tools/call homework ...) via mcp.client.streamable_http and checks:

  * plausibility: entry count, order (due_date desc), merged detail
    fields, the 404 entry skipped locally, no credential leaks;
  * performance: wall time + upstream request counts per tool call,
    BEFORE (base commit 9b2529e, files extracted via ``git show`` into a
    temp dir inside this worktree) vs AFTER (this branch);
  * parallelism: max concurrent detail GETs derived from the mock
    request log (before: 1, after: up to DETAIL_FETCH_MAX_WORKERS).

Also compares in-process ``get_homework()`` output of base vs branch
(must be identical) and measures its wall time against the delayed mock.

Usage:
    python analysis/issue-21-live-check.py

Exit code 0 = all checks passed. A JSON summary is written to
analysis/issue-21-live-results.json.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "analysis"))

import iserv_homework  # noqa: E402  (branch version)
from iserv_messenger_rooms import login  # noqa: E402
import mock_iserv  # noqa: E402
from mock_iserv import make_mock_server  # noqa: E402

BASE_COMMIT = "9b2529e"
RTT = 0.15                 # simulated per-request RTT in seconds
TOKEN = "issue21-live-bearer-token"
N_SYNTHETIC_PAST = 23      # -> 1 current + 3 past + 23 synthetic = 27 entries
MISSING_DETAIL_ID = 1022   # this detail page answers 404 in the mock

RESULTS: list[tuple[str, bool, str]] = []
PHASES: dict[str, float] = {}
_phase_t0 = time.perf_counter()


def phase(name: str) -> None:
    global _phase_t0
    now = time.perf_counter()
    PHASES[name] = PHASES.get(name, 0.0) + (now - _phase_t0)
    _phase_t0 = now


def check(name: str, condition: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(condition), detail))
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail and not condition else ""))
    return bool(condition)


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# ---------------------------------------------------------------------------
# synthetic mock data (more entries => measurable parallel speedup)
# ---------------------------------------------------------------------------

def add_synthetic_entries() -> int:
    """Add N_SYNTHETIC_PAST past exercises (ids 1000..) to the mock data.

    One of them (MISSING_DETAIL_ID) gets NO detail page -> the mock answers
    404 -> the entry must be skipped locally when include_details=true.
    Returns the id of the 404 entry.
    """
    base_due = datetime(2026, 11, 4, 12, 0, 0, tzinfo=timezone.utc)
    for i in range(N_SYNTHETIC_PAST):
        ex_id = 1000 + i
        due = base_due - timedelta(days=i)
        due_local = due.astimezone(timezone(timedelta(hours=1)))
        entry = {
            "id": ex_id,
            "title": f"Synth: Aufgabe {ex_id}",
            "due": due_local.isoformat(),
            "due_display": due_local.strftime("%d.%m.%Y %H:%M"),
            "due_sort": due_local.strftime("%Y%m%d%H%M%S"),
            "state_title": "Vergangen",
            "feedback": "keine",
            "tags": [],
            "show_path": f"/iserv/exercise/past/exercise/show/{ex_id}",
        }
        mock_iserv.PAST_EXERCISES.append(entry)
        if ex_id == MISSING_DETAIL_ID:
            continue  # no DETAILS entry -> mock serves 404 for this show page
        start = due - timedelta(days=3)
        start_local = start.astimezone(timezone(timedelta(hours=1)))
        mock_iserv.DETAILS[ex_id] = {
            "title": entry["title"],
            "status_alert": "Die Aufgabe ist beendet.",
            "description_html": f"<p>Beschreibung zu <strong>Aufgabe {ex_id}</strong>.</p>",
            "created_by": "Frau Beispiel",
            "start": start_local.isoformat(),
            "start_display": start_local.strftime("%d.%m.%Y %H:%M"),
            "due": due_local.isoformat(),
            "due_display": due_local.strftime("%d.%m.%Y %H:%M"),
            "tags": [],
            "tag_descriptions": {},
            "attachments": [
                {
                    "file_id": 6000 + i,
                    "filename": f"blatt-{ex_id}.pdf",
                    "size": "100.00 KB",
                }
            ],
            "feedback_files": [],
            "feedback_groups": [],
            "submission": "Sie hatten Ihre Abgabe als erledigt markiert.",
        }
    return MISSING_DETAIL_ID


# ---------------------------------------------------------------------------
# request-log analysis helpers
# ---------------------------------------------------------------------------

def categorize(path: str) -> str:
    if "/show/" in path:
        return "detail"
    if path.startswith("/iserv/exercise"):
        return "list"
    return "auth"


def analyze_log_slice(log: list, start: int, end: int) -> dict:
    slice_ = log[start:end]
    counts = {"auth": 0, "list": 0, "detail": 0, "total": len(slice_)}
    detail_starts: list[float] = []
    for ts, method, path in slice_:
        cat = categorize(urlparse(path).path)
        counts[cat] += 1
        if cat == "detail":
            detail_starts.append(ts)
    detail_span = 0.0
    max_conc = 1 if detail_starts else 0
    if detail_starts:
        detail_span = max(detail_starts) - min(detail_starts) + RTT
        # max concurrent detail requests. Occupancy is estimated as 0.9*RTT:
        # time.sleep(RTT) on Windows can wake ~10% early (timer resolution),
        # so a full RTT would produce false overlaps for sequential clients.
        occupancy = RTT * 0.9
        events = [(t, 1) for t in detail_starts] + [(t + occupancy, -1) for t in detail_starts]
        events.sort(key=lambda e: (e[0], -e[1]))  # starts before ends at same t
        cur = peak = 0
        for _, delta in events:
            cur += delta
            peak = max(peak, cur)
        max_conc = peak
    counts["detail_span_s"] = round(detail_span, 3)
    counts["max_concurrent_details"] = max_conc
    return counts


# ---------------------------------------------------------------------------
# MCP server subprocess
# ---------------------------------------------------------------------------

def start_mcp_server(cwd: Path, iserv_port: int, mcp_port: int, log_path: Path):
    env = {
        k: v for k, v in os.environ.items() if k != "PYTHONPATH"
    }
    env.update({
        "ISERV_URL": f"http://127.0.0.1:{iserv_port}",
        "ISERV_USERNAME": "mockuser",
        "ISERV_PASSWORD": "mockpass",
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(mcp_port),
        "MCP_PATH": "/mcp",
        "MCP_API_TOKEN": TOKEN,
        "MCP_TLS_ENABLED": "false",
    })
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(cwd / "iserv_mcp_server.py")],
        cwd=cwd, env=env, stdout=log_file, stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 30
    while time.time() < deadline and proc.poll() is None:
        try:
            requests.get(
                f"http://127.0.0.1:{mcp_port}/mcp",
                headers={"Authorization": f"Bearer {TOKEN}"}, timeout=2,
            )
            return proc, log_file
        except requests.RequestException:
            time.sleep(0.2)
    log_file.flush()
    out = log_path.read_text(encoding="utf-8", errors="replace")
    proc.terminate()
    raise RuntimeError(f"MCP server ({cwd}) did not start:\n{out[-2000:]}")


async def run_mcp_scenarios(mcp_port: int, server, label: str) -> dict:
    """Run the homework tool scenarios over real MCP-over-HTTP; measure."""
    out: dict = {"label": label, "scenarios": {}}
    url = f"http://127.0.0.1:{mcp_port}/mcp"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            check(f"[{label}] tools/list contains 'homework'", "homework" in names, str(names))

            async def call(arguments: dict) -> tuple[list, float, dict]:
                mark = len(server.request_log)
                t0 = time.perf_counter()
                result = await session.call_tool("homework", arguments)
                wall = time.perf_counter() - t0
                payload = [json.loads(b.text) for b in result.content]
                stats = analyze_log_slice(server.request_log, mark, len(server.request_log))
                return payload, wall, stats

            # A) all entries with details (the issue's scenario)
            payload_a, wall_a, stats_a = await call({"include_details": True, "limit": 100})
            out["scenarios"]["A_details_all"] = {
                "wall_s": round(wall_a, 3), **stats_a, "payload": payload_a,
            }
            # B) no details
            payload_b, wall_b, stats_b = await call({})
            out["scenarios"]["B_no_details"] = {
                "wall_s": round(wall_b, 3), **stats_b, "payload": payload_b,
            }
            # C) past only, details, small limit
            payload_c, wall_c, stats_c = await call(
                {"status": "past", "include_details": True, "limit": 5}
            )
            out["scenarios"]["C_past_details_limit5"] = {
                "wall_s": round(wall_c, 3), **stats_c, "payload": payload_c,
            }
    return out


# ---------------------------------------------------------------------------
# baseline (base commit) helpers
# ---------------------------------------------------------------------------

def write_baseline_files(tmpdir: Path) -> Path:
    """Extract the base-commit versions of the server modules into tmpdir."""
    base = tmpdir / "baseline"
    base.mkdir(parents=True, exist_ok=True)
    for name in ("iserv_mcp_server.py", "iserv_messenger_rooms.py", "iserv_homework.py"):
        out = subprocess.run(
            ["git", "show", f"{BASE_COMMIT}:{name}"],
            cwd=REPO, capture_output=True, check=True,
        ).stdout
        (base / name).write_bytes(out)
    return base


def load_baseline_homework(baseline_dir: Path):
    spec = importlib.util.spec_from_file_location(
        "baseline_iserv_homework", baseline_dir / "iserv_homework.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def inprocess_measure(server, base_url: str, baseline_dir: Path) -> dict:
    """Compare get_homework() output + wall time: base vs branch (in-process)."""
    baseline_hw = load_baseline_homework(baseline_dir)

    def logged_in_session() -> requests.Session:
        s = requests.Session()
        s.headers.update({"User-Agent": "issue21-live-check/1.0"})
        login(s, base_url, "mockuser", "mockpass")
        return s

    res: dict = {}
    for label, module in (("base", baseline_hw), ("branch", iserv_homework)):
        s = logged_in_session()
        mark = len(server.request_log)
        t0 = time.perf_counter()
        entries = module.get_homework(s, base_url, include_details=True, limit=100)
        wall = time.perf_counter() - t0
        stats = analyze_log_slice(server.request_log, mark, len(server.request_log))
        s.close()
        json_str = json.dumps(entries, ensure_ascii=False, sort_keys=True)
        res[label] = {
            "wall_s": round(wall, 3), **stats,
            "json_sha256": hashlib.sha256(json_str.encode("utf-8")).hexdigest(),
            "n": len(entries),
        }
    return res


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main() -> int:
    phase("analyse+plan")
    print("== issue #21 live check: parallel homework detail pages ==")

    missing_id = add_synthetic_entries()
    total_entries = 1 + len(mock_iserv.PAST_EXERCISES)  # current + past
    # every entry gets a detail GET (one of them answers 404); the 404 entry
    # is still requested, only its merge is skipped locally
    n_detail_requests = total_entries
    n_merged = total_entries - 1
    print(f"mock data: {total_entries} entries, {n_detail_requests} detail GETs expected "
          f"({n_merged} merged, id {missing_id} -> 404), simulated RTT {RTT}s/request")

    # mock servers on random ports: one with RTT delay, one without (parity)
    mock_delayed = make_mock_server(0, request_delay=RTT)
    mock_plain = make_mock_server(0)
    for srv in (mock_delayed, mock_plain):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    delayed_url = f"http://127.0.0.1:{mock_delayed.server_port}"
    plain_url = f"http://127.0.0.1:{mock_plain.server_port}"
    print(f"mock iServ (delay {RTT}s): {delayed_url}   mock iServ (no delay): {plain_url}")

    tmpdir = Path(tempfile.mkdtemp(prefix="_issue21_tmp_", dir=REPO / "analysis"))
    procs: list[tuple[subprocess.Popen, object]] = []
    try:
        # -- baseline files (base commit) inside the worktree ----------------
        baseline_dir = write_baseline_files(tmpdir)
        print(f"baseline ({BASE_COMMIT}) extracted to {baseline_dir}")

        # -- in-process comparison against the plain mock (parity + timing) --
        phase("implementierung")
        ip_plain = inprocess_measure(mock_plain, plain_url, baseline_dir)
        check("in-process: base and branch return IDENTICAL homework JSON",
              ip_plain["base"]["json_sha256"] == ip_plain["branch"]["json_sha256"],
              f'{ip_plain["base"]["json_sha256"][:12]} vs {ip_plain["branch"]["json_sha256"][:12]}')
        check("in-process: entry count matches mock data",
              ip_plain["branch"]["n"] == total_entries,
              f'{ip_plain["branch"]["n"]} != {total_entries}')

        ip_timed = inprocess_measure(mock_delayed, delayed_url, baseline_dir)
        phase("mock-checks")
        b, c = ip_timed["base"], ip_timed["branch"]
        print(f"  in-process get_homework(include_details=True) on delayed mock:")
        print(f"    base  : wall={b['wall_s']}s  detail_span={b['detail_span_s']}s  "
              f"max_conc={b['max_concurrent_details']}  detail_req={b['detail']}  list_req={b['list']}")
        print(f"    branch: wall={c['wall_s']}s  detail_span={c['detail_span_s']}s  "
              f"max_conc={c['max_concurrent_details']}  detail_req={c['detail']}  list_req={c['list']}")
        check("in-process: request counts identical (base vs branch)",
              (b["detail"], b["list"]) == (c["detail"], c["list"]),
              f'base=({b["detail"]},{b["list"]}) branch=({c["detail"]},{c["list"]})')
        check("in-process: detail request count == n_detail_requests (one GET per entry)",
              c["detail"] == n_detail_requests, f'{c["detail"]} != {n_detail_requests}')
        check("in-process: base is sequential (detail_span ~ n*RTT and max_concurrent == 1)",
              b["max_concurrent_details"] == 1 and b["detail_span_s"] >= 0.7 * n_detail_requests * RTT,
              f'max_conc={b["max_concurrent_details"]} span={b["detail_span_s"]}s')
        check("in-process: branch is parallel (max_concurrent > 1)",
              c["max_concurrent_details"] > 1, str(c["max_concurrent_details"]))
        check("in-process: branch respects pool bound (max_concurrent <= 8)",
              c["max_concurrent_details"] <= iserv_homework.DETAIL_FETCH_MAX_WORKERS,
              str(c["max_concurrent_details"]))
        import math
        check("in-process: branch detail_span within pool bound (<= (ceil(n/8)+1)*RTT)",
              c["detail_span_s"] <= (math.ceil(n_detail_requests / iserv_homework.DETAIL_FETCH_MAX_WORKERS) + 1) * RTT,
              f'span={c["detail_span_s"]}s bound={(math.ceil(n_detail_requests / 8) + 1) * RTT:.2f}s')
        speedup_ip = b["detail_span_s"] / c["detail_span_s"] if c["detail_span_s"] else float("inf")
        check("in-process: detail-phase speedup >= 3x (expected ~pool size)",
              speedup_ip >= 3.0, f"{speedup_ip:.2f}x")
        ip_speedup = speedup_ip

        # -- real MCP subprocess runs: branch first, then baseline -----------
        runs: dict[str, dict] = {}
        for label, cwd in (("branch", REPO), ("base", baseline_dir)):
            mcp_port = free_port()
            log_path = tmpdir / f"mcp-{label}.log"
            proc, log_file = start_mcp_server(cwd, mock_delayed.server_port, mcp_port, log_path)
            procs.append((proc, log_file))
            print(f"MCP server [{label}]: http://127.0.0.1:{mcp_port}/mcp (cwd={cwd})")
            try:
                runs[label] = asyncio.run(run_mcp_scenarios(mcp_port, mock_delayed, label))
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                log_file.close()

        phase("auswertung")
        a_b, a_c = runs["base"]["scenarios"]["A_details_all"], runs["branch"]["scenarios"]["A_details_all"]

        # -- plausibility of the branch result --------------------------------
        payload_a = a_c["payload"]
        check("A: payload is a list with all entries", isinstance(payload_a, list) and len(payload_a) == total_entries,
              f"len={len(payload_a) if isinstance(payload_a, list) else type(payload_a)}")
        if isinstance(payload_a, list) and len(payload_a) == total_entries:
            due_dates = [e["due_date"] for e in payload_a]
            check("A: entries sorted by due_date desc (order unchanged)",
                  due_dates == sorted(due_dates, reverse=True), str(due_dates[:5]))
            check("A: first entry is the current one (id 9001)", payload_a[0]["id"] == 9001)
            with_details = [e for e in payload_a if "description" in e]
            check("A: every entry except the 404 one has merged detail fields",
                  len(with_details) == n_merged
                  and all({"description", "created_by", "submission", "task_state"} <= set(e) for e in with_details),
                  f"{len(with_details)}/{n_merged}")
            missing = [e for e in payload_a if e["id"] == missing_id]
            check("A: the 404 entry is present but skipped locally (no detail fields)",
                  len(missing) == 1 and "description" not in missing[0]
                  and missing[0]["title"].startswith("Synth"),
                  json.dumps(missing)[:200])
            check("A: attachments merged for entries with attachments",
                  any(e.get("attachments") and e["attachments"][0]["filename"].startswith("blatt-")
                      for e in payload_a if "description" in e))
            serialized = json.dumps(payload_a, ensure_ascii=False)
            check("A: no credentials/cookies/token in result",
                  TOKEN not in serialized and "mockpass" not in serialized
                  and "IServSession" not in serialized and "IServSAT" not in serialized)

        # -- request counts + timing: base vs branch ---------------------------
        check("A: upstream request counts identical (base vs branch) — only timing changes",
              (a_b["total"], a_b["auth"], a_b["list"], a_b["detail"])
              == (a_c["total"], a_c["auth"], a_c["list"], a_c["detail"]),
              f'base={a_b["total"]}/{a_b["auth"]}/{a_b["list"]}/{a_b["detail"]} '
              f'branch={a_c["total"]}/{a_c["auth"]}/{a_c["list"]}/{a_c["detail"]}')
        check("A: detail request count == n_detail_requests (one GET per entry, 404 included)",
              a_c["detail"] == n_detail_requests, f'{a_c["detail"]} != {n_detail_requests}')
        check("A: list request count == 2 (current + past)", a_c["list"] == 2, str(a_c["list"]))
        import math
        check("A: base is sequential (max_concurrent == 1, detail_span ~ n*RTT)",
              a_b["max_concurrent_details"] == 1 and a_b["detail_span_s"] >= 0.7 * n_detail_requests * RTT,
              f'max_conc={a_b["max_concurrent_details"]} span={a_b["detail_span_s"]}s')
        check("A: branch is parallel (max_concurrent > 1)", a_c["max_concurrent_details"] > 1,
              str(a_c["max_concurrent_details"]))
        check("A: branch respects pool bound (max_concurrent <= 8 and span <= (ceil(n/8)+1)*RTT)",
              a_c["max_concurrent_details"] <= iserv_homework.DETAIL_FETCH_MAX_WORKERS
              and a_c["detail_span_s"] <= (math.ceil(n_detail_requests / iserv_homework.DETAIL_FETCH_MAX_WORKERS) + 1) * RTT,
              f'max_conc={a_c["max_concurrent_details"]} span={a_c["detail_span_s"]}s')
        speedup_a = a_b["detail_span_s"] / a_c["detail_span_s"] if a_c["detail_span_s"] else float("inf")
        check("A: detail-phase speedup >= 3x (expected ~pool size ~8x)",
              speedup_a >= 3.0, f"{speedup_a:.2f}x (base {a_b['detail_span_s']}s vs branch {a_c['detail_span_s']}s)")
        wall_speedup = a_b["wall_s"] / a_c["wall_s"] if a_c["wall_s"] else float("inf")
        check("A: total tool-call wall time improved (branch faster than base)",
              a_c["wall_s"] < a_b["wall_s"],
              f'base={a_b["wall_s"]}s branch={a_c["wall_s"]}s speedup={wall_speedup:.2f}x')

        # -- results identical between base and branch (MCP level) ------------
        check("A: MCP payload identical base vs branch (results unchanged)",
              json.dumps(a_b["payload"], sort_keys=True, ensure_ascii=False)
              == json.dumps(a_c["payload"], sort_keys=True, ensure_ascii=False))

        # -- scenario B: no details -> no detail requests ----------------------
        b_b, b_c = runs["base"]["scenarios"]["B_no_details"], runs["branch"]["scenarios"]["B_no_details"]
        check("B: no detail requests when include_details is false",
              b_c["detail"] == 0 and len(b_c["payload"]) == total_entries,
              f'detail={b_c["detail"]} len={len(b_c["payload"])}')
        check("B: no detail fields without include_details",
              all("description" not in e for e in b_c["payload"]))

        # -- scenario C: past + limit ------------------------------------------
        c_c = runs["branch"]["scenarios"]["C_past_details_limit5"]
        check("C: past+limit=5 -> 5 entries, all past, 5 detail GETs",
              len(c_c["payload"]) == 5 and c_c["detail"] == 5
              and all(e["status"] == "past" for e in c_c["payload"]),
              f'len={len(c_c["payload"])} detail={c_c["detail"]}')

        # -- summary table ------------------------------------------------------
        print()
        print("== timing table (per MCP tool call, delayed mock, RTT=%.2fs) ==" % RTT)
        header = f'{"scenario":<24} {"impl":<7} {"wall_s":>7} {"reqs":>5} {"auth":>4} {"list":>4} {"detail":>6} {"dspan_s":>8} {"maxconc":>7}'
        print(header)
        for label in ("base", "branch"):
            for scen, data in runs[label]["scenarios"].items():
                print(f'{scen:<24} {label:<7} {data["wall_s"]:>7.3f} {data["total"]:>5} '
                      f'{data["auth"]:>4} {data["list"]:>4} {data["detail"]:>6} '
                      f'{data["detail_span_s"]:>8.3f} {data["max_concurrent_details"]:>7}')
        print()
        print(f"in-process get_homework(include_details=True): base wall={b['wall_s']}s "
              f"detail_span={b['detail_span_s']}s | branch wall={c['wall_s']}s "
              f"detail_span={c['detail_span_s']}s -> speedup {ip_speedup:.2f}x")
        print(f"MCP call A: base wall={a_b['wall_s']}s detail_span={a_b['detail_span_s']}s | "
              f"branch wall={a_c['wall_s']}s detail_span={a_c['detail_span_s']}s "
              f"-> detail speedup {speedup_a:.2f}x, wall speedup {wall_speedup:.2f}x")

        summary = {
            "rtt_s": RTT,
            "entries": total_entries,
            "detail_requests_expected": n_detail_requests,
            "details_merged_expected": n_merged,
            "missing_detail_id": missing_id,
            "inprocess": ip_timed | {"detail_speedup": round(ip_speedup, 2)},
            "mcp_runs": {k: {s: {kk: vv for kk, vv in d.items() if kk != "payload"}
                              for s, d in v["scenarios"].items()}
                         for k, v in runs.items()},
            "mcp_A_base_vs_branch": {
                "base": {kk: a_b[kk] for kk in ("wall_s", "total", "auth", "list", "detail", "detail_span_s", "max_concurrent_details")},
                "branch": {kk: a_c[kk] for kk in ("wall_s", "total", "auth", "list", "detail", "detail_span_s", "max_concurrent_details")},
                "detail_speedup": round(speedup_a, 2),
                "wall_speedup": round(wall_speedup, 2),
                "payload_identical": json.dumps(a_b["payload"], sort_keys=True, ensure_ascii=False)
                                     == json.dumps(a_c["payload"], sort_keys=True, ensure_ascii=False),
            },
            "phases_s": {k: round(v, 2) for k, v in PHASES.items()},
        }
        out_json = REPO / "analysis" / "issue-21-live-results.json"
        out_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"summary written to {out_json}")

    finally:
        for proc, log_file in procs:
            if proc.poll() is None:
                proc.terminate()
        for srv in (mock_delayed, mock_plain):
            srv.shutdown()
            srv.server_close()
        shutil.rmtree(tmpdir, ignore_errors=True)

    failed = [r for r in RESULTS if not r[1]]
    print()
    print(f"== issue-21 live check: {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed ==")
    for name, ok, detail in failed:
        print(f"  FAILED: {name} — {detail}")
    print(f"phases: { {k: round(v, 2) for k, v in PHASES.items()} }")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
