"""Internal iServ exercise (homework) client used by the MCP server.

Read-only access to the iServ exercise module ("Aufgaben"), reverse
engineered from a browser recording and documented in
``docs/iserv-web-api.md``:

* list pages:  ``/iserv/exercise`` (current) and
  ``/iserv/exercise/past/exercise`` (past), server-rendered HTML with a
  ``table#crud-table``; filters via GET params ``filter[search]`` and
  ``filter[tag][]`` (tag ids come from the ``select[name="filter[tag][]"]``
  on the page);
* detail pages: ``/iserv/exercise/show/{id}`` and
  ``/iserv/exercise/past/exercise/show/{id}`` with the panels
  "Rückmeldungen der Lehrkraft", "Aufgabe - {title}" and "Abgabe";
* attachments: ``/iserv/fs/file/exercise-dl/{fileId}/{name}`` (open) and
  ``/iserv/fs/download/exercise-dl/{fileId}/{name}`` (download).

The session must already be web-authenticated (see ``login`` in
``iserv_messenger_rooms``); no Matrix token is needed here. All timestamps
in the returned dicts are ISO-8601 UTC with a "Z" suffix, like the messenger
tools. HTML is parsed with a small stdlib ``html.parser`` based tree — no
third-party dependency.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import re
import threading
from urllib.parse import urljoin, urlparse

import requests

from iserv_mcp import http as iserv_http
from iserv_mcp.messenger import format_utc_timestamp, parse_iso8601


# List endpoints of the exercise module, by status label.
EXERCISE_LIST_PATHS = {
    "current": "/iserv/exercise",
    "past": "/iserv/exercise/past/exercise",
}

STATUS_LABELS = ("current", "past", "all")

DEFAULT_HOMEWORK_LIMIT = 100

# Bounded thread-pool size used to fetch exercise detail pages in parallel
# when include_details=True (performance issue #21).
DETAIL_FETCH_MAX_WORKERS = 8

_SHOW_HREF_RE = re.compile(r"/show/(\d+)(?:\?|$)")
_FILE_HREF_RE = re.compile(r"/fs/(file|download)/exercise-dl/(\d+)/([^\"']+)")

_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}

_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "dd", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
    "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p",
    "pre", "section", "table", "td", "th", "tr", "ul",
}


# ---------------------------------------------------------------------------
# Minimal HTML tree (stdlib only)
# ---------------------------------------------------------------------------


class _Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tag = tag
        self.attrs = {key: (value or "") for key, value in attrs}
        self.children: list[_Node | str] = []


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root", [])
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag, attrs)
        self._stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._stack[-1].children.append(_Node(tag, attrs))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self._stack[-1].children.append(data)


def parse_html(text: str) -> _Node:
    builder = _TreeBuilder()
    builder.feed(text)
    builder.close()
    return builder.root


def find_all(node: _Node, predicate) -> list[_Node]:
    found: list[_Node] = []

    def visit(current: _Node) -> None:
        for child in current.children:
            if isinstance(child, _Node):
                if predicate(child):
                    found.append(child)
                visit(child)

    visit(node)
    return found


def find(node: _Node, predicate) -> _Node | None:
    for child in find_all(node, predicate):
        return child
    return None


def _classes(node: _Node) -> set[str]:
    return set(node.attrs.get("class", "").split())


def text_of(node: _Node | None) -> str:
    """Concatenated text content of a node, whitespace-normalized."""
    if node is None:
        return ""
    parts: list[str] = []

    def visit(current: _Node) -> None:
        for child in current.children:
            if isinstance(child, str):
                parts.append(child)
            else:
                visit(child)

    visit(node)
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def html_to_text(node: _Node | None) -> str:
    """Render a HTML fragment as plain text (block tags become newlines)."""
    if node is None:
        return ""
    lines: list[str] = []
    current: list[str] = []

    def flush() -> None:
        line = re.sub(r"\s+", " ", "".join(current)).strip()
        if line:
            lines.append(line)
        current.clear()

    def visit(item: _Node | str) -> None:
        if isinstance(item, str):
            current.append(item)
            return
        if item.tag == "br":
            flush()
            return
        if item.tag in _BLOCK_TAGS:
            flush()
        for child in item.children:
            visit(child)
        if item.tag in _BLOCK_TAGS:
            flush()

    for child in node.children:
        visit(child)
    flush()
    return "\n".join(lines)


def _parse_timestamp(value: str | None) -> str | None:
    """Normalize an ISO-8601 timestamp to UTC with "Z" suffix (or None)."""
    if not value:
        return None
    try:
        return format_utc_timestamp(parse_iso8601(value.strip(), "date"))
    except ValueError:
        return None


def _href_path(href: str) -> str:
    """Reduce an absolute or relative href to path + query (no host leak)."""
    parsed = urlparse(href)
    if parsed.scheme:
        return parsed.path + (f"?{parsed.query}" if parsed.query else "")
    return href


# ---------------------------------------------------------------------------
# List page parsing
# ---------------------------------------------------------------------------


def _parse_tag_options(root: _Node) -> dict[str, str]:
    """Map tag name -> tag id from the filter select of the list page."""
    options: dict[str, str] = {}
    select = find(
        root, lambda n: n.tag == "select" and n.attrs.get("name") == "filter[tag][]"
    )
    if select is None:
        return options
    for option in find_all(select, lambda n: n.tag == "option"):
        value = option.attrs.get("value", "")
        label = text_of(option)
        if value and value not in ("__any", "__none") and label:
            options[label] = value
    return options


def _parse_list_row(row: _Node) -> dict | None:
    cells = [c for c in row.children if isinstance(c, _Node) and c.tag == "td"]
    link = find(row, lambda n: n.tag == "a" and _SHOW_HREF_RE.search(n.attrs.get("href", "")))
    if link is None:
        return None
    match = _SHOW_HREF_RE.search(link.attrs["href"])
    entry: dict = {
        "id": int(match.group(1)),
        "title": text_of(link),
        "url": _href_path(link.attrs["href"]),
    }

    state_span = find(
        cells[0] if cells else row,
        lambda n: n.tag == "span" and n.attrs.get("title"),
    )
    if state_span is not None:
        entry["state"] = state_span.attrs.get("title") or None

    due_date: str | None = None
    feedback: str | None = None
    tags: list[str] = []
    for cell in cells[1:]:  # first cell is the state icon
        classes = _classes(cell)
        if "iserv-admin-list-field-date" in classes:
            timeago = find(cell, lambda n: "timeAgo" in _classes(n))
            due_date = _parse_timestamp(
                timeago.attrs.get("data-date") if timeago is not None else None
            )
        elif "iserv-admin-list-field-textarea" in classes:
            continue  # title cell, already handled via the link
        elif any(
            "tags-width" in _classes(div)
            for div in find_all(cell, lambda n: n.tag == "div")
        ):
            tags_text = text_of(cell)
            tags = [] if tags_text.lower() == "keine" else [
                part.strip() for part in tags_text.split(",") if part.strip()
            ]
        else:
            text = text_of(cell)
            if text and text.lower() != "keine":
                feedback = text

    entry["due_date"] = due_date
    entry["feedback"] = feedback
    entry["tags"] = tags
    entry.setdefault("state", None)
    return entry


def parse_exercise_list(html_text: str) -> tuple[list[dict], dict[str, str]]:
    """Parse a list page into (entries, tag_options).

    Each entry: {"id", "title", "url", "due_date", "state", "feedback",
    "tags"}. "due_date" is ISO-8601 UTC with "Z" suffix or None.
    """
    root = parse_html(html_text)
    entries: list[dict] = []
    table = find(root, lambda n: n.tag == "table" and n.attrs.get("id") == "crud-table")
    if table is not None:
        tbody = find(table, lambda n: n.tag == "tbody")
        for row in find_all(tbody if tbody is not None else table, lambda n: n.tag == "tr"):
            parsed = _parse_list_row(row)
            if parsed is not None:
                entries.append(parsed)
    return entries, _parse_tag_options(root)


# ---------------------------------------------------------------------------
# Detail page parsing
# ---------------------------------------------------------------------------


def _parse_file_rows(scope: _Node) -> list[dict]:
    """File rows (Name/Größe/open/download) inside one panel.

    One entry per table row: the first ``/fs/file/exercise-dl/`` link of the
    row is the file name (later links in the same row are the dropdown's
    "Öffnen" action), the following ``td`` is the size, the first
    ``/fs/download/exercise-dl/`` link is the download URL.
    """
    files: list[dict] = []
    for row in find_all(scope, lambda n: n.tag == "tr"):
        link = find(row, lambda n: n.tag == "a" and "/fs/file/exercise-dl/" in n.attrs.get("href", ""))
        if link is None:
            continue
        match = _FILE_HREF_RE.search(link.attrs["href"])
        if not match:
            continue
        cells = [c for c in row.children if isinstance(c, _Node) and c.tag == "td"]
        name_index = next(
            (i for i, cell in enumerate(cells) if _contains(cell, link)),
            None,
        )
        size = ""
        if name_index is not None and name_index + 1 < len(cells):
            size = text_of(cells[name_index + 1])
        download_url = None
        dl = find(row, lambda n: n.tag == "a" and "/fs/download/exercise-dl/" in n.attrs.get("href", ""))
        if dl is not None:
            download_url = _href_path(dl.attrs["href"])
        files.append({
            "filename": text_of(link) or match.group(3),
            "file_id": int(match.group(2)),
            "size": size or None,
            "open_url": _href_path(link.attrs["href"]),
            "download_url": download_url,
        })
    return files


def _contains(node: _Node, target: _Node) -> bool:
    for child in node.children:
        if isinstance(child, _Node):
            if child is target or _contains(child, target):
                return True
    return False


def _parse_task_panel(panel: _Node, title: str) -> dict:
    result: dict = {"title": title}

    alert = find(panel, lambda n: n.tag == "div" and "alert" in _classes(n))
    if alert is not None:
        result["task_state"] = text_of(alert) or None

    description = find(
        panel, lambda n: n.tag == "div" and "text-break-word" in _classes(n)
    )
    if description is not None:
        text = html_to_text(description)
        if text:
            result["description"] = text

    # meta table: the table-condensed whose headers are
    # "Erstellt von" | "Starttermin" | "Abgabetermin" (file tables in the
    # same panel have headers Name/Größe instead)
    meta_table = None
    for table in find_all(
        panel, lambda n: n.tag == "table" and "table-condensed" in _classes(n)
    ):
        headers = [text_of(th) for th in find_all(table, lambda n: n.tag == "th")]
        if "Erstellt von" in headers or "Abgabetermin" in headers:
            meta_table = table
            break
    if meta_table is not None:
        headers = [text_of(th) for th in find_all(meta_table, lambda n: n.tag == "th")]
        body = find(meta_table, lambda n: n.tag == "tbody")
        rows = find_all(body if body is not None else meta_table, lambda n: n.tag == "tr")
        if rows:
            cells = [c for c in rows[0].children if isinstance(c, _Node) and c.tag == "td"]
            values = list(zip(headers, cells))
            for header, cell in values:
                if header == "Erstellt von":
                    result["created_by"] = text_of(cell) or None
                elif header == "Starttermin":
                    timeago = find(cell, lambda n: "timeAgo" in _classes(n))
                    result["start_date"] = _parse_timestamp(
                        timeago.attrs.get("data-date") if timeago is not None else None
                    ) or (text_of(cell) or None)
                elif header == "Abgabetermin":
                    timeago = find(cell, lambda n: "timeAgo" in _classes(n))
                    result["due_date"] = _parse_timestamp(
                        timeago.attrs.get("data-date") if timeago is not None else None
                    ) or (text_of(cell) or None)

    tags = [
        text_of(a)
        for a in find_all(panel, lambda n: n.tag == "a" and "exercise-tag" in _classes(n))
    ]
    result["tags"] = [t for t in tags if t]

    attachments = _parse_file_rows(panel)
    if attachments:
        result["attachments"] = attachments
    return result


def parse_exercise_detail(html_text: str) -> dict:
    """Parse a detail page (``.../show/{id}``) into a flat dict."""
    root = parse_html(html_text)
    result: dict = {}
    for panel in find_all(
        root, lambda n: n.tag == "div" and "panel" in _classes(n)
    ):
        heading = find(
            panel, lambda n: n.tag == "h3" and "panel-title" in _classes(n)
        )
        if heading is None:
            continue
        title = text_of(heading)
        if title.startswith("Aufgabe - "):
            result.update(_parse_task_panel(panel, title[len("Aufgabe - "):]))
        elif title == "Rückmeldungen der Lehrkraft":
            files = _parse_file_rows(panel)
            if files:
                result["feedback_files"] = files
        elif title == "Abgabe":
            # the status sentence lives in an alert div; the rest of the
            # panel is form markup ("Previous submission types ...")
            alert = find(panel, lambda n: n.tag == "div" and "alert" in _classes(n))
            if alert is not None:
                status = text_of(alert)
                if status:
                    result["submission"] = status
    return result


# ---------------------------------------------------------------------------
# HTTP fetch + orchestration
# ---------------------------------------------------------------------------


def fetch_exercise_list(
    session: requests.Session,
    base_url: str,
    list_path: str,
    *,
    search: str | None = None,
    tag_id: str | None = None,
    timeout: float | tuple[float, float] | None = None,
) -> tuple[list[dict], dict[str, str]]:
    """Fetch one list page; returns (entries, tag_options).

    ``timeout=None`` uses the shared (connect, read) default from
    ``iserv_http`` (with retry/backoff for transient failures).
    """
    params: dict[str, str] = {}
    if search:
        params["filter[search]"] = search
    if tag_id:
        params["filter[tag][]"] = tag_id
    response = iserv_http.get(
        session, urljoin(base_url, list_path), params=params or None, timeout=timeout
    )
    response.raise_for_status()
    return parse_exercise_list(response.text)


def fetch_exercise_detail(
    session: requests.Session,
    base_url: str,
    detail_path: str,
    *,
    timeout: float | tuple[float, float] | None = None,
) -> dict:
    """Fetch one detail page (path like /iserv/exercise/.../show/{id})."""
    response = iserv_http.get(
        session, urljoin(base_url, detail_path), timeout=timeout
    )
    response.raise_for_status()
    return parse_exercise_detail(response.text)


def _merge_details_parallel(
    session: requests.Session,
    base_url: str,
    entries: list[dict],
    *,
    max_workers: int = DETAIL_FETCH_MAX_WORKERS,
) -> None:
    """Fetch the detail page of every entry in parallel and merge it in place.

    Replaces the former sequential per-entry loop (performance issue #21):
    with N entries the detail GETs now run on a bounded thread pool, so the
    wall time scales with ceil(N / max_workers) round trips instead of N
    serial ones.

    Behaviour is identical to the sequential version:

    * results are merged by entry index, so the entry order is preserved;
    * empty detail values (None, "", [], {}) never overwrite entry fields;
    * a failing detail page (RequestException/KeyError) only skips that entry.

    ``requests.Session`` is not thread-safe, so every pool thread uses its
    own Session with a copy of the parent's headers and cookies (the web
    login cookies). The per-thread sessions are closed after the run; the
    parent session itself is never shared with the pool nor closed here.
    """
    local = threading.local()
    created: list[requests.Session] = []
    created_lock = threading.Lock()

    def worker_session() -> requests.Session:
        existing = getattr(local, "session", None)
        if existing is not None:
            return existing
        try:
            child = requests.Session()
        except Exception:
            # tests may replace requests.Session with a factory returning a
            # shared fake session — fall back to sharing the parent then
            child = session
        try:
            child.headers.update(getattr(session, "headers", None) or {})
        except Exception:
            pass
        cookies = getattr(session, "cookies", None)
        if cookies is not None:
            try:
                child.cookies.update(cookies)
            except Exception:
                pass
        local.session = child
        with created_lock:
            created.append(child)
        return child

    def fetch(index: int, entry: dict) -> tuple[int, dict | None]:
        try:
            detail = fetch_exercise_detail(
                worker_session(), base_url, entry["url"]
            )
        except (requests.RequestException, KeyError):
            return index, None
        return index, detail

    workers = max(1, min(max_workers, len(entries)))
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="homework-detail"
    ) as pool:
        # pool.map yields the results in input (index) order
        results = list(pool.map(fetch, range(len(entries)), entries))

    try:
        for index, detail in results:
            if detail is None:
                continue
            entry = entries[index]
            for key, value in detail.items():
                if value not in (None, "", [], {}):
                    entry[key] = value
    finally:
        for child in created:
            if child is not session:
                try:
                    child.close()
                except Exception:
                    pass


def get_homework(
    session: requests.Session,
    base_url: str,
    *,
    status: str = "all",
    search: str | None = None,
    tag: str | None = None,
    include_details: bool = False,
    limit: int = DEFAULT_HOMEWORK_LIMIT,
) -> list[dict]:
    """Return homework entries, newest due date first.

    Each entry: {"id", "title", "status", "url", "due_date", "state",
    "feedback", "tags"} plus, when include_details=True, the merged detail
    fields "start_date", "created_by", "description", "task_state",
    "attachments", "feedback_files" and "submission". The detail pages are
    fetched in parallel (bounded thread pool, DETAIL_FETCH_MAX_WORKERS);
    entry order and merge logic are unchanged.

    ``status`` is "current", "past" or "all". ``tag`` filters server-side by
    tag name (resolved to the tag id via the list page's filter select);
    an unknown tag raises ValueError.
    """
    if status not in STATUS_LABELS:
        raise ValueError(f"Unbekannter status: {status!r}")
    statuses = ["current", "past"] if status == "all" else [status]

    tag_id: str | None = None
    if tag is not None:
        _, options = fetch_exercise_list(
            session, base_url, EXERCISE_LIST_PATHS[statuses[0]], search=search
        )
        matches = [
            tag_option_id
            for name, tag_option_id in options.items()
            if name.casefold() == tag.casefold()
        ]
        if not matches:
            available = ", ".join(sorted(options)) or "keine"
            raise ValueError(f"Unbekannter Tag: {tag}. Verfügbar: {available}")
        tag_id = matches[0]

    entries: list[dict] = []
    for list_status in statuses:
        list_entries, _ = fetch_exercise_list(
            session,
            base_url,
            EXERCISE_LIST_PATHS[list_status],
            search=search,
            tag_id=tag_id,
        )
        for entry in list_entries:
            entry["status"] = list_status
            entries.append(entry)

    entries.sort(key=lambda entry: entry.get("due_date") or "", reverse=True)
    entries = entries[: max(1, limit)]

    if include_details and entries:
        _merge_details_parallel(session, base_url, entries)
    return entries
