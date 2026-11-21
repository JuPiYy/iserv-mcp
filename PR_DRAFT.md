# PR Draft

**Title:** `feat: add read-only homework tool for the iServ exercise module`

**Base:** `main` ← **Compare:** `feature/homework-tool`

## Summary

Adds a new read-only MCP tool **`homework`** that fetches homework
(Hausaufgaben) from the iServ exercise module (`/iserv/exercise`), plus a
detailed, HAR-derived API documentation of the iServ web auth handshake and
the exercise endpoints.

## What's inside

- `docs/iserv-web-api.md` — detailed API documentation reconstructed from a
  browser recording (HAR): the 4-step login handshake
  (`/iserv/auth/login` → `/iserv/auth/auth` → meta-refresh →
  `/iserv/app/authentication/redirect` → session cookies
  `IServSession`/`IServSAT`/`IServSATId`) and the exercise endpoints
  (`/iserv/exercise`, `/iserv/exercise/past/exercise`, `.../show/{id}`,
  CSV export, `filter[search]`/`filter[tag][]`, attachment URLs
  `/iserv/fs/.../exercise-dl/...`), including the exact HTML/DOM markers
  used for parsing.
- `iserv_homework.py` — new client module (stdlib-only HTML parsing, no new
  dependencies): list/detail parsing, server-side filters, tag-name→id
  resolution, sorting by due date, optional detail merge.
- `iserv_mcp_server.py` — new `web_authenticated_session()` (web login only,
  no Matrix token needed) and the tool:

  ```
  homework(status="all"|"current"|"past", search=None, tag=None,
           include_details=False, limit=100)
  ```

  Returns a flat list `{id, title, status, url, due_date (ISO-8601 UTC, Z),
  state, feedback, tags}`, newest due date first; with
  `include_details=true` additionally `start_date`, `created_by`,
  `description`, `task_state`, `attachments`, `feedback_files`,
  `submission`. Follows the existing conventions: English tool docstring,
  German structured errors `{"error": {"code", "message"}}`, no credentials
  or cookies in tool results. New error codes: `invalid_status`,
  `invalid_search`, `invalid_tag`, `invalid_include_details`,
  `invalid_limit`.

- Tests: 21 new tests in `test_iserv_mcp_server.py` (parser unit tests,
  parameter/error mapping, credential-leak checks, and an end-to-end test
  that runs the real MCP server as a local subprocess against a mock iServ
  and calls `homework` over MCP/HTTP).
- `analysis/` — reproducible HAR extraction (redacted), a mock iServ server
  with synthetic fixtures, a documentation validator
  (`validate_api_docs.py`, 41 checks) and a simulated-MCP-requests script
  (`simulate_mcp_requests.py`, 21 plausibility checks).
- `README.md` / `API_DOCUMENTATION.md` updated with the new tool.

## Validation

- `python -m pytest test_iserv_mcp_server.py` → 83 passed
- `python analysis/validate_api_docs.py` → 41/41 checks passed
- `python analysis/simulate_mcp_requests.py` → 21/21 plausibility checks
  passed (real MCP server subprocess + mock iServ, MCP-over-HTTP)

## Notes

- Read-only: no write operations on iServ (submission endpoints are not
  touched).
- The tool name is exactly `homework` (no `iserv_` prefix), matching the
  recent rename convention.
- No files outside the repository were modified; the raw HAR pages with
  personal content were analyzed locally but are not committed (the
  committed flow overview is redacted).
