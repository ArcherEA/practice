import pytest
from starlette.requests import Request

from app.core.client_ip import get_client_ip


def make_request(headers: dict[str, str], client: tuple[str, int] | None) -> Request:
    scope = {
        "type": "http",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": client,
    }
    return Request(scope)


def test_outside_vercel_forwarded_headers_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VERCEL", raising=False)
    request = make_request({"X-Forwarded-For": "6.6.6.6"}, ("10.0.0.5", 1234))
    assert get_client_ip(request) == "10.0.0.5"
    assert get_client_ip(make_request({}, None)) is None


def test_on_vercel_the_edge_headers_are_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL", "1")
    client = ("10.0.0.5", 1)
    both = {"x-vercel-forwarded-for": "1.1.1.1", "x-real-ip": "2.2.2.2"}
    assert get_client_ip(make_request(both, client)) == "1.1.1.1"
    assert get_client_ip(make_request({"x-real-ip": "2.2.2.2"}, client)) == "2.2.2.2"
    chain = {"x-forwarded-for": "3.3.3.3, 10.1.1.1"}
    assert get_client_ip(make_request(chain, client)) == "3.3.3.3"
    assert get_client_ip(make_request({}, client)) == "10.0.0.5"
    assert get_client_ip(make_request({"x-real-ip": " "}, None)) is None
