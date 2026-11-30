"""Paced, retrying GET helper for ESPN's public site API (no key), with a request budget.

ESPN's scoreboard feed is undocumented and unofficial: there is no contract, no quota header
and no support. This client is therefore deliberately polite and deliberately strict:

* requests are sequential and at least `min_interval` (0.5 s) apart, gzip-compressed;
* `calls` counts every HTTP request sent, retries included, like `CbbdClient`;
* a request BUDGET (`max_requests`; env `ESPN_MAX_REQUESTS`, default 400) is a hard ceiling per
  client: a full season is about 130 requests, a weekly run about 12, so a loop that asks for
  more than the ceiling is a bug and raises `EspnBudgetError` before the request is sent;
* connection errors, timeouts and 429/500/502/503/504 are retried a few times with backoff;
  any other status, or a body that is not JSON, raises `EspnError` naming the status and path.
  Nothing is ever returned for a failed request, so a caller cannot ingest half a response.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable

import requests

BASE_URL = "https://site.api.espn.com"
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 60
RETRY_TOTAL = 3  # retries after the first attempt
RETRY_BACKOFF = 2.0  # sleeps 2, 4, 8 s before retries 1-3
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MIN_INTERVAL = 0.5  # seconds between two requests
MAX_REQUESTS_ENV = "ESPN_MAX_REQUESTS"
DEFAULT_MAX_REQUESTS = 400

log = logging.getLogger(__name__)


class EspnError(RuntimeError):
    """ESPN did not return a usable response (status, transport or body)."""


class EspnBudgetError(EspnError):
    """The run asked for more requests than its budget allows; no further request is sent."""


def max_requests_from_env() -> int:
    raw = os.environ.get(MAX_REQUESTS_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_REQUESTS
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError(f"{MAX_REQUESTS_ENV} must be a positive integer, got {raw!r}")
    return int(raw)


class EspnClient:
    """GET JSON from ESPN's site API. `calls` counts every HTTP request sent."""

    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        min_interval: float = MIN_INTERVAL,
        max_requests: int | None = None,
    ):
        self._headers = {"Accept": "application/json", "Accept-Encoding": "gzip"}
        self._base_url = base_url.rstrip("/")
        self._session = session or requests.Session()
        self._sleep, self._clock, self._min_interval = sleep, clock, min_interval
        self._last_request: float | None = None
        self.max_requests = max_requests_from_env() if max_requests is None else max_requests
        self.calls = 0
        # The ingest summary reads these from any source client; ESPN has no quota header.
        self.quota_remaining: int | None = None
        self.quota_floor = 0
        self.quota_header_missing = False

    def _pace(self) -> None:
        if self._last_request is not None:
            wait = self._min_interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET `path` and return the decoded JSON body, or raise `EspnError`."""
        url = f"{self._base_url}{path}"
        what = f"GET {path} {params or {}}"
        for attempt in range(RETRY_TOTAL + 1):
            if self.calls >= self.max_requests:
                raise EspnBudgetError(
                    f"ESPN request budget of {self.max_requests} spent ({MAX_REQUESTS_ENV}); not sending {what}"
                )
            self._pace()
            self.calls += 1
            last = attempt == RETRY_TOTAL
            try:
                response = self._session.get(url, headers=self._headers, params=params, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
            except (requests.ConnectionError, requests.Timeout) as exc:
                if last:
                    raise EspnError(f"{what} failed after {attempt + 1} attempts: {type(exc).__name__}: {exc}") from exc
                log.warning("%s failed (%s); retry %d/%d", what, type(exc).__name__, attempt + 1, RETRY_TOTAL)
            else:
                if response.status_code == 200:
                    try:
                        return response.json()
                    except ValueError as exc:
                        raise EspnError(f"{what} returned 200 with a body that is not JSON") from exc
                if response.status_code not in RETRY_STATUSES or last:
                    raise EspnError(f"{what} returned HTTP {response.status_code}, expected 200")
                log.warning("%s returned %d; retry %d/%d", what, response.status_code, attempt + 1, RETRY_TOTAL)
            self._sleep(RETRY_BACKOFF * 2**attempt)
        raise AssertionError("unreachable")  # pragma: no cover
