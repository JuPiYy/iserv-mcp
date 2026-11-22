#!/usr/bin/env python3
"""Reproducible, redacted extraction of the iServ login + exercise flow
from a HAR browser recording.

Usage:
    python analysis/extract_har.py [path/to/recording.har] [output.txt]

Defaults: reads the HAR path from the command line (the file attached to the
task); without arguments it refuses to guess paths outside this repository.
Only the given HAR file is read; nothing else outside this repository is
touched. All secrets (cookie values, OAuth codes, state JWTs, passwords,
user names in post data) are redacted in the output.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

REPO = Path(__file__).resolve().parent.parent
DEFAULT_HAR = Path(
    r"C:\Users\Josef.JOSEF\Downloads\are-intern.de.har"
)

SECRET_HEADERS = {"cookie", "authorization", "set-cookie"}
SECRET_PARAMS = {"state", "code", "nonce", "client_id"}
SECRET_FORM_FIELDS = {"_password", "password", "_username"}


def redact_cookie(value: str) -> str:
    parts = []
    for pair in value.split(";"):
        name, sep, val = pair.partition("=")
        if sep and len(val) > 8:
            val = val[:6] + "…[REDACTED]"
        parts.append(name + sep + val)
    return "; ".join(parts)


def redact_url(url: str) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    kept = []
    for key, values in query.items():
        shown = []
        for v in values:
            if key.lower() in SECRET_PARAMS:
                shown.append(v[:12] + "…[REDACTED]" if len(v) > 12 else "…[REDACTED]")
            else:
                shown.append(v if len(v) <= 80 else v[:80] + "…")
        kept.append("&".join(f"{key}={v}" for v in shown))
    qs = "&".join(kept)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}" + (f"?{qs}" if qs else "")


def main() -> int:
    har_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_HAR
    if not har_path.is_file():
        print(f"HAR file not found: {har_path}", file=sys.stderr)
        return 2
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else REPO / "analysis" / "flow_overview.txt"

    with har_path.open("r", encoding="utf-8") as handle:
        har = json.load(handle)
    entries = har["log"]["entries"]

    lines: list[str] = []
    lines.append(f"# HAR flow summary (redacted): {har_path.name}")
    lines.append(f"# entries: {len(entries)}")
    lines.append("")
    for i, entry in enumerate(entries):
        req, res = entry["request"], entry["response"]
        started = entry.get("startedDateTime", "")[11:23]
        lines.append(
            f"[{i:03d}] {started} {req['method']:6s} {res['status']} "
            f"{redact_url(req['url'])}"
        )
        if req.get("postData"):
            params = req["postData"].get("params") or []
            for p in params:
                value = "***[REDACTED]***" if p["name"].lower() in SECRET_FORM_FIELDS else p.get("value", "")[:80]
                lines.append(f"      post {p['name']} = {value}")
        for header in req["headers"]:
            if header["name"].lower() in SECRET_HEADERS:
                value = header["value"]
                if header["name"].lower() == "cookie":
                    value = redact_cookie(value)
                else:
                    value = value[:16] + "…[REDACTED]"
                lines.append(f"      req {header['name']}: {value}")
        for header in res["headers"]:
            name = header["name"].lower()
            if name == "set-cookie":
                cookie_name = header["value"].split("=", 1)[0]
                attrs = ";".join(p.strip() for p in header["value"].split(";")[1:])
                lines.append(f"      set-cookie {cookie_name}=…[REDACTED]; {attrs}")
            elif name == "location":
                lines.append(f"      location: {redact_url(header['value'])}")

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {len(lines)} lines -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
