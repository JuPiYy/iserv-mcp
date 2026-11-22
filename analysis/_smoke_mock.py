"""One-off smoke test for the extended mock (analysis/mock_iserv.py)."""
import json
import re
import sys
import threading
from pathlib import Path
from urllib.parse import urljoin

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analysis.mock_iserv import (
    BIG_ROOM_ID,
    SMALL_ROOM_ID,
    make_mock_server,
)

srv = make_mock_server(0)
srv.request_delay = 0.0
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_port}"

s = requests.Session()
s.get(base + "/iserv/auth/login", timeout=5)
s.post(base + "/iserv/auth/login", data={"_username": "mockuser", "_password": "mockpass"}, allow_redirects=True, timeout=5)
r = s.get(base + "/iserv/", allow_redirects=True, timeout=5)
m = re.search(r"url=([^\"'\s>]+)", r.text)
if m:
    r = s.get(urljoin(r.url, m.group(1).replace("&amp;", "&")), allow_redirects=True, timeout=5)
r = s.get(base + "/iserv/", allow_redirects=True, timeout=5)
print("portal:", r.status_code, "cookies:", sorted(c.name for c in s.cookies))

r = s.post(base + "/iserv/messenger/authenticate", headers={"Origin": base}, timeout=5)
print("authenticate:", r.status_code, r.json())
auth = r.json()
h = {"Authorization": f"Bearer {auth['access_token']}"}

r = s.get(base + "/_matrix/client/v3/sync", params={"timeout": "0"}, headers=h, timeout=5)
print("sync:", r.status_code, list(r.json()["rooms"]["join"].keys()))

r = s.get(base + f"/_matrix/client/v3/rooms/{BIG_ROOM_ID}/messages", params={"dir": "b", "limit": 1000}, headers=h, timeout=10)
d = r.json()
print("messages page1:", r.status_code, "chunk:", len(d["chunk"]), "start:", d["start"], "end:", d["end"])
tok = d["end"]
total = len(d["chunk"])
pages = 1
while True:
    r = s.get(base + f"/_matrix/client/v3/rooms/{BIG_ROOM_ID}/messages", params={"dir": "b", "limit": 1000, "from": tok}, headers=h, timeout=10)
    d = r.json()
    if not d["chunk"]:
        pages += 1
        break
    total += len(d["chunk"])
    tok = d["end"]
    pages += 1
print("full history: pages(incl. final empty):", pages, "total events:", total)

r = s.get(base + f"/_matrix/client/v3/rooms/{BIG_ROOM_ID}/messages", params={"dir": "b", "limit": 100}, headers=h, timeout=10)
print("limit=100 chunk:", len(r.json()["chunk"]))

r = s.get(base + f"/_matrix/client/v3/rooms/{SMALL_ROOM_ID}/event/$small0", headers=h, timeout=5)
print("event:", r.status_code, r.json()["event_id"])
r = s.get(base + f"/_matrix/client/v3/rooms/{SMALL_ROOM_ID}/members", params={"not_membership": "leave"}, headers=h, timeout=5)
print("members:", r.status_code, len(r.json()["chunk"]))
r = s.post(base + "/iserv/messenger/api/lookup/account", json={"identifiers": ["@alice:mock"]}, headers={"Origin": base}, timeout=5)
print("lookup:", r.status_code, r.json())
r = s.get(base + "/_matrix/client/v3/sync", timeout=5)
print("sync no bearer:", r.status_code)

print("request log entries:", len(srv.request_log))
msg_log = [e for e in srv.request_log if e["path"].endswith("/messages")]
print("messages requests logged:", len(msg_log), "limits:", [e["limit"] for e in msg_log])
srv.shutdown()
srv.server_close()
