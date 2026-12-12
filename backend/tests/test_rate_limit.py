import pytest
from fastapi.testclient import TestClient

import main
from rate_limit import SearchRateLimiter
from tests.test_api import parse_sse, pipeline  # noqa: F401 (fixture)

LIMIT_MESSAGE = "You've used your 3 demo searches this hour. Try again later or run it yourself with your own keys."


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def client(monkeypatch, clock, pipeline):  # noqa: F811
    monkeypatch.setattr(main, "search_limiter", SearchRateLimiter(limit=3, clock=clock))
    return TestClient(main.app)


def search(client, visitor="visitor-a", session="session-1", depth="deep"):
    body = {"query": "AI chips", "depth_mode": depth, "session_id": session}
    if visitor is not None:
        body["visitor_id"] = visitor
    return client.post("/research", json=body)


def assert_search_ran(response):
    assert response.status_code == 200
    assert [e for e, _ in parse_sse(response.text)][-1] == "done"


def test_third_search_works_fourth_is_refused(client):
    for depth in ("quick", "standard", "deep"):  # any depth counts as one search
        assert_search_ran(search(client, depth=depth))

    refused = search(client, depth="quick")

    assert refused.status_code == 429
    assert refused.json()["detail"] == LIMIT_MESSAGE
    assert refused.json()["limit"] == 3
    assert 0 < int(refused.headers["Retry-After"]) <= 3600


def test_other_visitor_is_not_affected(client):
    for _ in range(3):
        assert_search_ran(search(client, visitor="visitor-a"))
    assert search(client, visitor="visitor-a").status_code == 429

    assert_search_ran(search(client, visitor="visitor-b"))


def test_new_session_does_not_reset_the_limit(client):
    # The Clear button gives a new session_id but keeps the visitor ID.
    for i in range(3):
        assert_search_ran(search(client, session=f"session-{i}"))

    assert search(client, session="session-new").status_code == 429


def test_falls_back_to_session_id_without_visitor_id(client):
    for _ in range(3):
        assert_search_ran(search(client, visitor=None, session="old-client"))

    assert search(client, visitor=None, session="old-client").status_code == 429
    assert_search_ran(search(client, visitor=None, session="other-client"))


def test_window_resets_after_an_hour(client, clock):
    for _ in range(3):
        assert_search_ran(search(client))
        clock.now += 600  # searches at t=0, 10 and 20 minutes

    clock.now = 1000.0 + 3599
    assert search(client).status_code == 429

    clock.now = 1000.0 + 3600  # first search leaves the window
    assert_search_ran(search(client))
    assert search(client).status_code == 429  # 2nd and 3rd still count

    clock.now = 1000.0 + 1200 + 3600  # all three original searches expired
    assert_search_ran(search(client))


def test_search_that_fails_server_side_is_given_back(client, pipeline, monkeypatch):  # noqa: F811
    async def busy_subtask(subtask, depth_mode):
        raise main.SearchFailed("MCP web_search returned HTTP 429", 429)

    with monkeypatch.context() as m:
        m.setattr(main, "run_subtask", busy_subtask)
        for _ in range(5):
            events = parse_sse(search(client).text)
            assert events[-1][1]["code"] == "search_busy"

    for _ in range(3):  # the failed searches didn't use up the quota
        assert_search_ran(search(client))
    assert search(client).status_code == 429


def test_refused_search_does_not_use_up_quota(clock):
    limiter = SearchRateLimiter(limit=3, clock=clock)
    for _ in range(3):
        assert limiter.check("v") == (True, 0)
    for _ in range(5):
        assert limiter.check("v")[0] is False

    clock.now += 3600
    assert limiter.check("v") == (True, 0)


def test_retry_after_counts_down_to_oldest_search(clock):
    limiter = SearchRateLimiter(limit=3, clock=clock)
    for _ in range(3):
        limiter.check("v")
    clock.now += 1000

    assert limiter.check("v") == (False, 2600)


def test_limit_zero_means_unlimited(clock):
    limiter = SearchRateLimiter(limit=0, clock=clock)
    assert all(limiter.check("v") == (True, 0) for _ in range(50))


def test_limit_is_off_by_default():
    # Self-hosted copies are unlimited unless DEMO_SEARCH_LIMIT is set.
    assert main.search_limiter.enabled is False
