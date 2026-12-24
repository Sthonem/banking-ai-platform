import httpx
import pytest
from fastapi.testclient import TestClient

from banking_common.security import create_access_token, decode_token


class Upstream:
    """Answers each request with the next scripted outcome: a status code, or an exception to raise."""

    def __init__(self, *outcomes: int | Exception) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        outcome = self.outcomes[min(len(self.requests), len(self.outcomes)) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(outcome, json={"status": outcome})


class FakeRedis:
    async def incr(self, key: str) -> int:
        return 1

    async def expire(self, key: str, seconds: int) -> None:
        pass


@pytest.fixture
def send(gateway, monkeypatch):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(gateway, "redis_client", FakeRedis())
    auth = {"authorization": f"Bearer {create_access_token('user-1')}"}

    def _send(method: str, upstream: Upstream, headers: dict[str, str] = auth) -> httpx.Response:
        monkeypatch.setattr(
            gateway.httpx,
            "AsyncClient",
            lambda **kwargs: real_client(transport=httpx.MockTransport(upstream), **kwargs),
        )
        return TestClient(gateway.app).request(method, "/transactions", headers=headers)

    return _send


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize("failure", [500, 503, httpx.ReadTimeout("no answer"), httpx.RemoteProtocolError("dropped")])
def test_post_that_may_have_been_committed_is_not_sent_again(send, method, failure):
    upstream = Upstream(failure, 201)

    assert send(method, upstream).status_code == 502
    assert len(upstream.requests) == 1


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize("failure", [httpx.ConnectError("refused"), httpx.ConnectTimeout("no route")])
def test_post_is_sent_again_when_the_connection_never_opened(send, method, failure):
    upstream = Upstream(failure, 201)

    assert send(method, upstream).status_code == 201
    assert len(upstream.requests) == 2


def test_get_is_retried_through_server_errors(send):
    upstream = Upstream(503, httpx.ReadTimeout("no answer"), 200)

    assert send("GET", upstream).status_code == 200
    assert len(upstream.requests) == 3


def test_get_gives_up_after_three_attempts(send):
    upstream = Upstream(503)

    assert send("GET", upstream).status_code == 502
    assert len(upstream.requests) == 3


def test_the_services_get_the_token_to_see_whose_data_it_may_touch(send):
    upstream = Upstream(200)
    send("GET", upstream)

    token = upstream.requests[0].headers["authorization"].removeprefix("Bearer ")
    assert decode_token(token)["sub"] == "user-1"


def test_client_errors_pass_through_unchanged(send):
    upstream = Upstream(422)

    assert send("POST", upstream).status_code == 422
    assert len(upstream.requests) == 1


@pytest.mark.parametrize("headers", [{}, {"authorization": "Bearer not-a-token"}])
def test_requests_without_a_valid_token_never_reach_the_upstream(send, headers):
    upstream = Upstream(200)

    assert send("GET", upstream, headers=headers).status_code == 401
    assert upstream.requests == []
