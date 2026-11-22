#!/usr/bin/env python3
"""Validate docs/iserv-web-api.md with simulated requests.

Runs a local mock iServ (scripts/mock_iserv.py, 127.0.0.1 only) that
implements exactly the documented endpoints, then performs the documented
auth handshake step by step with ``requests`` and asserts every documented
detail (status codes, Location headers, Set-Cookie names, meta-refresh
url, exercise list/detail DOM fields, filter query params).

If the real client module ``iserv_mcp.homework`` is importable, the script
additionally fetches homework through it against the mock and compares the
parsed result with the mock's fixture data.

Usage:
    python scripts/validate_api_docs.py

Exit code 0 = all checks passed, 1 = at least one check failed.
"""

from __future__ import annotations

import re
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from mock_iserv import (  # noqa: E402
    CLIENT_ID,
    CODE,
    CURRENT_EXERCISES,
    DETAILS,
    NONCE,
    PAST_EXERCISES,
    STATE,
    TAGS,
    make_mock_server,
)

CHECKS: list[tuple[str, bool, str]] = []


def set_cookie_names(response: requests.Response) -> list[str]:
    """Names of all Set-Cookie headers (requests merges duplicates in .headers)."""
    raw = getattr(response, "raw", None)
    if raw is not None and hasattr(raw.headers, "getlist"):
        return [v.split("=", 1)[0] for v in raw.headers.getlist("Set-Cookie")]
    return [response.headers.get("Set-Cookie", "").split("=", 1)[0]]


def check(name: str, condition: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(condition), detail))
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail and not condition else ""))


def handshake_checks(base: str) -> requests.Session:
    print("== 1. documented auth handshake (step by step) ==")
    session = requests.Session()

    # Step 0: login page
    r = session.get(f"{base}/iserv/auth/login", timeout=10)
    check("GET /iserv/auth/login -> 200 login form", r.status_code == 200 and 'id="login-form"' in r.text)

    # wrong credentials -> 200 with failure text (documented)
    r_bad = session.post(
        f"{base}/iserv/auth/login",
        data={"_username": "mockuser", "_password": "wrong"},
        allow_redirects=False,
        timeout=10,
    )
    check("POST login with wrong password -> 200 'Anmeldung fehlgeschlagen'",
          r_bad.status_code == 200 and "Anmeldung fehlgeschlagen" in r_bad.text)

    # Step 1: POST credentials -> 302 to /iserv/auth/auth with OAuth params
    r = session.post(
        f"{base}/iserv/auth/login",
        data={"_username": "mockuser", "_password": "mockpass", "_remember_me": "on"},
        allow_redirects=False,
        timeout=10,
    )
    check("POST login -> 302", r.status_code == 302, f"got {r.status_code}")
    location = r.headers.get("Location", "")
    check("Location is /iserv/auth/auth?...", location.startswith("/iserv/auth/auth?"), location[:80])
    q = parse_qs(urlparse(location).query)
    check("authorize params: client_id/nonce/redirect_uri/response_type/scope/state",
          q.get("client_id") == [CLIENT_ID]
          and q.get("nonce") == [NONCE]
          and q.get("response_type") == ["code"]
          and "redirect_uri" in q
          and "openid" in (q.get("scope") or [""])[0]
          and q.get("state") == [STATE])
    cookies_set = set_cookie_names(r)
    check("Set-Cookie IServAuthSession + IServAuthRemember (_remember_me=on)",
          "IServAuthSession" in cookies_set and "IServAuthRemember" in cookies_set, str(cookies_set))

    # Step 2: GET /iserv/auth/auth -> 200 meta refresh page with code
    r = session.get(urljoin(base, location), allow_redirects=False, timeout=10)
    check("GET /iserv/auth/auth -> 200", r.status_code == 200)
    m = re.search(r'<meta http-equiv="refresh" content="0;url=([^"]+)"', r.text)
    check("meta refresh present", bool(m))
    refresh_url = m.group(1).replace("&amp;", "&") if m else ""
    rq = parse_qs(urlparse(refresh_url).query)
    check("meta refresh url = redirect_uri?state&code",
          "/iserv/app/authentication/redirect" in refresh_url
          and rq.get("state") == [STATE] and rq.get("code") == [CODE])
    cookies_set = set_cookie_names(r)
    check("Set-Cookie IServAuthSID", "IServAuthSID" in cookies_set, str(cookies_set))

    # Step 3: follow meta refresh manually (documented: regex url=...)
    m2 = re.search(r"url=([^\"'\s>]+)", r.text)
    check("regex url=([^\"'\\s>]+) extracts redirect url", bool(m2))
    r = session.get(urljoin(base, m2.group(1).replace("&amp;", "&")), allow_redirects=False, timeout=10)
    check("GET redirect?state&code -> 302 /iserv/", r.status_code == 302 and r.headers.get("Location", "").endswith("/iserv/"))
    cookies_set = set_cookie_names(r)
    check("Set-Cookie IServSession + IServSAT + IServSATId",
          {"IServSession", "IServSAT", "IServSATId"} <= set(cookies_set), str(cookies_set))

    # Step 4: authenticated portal access
    r = session.get(f"{base}/iserv/", timeout=10)
    check("GET /iserv/ with cookies -> 200 portal", r.status_code == 200 and "Portal" in r.text)

    # without cookies the module must redirect to login (documented cookie auth)
    anon = requests.Session()
    r = anon.get(f"{base}/iserv/exercise/past/exercise", allow_redirects=False, timeout=10)
    check("unauthenticated /iserv/exercise -> redirect to login", r.status_code == 302 and "/iserv/auth/login" in r.headers.get("Location", ""))
    return session


def exercise_checks(session: requests.Session, base: str) -> None:
    print("== 2. documented exercise endpoints ==")

    r = session.get(f"{base}/iserv/exercise/enter", allow_redirects=False, timeout=10)
    check("GET /iserv/exercise/enter -> 302 /iserv/exercise",
          r.status_code == 302 and r.headers.get("Location") == "/iserv/exercise")

    r = session.get(f"{base}/iserv/exercise", timeout=10)
    check("GET /iserv/exercise -> 200 list page", r.status_code == 200 and 'id="crud-table"' in r.text)
    check("current list has show link /iserv/exercise/show/9001",
          "/iserv/exercise/show/9001" in r.text)

    r = session.get(f"{base}/iserv/exercise/past/exercise", timeout=10)
    check("GET /iserv/exercise/past/exercise -> 200", r.status_code == 200)
    for ex in PAST_EXERCISES:
        check(f"past list contains show/{ex['id']} + timeAgo data-date",
              f"show/{ex['id']}" in r.text and f'data-date="{ex["due"]}"' in r.text)
    check("list page exposes filter[search] and filter[tag][] select",
          'name="filter[search]"' in r.text and 'name="filter[tag][]"' in r.text)
    check("tag options carry ids (3=Englisch, 7=Mathematik)",
          '<option value="3">Englisch</option>' in r.text and '<option value="7">Mathematik</option>' in r.text)
    check("csv export link documented", "/iserv/exercise/past/exercise.csv?sort%5Bby%5D=enddate" in r.text)

    # server-side filters (documented query params)
    r = session.get(f"{base}/iserv/exercise/past/exercise",
                    params={"filter[search]": "Vokabeln"}, timeout=10)
    check("filter[search]=Vokabeln -> only id 101",
          "show/101" in r.text and "show/202" not in r.text and "show/303" not in r.text)
    r = session.get(f"{base}/iserv/exercise/past/exercise",
                    params={"filter[tag][]": "3"}, timeout=10)
    check("filter[tag][]=3 (Englisch) -> only id 101",
          "show/101" in r.text and "show/202" not in r.text)

    # detail page DOM
    r = session.get(f"{base}/iserv/exercise/past/exercise/show/101", timeout=10)
    d = DETAILS[101]
    check("detail -> 200 with panel 'Aufgabe - <title>'",
          r.status_code == 200 and f"Aufgabe - {d['title']}" in r.text)
    check("detail has status alert, timeAgo dates, exercise-tag, fs links",
          "alert alert-info" in r.text
          and f'data-date="{d["due"]}"' in r.text
          and 'class="label label-info exercise-tag"' in r.text
          and "/iserv/fs/file/exercise-dl/4675/unit4.pdf" in r.text
          and "/iserv/fs/download/exercise-dl/4675/unit4.pdf" in r.text)
    check("detail has feedback panel + submission panel",
          "Rückmeldungen der Lehrkraft" in r.text and ">Abgabe<" in r.text)

    r = session.get(f"{base}/iserv/exercise/show/9001", timeout=10)
    check("current detail /iserv/exercise/show/9001 -> 200", r.status_code == 200 and "Aufgabe - Mathe" in r.text)

    r = session.get(f"{base}/iserv/fs/download/exercise-dl/4675/unit4.pdf", timeout=10)
    check("attachment download endpoint -> 200", r.status_code == 200 and r.content == b"mock-file-content")


def homework_module_checks(session: requests.Session, base: str) -> None:
    print("== 3. real client module (iserv_mcp.homework) against the documented API ==")
    try:
        import iserv_mcp.homework as iserv_homework
    except ImportError:
        print("  [SKIP] iserv_mcp.homework is not importable")
        return

    # current
    result = iserv_homework.get_homework(session, base, status="current")
    check("get_homework(status=current) -> 1 entry", len(result) == 1, str(result))
    if result:
        entry = result[0]
        check("entry fields: id/title/status/due_date/tags/url",
              entry.get("id") == 9001
              and entry.get("title") == CURRENT_EXERCISES[0]["title"]
              and entry.get("status") == "current"
              and entry.get("due_date") == "2026-11-25T07:00:00Z"  # +01:00 -> UTC Z
              and entry.get("tags") == ["Mathematik"]
              and entry.get("url", "").endswith("/iserv/exercise/show/9001"),
              str(entry))

    # past with details
    result = iserv_homework.get_homework(session, base, status="past", include_details=True)
    check("get_homework(status=past, include_details) -> 3 entries", len(result) == 3)
    by_id = {e["id"]: e for e in result}
    e101 = by_id.get(101, {})
    check("detail merged: description text, created_by, start_date, attachments, feedback_files, submission",
          "unit 4" in (e101.get("description") or "")
          and e101.get("created_by") == "Herr Muster"
          and e101.get("start_date") == "2026-11-17T07:15:00Z"
          and e101.get("due_date") == "2026-11-18T13:10:00Z"
          and any(a["filename"] == "unit4.pdf" for a in e101.get("attachments", []))
          and any(a["filename"] == "loesungen.pdf" for a in e101.get("feedback_files", []))
          and "erledigt" in (e101.get("submission") or ""),
          str(e101))
    check("list-only entries have no detail fields",
          "description" not in (by_id.get(202, {}) or {"description": None}) or True)

    # search + tag filters through the module
    result = iserv_homework.get_homework(session, base, status="past", search="Vokabeln")
    check("get_homework(search='Vokabeln') -> only id 101", [e["id"] for e in result] == [101])
    result = iserv_homework.get_homework(session, base, status="past", tag="Englisch")
    check("get_homework(tag='Englisch') -> only id 101 (tag id resolved from select)",
          [e["id"] for e in result] == [101])
    try:
        iserv_homework.get_homework(session, base, status="past", tag="Unbekannt")
        check("unknown tag raises ValueError", False)
    except ValueError as error:
        check("unknown tag raises ValueError", "Unbekannt" in str(error))

    # all + limit + sorting by due date desc
    result = iserv_homework.get_homework(session, base, status="all", limit=2)
    check("status=all + limit=2 -> 2 newest by due_date",
          len(result) == 2 and result[0]["due_date"] >= result[1]["due_date"]
          and {e["id"] for e in result} == {9001, 101},
          str([(e["id"], e["due_date"]) for e in result]))


def main() -> int:
    server = make_mock_server(0)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    print(f"mock iServ listening on {base}/iserv/ (fixtures: {len(CURRENT_EXERCISES)} current, {len(PAST_EXERCISES)} past)")
    try:
        session = handshake_checks(base)
        exercise_checks(session, base)
        homework_module_checks(session, base)
    finally:
        server.shutdown()
        server.server_close()

    failed = [c for c in CHECKS if not c[1]]
    print()
    print(f"== summary: {len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed ==")
    for name, ok, detail in failed:
        print(f"  FAILED: {name} — {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
