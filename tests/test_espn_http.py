import pytest
import requests

from ingest import espn_http
from ingest.espn_http import EspnBudgetError, EspnClient, EspnError


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = {"ok": True} if body is None else body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeSession:
    def __init__(self, script):
        self.script = list(script)
        self.requests = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.requests.append({"url": url, "headers": headers, "params": params, "timeout": timeout})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class Clock:
    def __init__(self):
        self.t = 100.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


def make(script, **kwargs):
    clock = Clock()
    session = FakeSession(script)
    return EspnClient(session=session, sleep=clock.sleep, clock=clock.now, **kwargs), session, clock


def test_sends_no_key_asks_for_gzip_and_counts():
    client, session, clock = make([FakeResponse(200, {"events": []})])
    assert client.get("/apis/x/scoreboard", {"dates": "20261128"}) == {"events": []}
    req = session.requests[0]
    assert req["url"] == "https://site.api.espn.com/apis/x/scoreboard" and req["params"] == {"dates": "20261128"}
    assert req["headers"] == {"Accept": "application/json", "Accept-Encoding": "gzip"}  # no key, no identity
    assert req["timeout"] == (10, 60)
    assert client.calls == 1 and client.quota_remaining is None and not client.quota_header_missing
    assert clock.sleeps == []  # nothing to wait for before the first request


def test_requests_are_at_least_half_a_second_apart():
    client, _, clock = make([FakeResponse(), FakeResponse(), FakeResponse()])
    client.get("/a")
    client.get("/b")  # immediately after: waits the whole interval
    clock.t += 0.2
    client.get("/c")  # 0.2 s later: waits the rest
    assert clock.sleeps == [pytest.approx(0.5), pytest.approx(0.3)]
    assert espn_http.MIN_INTERVAL == 0.5


def test_a_slow_caller_is_not_delayed():
    client, _, clock = make([FakeResponse(), FakeResponse()])
    client.get("/a")
    clock.t += 2
    client.get("/b")
    assert clock.sleeps == []


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_a_non_200_fails_at_once_and_loudly(status):
    client, session, _ = make([FakeResponse(status)])
    with pytest.raises(EspnError, match=f"HTTP {status}, expected 200"):
        client.get("/apis/x/scoreboard", {"dates": "20261128"})
    assert client.calls == 1 and len(session.requests) == 1


def test_a_redirect_or_other_success_code_is_not_accepted():
    client, _, _ = make([FakeResponse(204)])
    with pytest.raises(EspnError, match="HTTP 204"):
        client.get("/a")


def test_transient_statuses_are_retried_with_backoff_then_fail():
    client, _, clock = make([FakeResponse(503), FakeResponse(200, {"n": 1})])
    assert client.get("/a") == {"n": 1} and client.calls == 2 and clock.sleeps[0] == 2.0
    client, _, _ = make([FakeResponse(500)] * 4)
    with pytest.raises(EspnError, match="HTTP 500"):
        client.get("/a")
    assert client.calls == 4  # the first attempt and three retries, all counted


def test_connection_errors_are_retried_then_raised_as_espn_errors():
    client, _, _ = make([requests.ConnectionError("down"), FakeResponse(200, [1])])
    assert client.get("/a") == [1] and client.calls == 2
    client, _, _ = make([requests.Timeout("slow")] * 4)
    with pytest.raises(EspnError, match="failed after 4 attempts: Timeout"):
        client.get("/a")


def test_a_body_that_is_not_json_is_an_error():
    client, _, _ = make([FakeResponse(200, ValueError("<html>"))])
    with pytest.raises(EspnError, match="not JSON"):
        client.get("/a")


def test_the_request_budget_is_a_hard_ceiling():
    client, session, _ = make([FakeResponse(), FakeResponse(), FakeResponse()], max_requests=2)
    client.get("/a")
    client.get("/b")
    with pytest.raises(EspnBudgetError, match="budget of 2 spent"):
        client.get("/c")
    assert client.calls == 2 and len(session.requests) == 2  # the third request was never sent


def test_retries_count_against_the_budget():
    client, session, _ = make([FakeResponse(503), FakeResponse(503), FakeResponse()], max_requests=2)
    with pytest.raises(EspnBudgetError):
        client.get("/a")
    assert len(session.requests) == 2


def test_budget_from_env(monkeypatch):
    assert EspnClient(session=FakeSession([])).max_requests == espn_http.DEFAULT_MAX_REQUESTS == 400
    monkeypatch.setenv("ESPN_MAX_REQUESTS", "25")
    assert EspnClient(session=FakeSession([])).max_requests == 25
    for bad in ("0", "-1", "many"):
        monkeypatch.setenv("ESPN_MAX_REQUESTS", bad)
        with pytest.raises(ValueError, match="ESPN_MAX_REQUESTS"):
            EspnClient(session=FakeSession([]))
