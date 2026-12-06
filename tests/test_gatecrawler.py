import json

import httpx
import pytest

from ideascout import gatecrawler
from ideascout.gatecrawler import (
    GateCrawlerClient,
    GateCrawlerError,
    NeedLoginError,
    RateLimitedError,
)


@pytest.fixture
def mock_client(monkeypatch):
    delays = []
    monkeypatch.setattr(gatecrawler.time, "sleep", delays.append)

    def create(handler):
        crawler = GateCrawlerClient("http://test.local")
        crawler.close()
        crawler._client = httpx.Client(
            base_url="http://test.local",
            transport=httpx.MockTransport(handler),
        )
        return crawler, delays

    return create


def test_success_payload_and_poll_backoff(mock_client):
    states = iter(["queued"] * 15 + ["running", "success"])
    result = [{"platform": "xhs", "id": "1"}]

    def handle(request):
        if request.method == "POST":
            assert request.url.path == "/api/v1/scrape"
            assert json.loads(request.content) == {
                "platform": "xhs",
                "task": "search",
                "params": {
                    "keyword": "太难用了",
                    "count": 20,
                    "page": 1,
                    "max_comments": 10,
                    "get_comments": True,
                },
                "options": {"auth": "auto"},
            }
            return httpx.Response(202, json={"job_id": "job1"})
        assert request.url.path == "/api/v1/jobs/job1"
        return httpx.Response(200, json={"status": next(states), "result": result})

    client, delays = mock_client(handle)
    assert client.scrape("xhs", "太难用了", 20) == result
    assert client.last_job_id == "job1"
    assert delays == [*range(3, 30, 2), 30, 30, 30]


@pytest.mark.parametrize(
    ("state", "kind", "message"),
    [
        ("need_login", NeedLoginError, "dy"),
        ("failed", GateCrawlerError, "浏览器断开"),
    ],
)
def test_terminal_errors(mock_client, state, kind, message):
    def handle(request):
        if request.method == "POST":
            return httpx.Response(202, json={"job_id": "x"})
        return httpx.Response(200, json={"status": state, "error": "浏览器断开"})

    client, delays = mock_client(handle)
    with pytest.raises(kind, match=message) as exc:
        client.scrape("dy", "词", 30)
    if state == "need_login":
        assert exc.value.platform == "dy"
    assert delays == [3]


def test_429_reads_blocked_until(mock_client):
    def handle(request):
        if request.method == "POST":
            return httpx.Response(429)
        assert request.url.path == "/api/v1/platforms"
        return httpx.Response(
            200, json={"platforms": {"dy": {"blocked_until": "2026-12-06"}}}
        )

    client, delays = mock_client(handle)
    with pytest.raises(RateLimitedError) as exc:
        client.scrape("dy", "词", 30)
    assert exc.value.blocked_until == "2026-12-06"
    assert not delays


def test_422_does_not_retry(mock_client):
    client, delays = mock_client(lambda _: httpx.Response(422))
    with pytest.raises(GateCrawlerError, match="422"):
        client.scrape("dy", "词", 30)
    assert not delays


def test_network_retry_and_health(mock_client):
    attempts = []

    def handle(request):
        attempts.append(request.url.path)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("模拟")
        if len(attempts) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"status": "ok"})

    client, delays = mock_client(handle)
    assert client.health() == {"status": "ok"}
    assert attempts == ["/healthz"] * 3
    assert delays == [2, 4]


def test_poll_deadline(mock_client, monkeypatch):
    def handle(request):
        if request.method == "POST":
            return httpx.Response(202, json={"job_id": "x"})
        return httpx.Response(200, json={"status": "running"})

    client, delays = mock_client(handle)
    monkeypatch.setattr(gatecrawler.time, "monotonic", lambda: sum(delays))
    with pytest.raises(GateCrawlerError, match="20 分钟"):
        client.scrape("dy", "词", 30)
    assert 1170 <= sum(delays) < 1200
