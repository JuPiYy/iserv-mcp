"""Shared HTTP layer for all iServ upstream requests.

Robustness measures (GitHub issue #24):

* Separate connect/read timeouts (tuple) instead of one large scalar timeout.
  Defaults: connect 5 s, read 15 s (previously 20-60 s scalar everywhere).
* 1-2 retries with exponential backoff on *transient* failures only:
  5xx responses, ``requests.ConnectionError`` and ``requests.Timeout``.
  4xx responses are never retried; the caller's ``raise_for_status()``
  keeps producing the exact same error behaviour as before.
* A hard per-request deadline (``MAX_REQUEST_SECONDS``, default 30 s) shared
  across all attempts: a hanging upstream request therefore fails with a
  ``requests`` exception (mapped to ``upstream_error`` by the MCP server)
  after a *defined* maximum time instead of blocking for minutes. The
  per-attempt timeout is shrunk to the remaining deadline.
* ``run_parallel`` executes independent requests (member fetches, reply
  events, exercise detail pages, per-room message fetches) on a bounded
  thread pool.

All knobs are environment-configurable and read from module globals at call
time, so tests can monkeypatch them:

* ``ISERV_CONNECT_TIMEOUT``    (default 5.0)
* ``ISERV_READ_TIMEOUT``       (default 15.0)
* ``ISERV_RETRY_ATTEMPTS``     (default 3 = 1 initial + 2 retries)
* ``ISERV_RETRY_BACKOFF_BASE`` (default 0.5 s; delays: 0.5, 1.0, ...)
* ``ISERV_MAX_REQUEST_SECONDS`` (default 30.0; hard deadline per request)
* ``ISERV_MAX_WORKERS``        (default 4; bound of the thread pool)
"""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable, Sequence

import requests


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


# --- configuration (module globals, read at call time) ---------------------

CONNECT_TIMEOUT = _env_float("ISERV_CONNECT_TIMEOUT", 5.0)
READ_TIMEOUT = _env_float("ISERV_READ_TIMEOUT", 15.0)
RETRY_ATTEMPTS = max(1, _env_int("ISERV_RETRY_ATTEMPTS", 3))
RETRY_BACKOFF_BASE = max(0.0, _env_float("ISERV_RETRY_BACKOFF_BASE", 0.5))
MAX_REQUEST_SECONDS = max(1.0, _env_float("ISERV_MAX_REQUEST_SECONDS", 30.0))
MAX_WORKERS = max(1, _env_int("ISERV_MAX_WORKERS", 4))

# Default timeout as (connect, read) tuple — requests accepts tuples.
DEFAULT_TIMEOUT: tuple[float, float] = (CONNECT_TIMEOUT, READ_TIMEOUT)

# Transient failures worth retrying: 5xx plus connection/timeout errors.
# 4xx is deliberately NOT retried (real client/auth errors stay errors).
RETRYABLE_STATUS_CODES = frozenset(range(500, 600))
RETRYABLE_EXCEPTIONS = (requests.ConnectionError, requests.Timeout)

# Injectable for tests.
_sleep: Callable[[float], None] = time.sleep
_now: Callable[[], float] = time.monotonic


def _shrink_timeout(timeout: Any, remaining: float) -> Any:
    """Shrink a (connect, read) tuple or scalar timeout to ``remaining``."""
    if remaining <= 0:
        remaining = 0.001
    if isinstance(timeout, (tuple, list)):
        return tuple(max(0.001, min(float(part), remaining)) for part in timeout)
    return max(0.001, min(float(timeout), remaining))


def _send(session: requests.Session, method: str, url: str, **kwargs: Any) -> Any:
    """Dispatch via session.get/session.post (fake sessions in the test
    suite only implement those two methods). Method names are case-insensitive
    because callers like the _ReauthSession proxy pass lowercase verbs."""
    method = method.upper()
    if method == "GET":
        return session.get(url, **kwargs)
    if method == "POST":
        return session.post(url, **kwargs)
    return session.request(method, url, **kwargs)


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    timeout: Any = None,
    attempts: int | None = None,
    backoff: float | None = None,
    max_seconds: float | None = None,
    **kwargs: Any,
) -> Any:
    """Perform one logical HTTP request with transient-failure retries.

    Retries happen only for 5xx responses, ConnectionError and Timeout —
    never for 4xx. Every attempt uses the (connect, read) timeout shrunk to
    the remaining per-request deadline, so the total blocking time of one
    logical request is bounded by roughly ``max_seconds`` plus the backoff
    sleeps. After the last attempt the final response (possibly 5xx) is
    returned and the caller's ``raise_for_status()`` produces the usual
    error; if the last attempt failed with a connection/timeout error, that
    exception is re-raised.
    """
    if timeout is None:
        timeout = (CONNECT_TIMEOUT, READ_TIMEOUT)
    attempts = RETRY_ATTEMPTS if attempts is None else max(1, attempts)
    backoff = RETRY_BACKOFF_BASE if backoff is None else max(0.0, backoff)
    max_seconds = MAX_REQUEST_SECONDS if max_seconds is None else max(0.1, max_seconds)

    deadline = _now() + max_seconds
    delay = backoff
    last_exc: BaseException | None = None
    response: Any = None

    for attempt in range(1, attempts + 1):
        remaining = deadline - _now()
        if attempt > 1 and remaining <= 0:
            break
        attempt_timeout = _shrink_timeout(timeout, remaining)
        try:
            response = _send(session, method, url, timeout=attempt_timeout, **kwargs)
        except RETRYABLE_EXCEPTIONS as error:
            last_exc = error
            if attempt < attempts:
                _sleep(min(delay, max(0.0, deadline - _now())))
                delay *= 2
            continue
        status = getattr(response, "status_code", None)
        if (
            status is not None
            and status in RETRYABLE_STATUS_CODES
            and attempt < attempts
        ):
            _sleep(min(delay, max(0.0, deadline - _now())))
            delay *= 2
            continue
        return response

    if last_exc is not None:
        raise last_exc
    return response


def get(session: requests.Session, url: str, **kwargs: Any) -> Any:
    return request_with_retry(session, "GET", url, **kwargs)


def post(session: requests.Session, url: str, **kwargs: Any) -> Any:
    return request_with_retry(session, "POST", url, **kwargs)


def run_parallel(
    func: Callable[[Any], Any],
    items: Iterable[Any],
    *,
    max_workers: int | None = None,
) -> list[Any]:
    """Run ``func`` over ``items`` on a bounded thread pool.

    ``ThreadPoolExecutor.map`` preserves the input order in the result list
    and re-raises the first exception when the results are consumed.
    """
    materialized: Sequence[Any] = list(items)
    if not materialized:
        return []
    workers = MAX_WORKERS if max_workers is None else max_workers
    workers = max(1, min(workers, len(materialized)))
    if workers == 1:
        return [func(item) for item in materialized]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(func, materialized))
