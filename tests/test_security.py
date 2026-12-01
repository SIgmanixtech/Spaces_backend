"""Request limits, private API documentation, browser protections and allowed addresses
(security review of 1 Dec 2026). No database needed."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

import app.main as main
from app.core import rate_limit
from app.core.config import Settings, get_settings
from app.core.errors import TooManyRequestsError, UnauthorizedError
from app.core.rate_limit import Limit, RateLimiter, client_address
from app.services.auth import get_auth_gateway

SITE = "https://admin.example.com"
LOCAL = "http://localhost:8080"


def settings(**over: object) -> Settings:
    return get_settings().model_copy(update=over)


def build(monkeypatch: pytest.MonkeyPatch, **over: object) -> TestClient:
    made = settings(cors_allowed_origins=[SITE, LOCAL, "http://127.0.0.1:5173"], **over)
    monkeypatch.setattr(main, "get_settings", lambda: made)
    return TestClient(main.create_app())


# --- documentation, headers and allowed addresses -----------------------------------------


def test_production_hides_the_documentation(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = ("/docs", "/redoc", "/api/v1/openapi.json")
    live = build(monkeypatch, app_env="production")
    assert [live.get(p).status_code for p in pages] == [404, 404, 404]
    assert live.get("/api/v1/health").status_code == 200
    local = build(monkeypatch, app_env="development")
    assert [local.get(p).status_code for p in pages] == [200, 200, 200]


def test_every_answer_has_the_protections(monkeypatch: pytest.MonkeyPatch) -> None:
    live = build(monkeypatch, app_env="production")
    for path, status in (
        ("/api/v1/health", 200),
        ("/nothing", 404),
        ("/admin/api/v1/tenants", 401),
    ):
        answer = live.get(path)
        assert answer.status_code == status
        assert answer.headers["X-Content-Type-Options"] == "nosniff"
        assert answer.headers["X-Frame-Options"] == "DENY"
        assert "default-src 'none'" in answer.headers["Content-Security-Policy"]
        assert answer.headers["Strict-Transport-Security"].startswith("max-age=")
    local = build(monkeypatch, app_env="development").get("/docs")
    assert local.headers["X-Frame-Options"] == "DENY"
    assert "Content-Security-Policy" not in local.headers  # its scripts must load
    assert "Strict-Transport-Security" not in local.headers


def test_production_ignores_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    def allowed(client: TestClient, origin: str) -> str | None:
        answer = client.get("/api/v1/health", headers={"Origin": origin})
        return answer.headers.get("access-control-allow-origin")

    live = build(monkeypatch, app_env="production")
    assert allowed(live, SITE) == SITE
    assert allowed(live, LOCAL) is None
    assert allowed(live, "http://127.0.0.1:5173") is None
    staging = build(monkeypatch, app_env="production", cors_allow_localhost=True)
    assert allowed(staging, LOCAL) == LOCAL
    assert allowed(build(monkeypatch, app_env="development"), LOCAL) == LOCAL


# --- the limiter ---------------------------------------------------------------------------


def test_the_window_slides_and_refusals_are_not_counted() -> None:
    now = [0.0]
    limiter = RateLimiter(clock=lambda: now[0])
    limit = Limit("t", 2, 60)
    limiter.check((limit, "a"))
    now[0] = 30
    limiter.check((limit, "a"))
    for _ in range(5):
        with pytest.raises(TooManyRequestsError) as refused:
            limiter.check((limit, "a"))
        assert refused.value.retry_after == 30
    limiter.check((limit, "b"))  # someone else
    now[0] = 61  # the first one is over a minute old
    limiter.check((limit, "a"))
    with pytest.raises(TooManyRequestsError):
        limiter.check((limit, "a"))


def test_a_request_refused_by_one_limit_is_not_counted_by_another() -> None:
    limiter = RateLimiter(clock=lambda: 0.0)
    narrow, wide = Limit("narrow", 1, 60), Limit("wide", 2, 60)
    limiter.check((narrow, "x"), (wide, "here"))
    for _ in range(5):
        with pytest.raises(TooManyRequestsError):
            limiter.check((narrow, "x"), (wide, "here"))
    limiter.check((narrow, "y"), (wide, "here"))


def test_memory_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rate_limit, "MAX_KEYS", 10)
    now = [0.0]
    limiter = RateLimiter(clock=lambda: now[0])
    narrow, wide = Limit("narrow", 1, 5), Limit("wide", 1, 100)
    limiter.check((narrow, "x"))
    limiter.check((wide, "w"))
    now[0] = 10  # x is too old and emptied, but the request is refused by the other limit
    with pytest.raises(TooManyRequestsError):
        limiter.check((narrow, "x"), (wide, "w"))
    for n in range(50):
        limiter.check((wide, str(n)))
    assert len(limiter._hits) <= 10
    with pytest.raises(TooManyRequestsError):  # the newest is still remembered
        limiter.check((wide, "49"))
    assert not any(who == "49" for _, who in limiter._hits)  # only hashes are kept


def request_from(peer: str, **headers: str) -> Request:
    raw = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "headers": raw, "client": (peer, 1)})


def test_the_caller_cannot_choose_their_address() -> None:
    faked = request_from("10.0.0.1", x_forwarded_for="1.2.3.4")
    assert client_address(faked, behind_proxy=True) == "10.0.0.1"
    railway = request_from("10.0.0.1", x_real_ip="203.0.113.7", x_forwarded_for="1.2.3.4")
    assert client_address(railway, behind_proxy=True) == "203.0.113.7"
    assert client_address(railway, behind_proxy=False) == "10.0.0.1"
    junk = request_from("10.0.0.1", x_real_ip="not an address")
    assert client_address(junk, behind_proxy=True) == "10.0.0.1"
    homes = [
        client_address(request_from("10.0.0.1", x_real_ip=ip), behind_proxy=True)
        for ip in ("2001:db8:1:2::1", "2001:db8:1:2:ffff::9", "2001:db8:1:3::1")
    ]
    assert homes[0] == homes[1] != homes[2]
    mapped = request_from("10.0.0.1", x_real_ip="::ffff:203.0.113.7")
    assert client_address(mapped, behind_proxy=True) == "203.0.113.7"


# --- the limits on real routes --------------------------------------------------------------


class Gateway:
    def __init__(self) -> None:
        self.calls = 0

    def sign_in(self, email: str, password: str) -> None:
        self.calls += 1
        raise UnauthorizedError("Wrong email or password.")

    def verify_otp(self, email: str, code: str) -> None:
        self.calls += 1
        raise UnauthorizedError("Wrong code.")

    def recover(self, email: str) -> None:
        self.calls += 1

    send_otp = send_phone_otp = recover


@pytest.fixture
def gateway(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Iterator[Gateway]:
    made = settings(rate_limits_enabled=True, app_env="production")
    monkeypatch.setattr(rate_limit, "get_settings", lambda: made)
    rate_limit.limiter.clear()
    fake = Gateway()
    main.app.dependency_overrides[get_auth_gateway] = lambda: fake
    yield fake
    main.app.dependency_overrides.pop(get_auth_gateway, None)
    rate_limit.limiter.clear()


def send(client: TestClient, path: str, body: dict, ip: str = "203.0.113.7") -> object:
    return client.post(path, json=body, headers={"X-Real-IP": ip})


def test_password_guessing_is_stopped_before_it_reaches_supabase(
    client: TestClient, gateway: Gateway
) -> None:
    # The old and new paths, and capitals in the email, share one count.
    paths = ("/admin/api/v1/auth/login", "/client/api/v1/auth/login", "/api/v1/auth/login")
    body = {"email": "admin@example.com", "password": "wrong"}
    for n in range(10):
        email = body["email"].upper() if n % 2 else body["email"]
        assert send(client, paths[n % 3], {**body, "email": email}).status_code == 401
    refused = send(client, paths[0], body)
    assert refused.status_code == 429
    assert refused.json()["code"] == "too_many_requests"
    assert 0 < int(refused.headers["Retry-After"]) <= 900
    assert gateway.calls == 10
    # Others are not blocked: another account here, or this account from elsewhere.
    assert send(client, paths[0], {**body, "email": "b@example.com"}).status_code == 401
    assert send(client, paths[0], body, ip="198.51.100.9").status_code == 401


def test_trying_many_accounts_from_one_address_is_stopped(
    client: TestClient, gateway: Gateway
) -> None:
    for n in range(100):
        body = {"email": f"user{n}@example.com", "code": "123456"}
        assert send(client, "/client/api/v1/otp/verify", body).status_code == 401
    body = {"email": "one-more@example.com", "code": "123456"}
    assert send(client, "/client/api/v1/otp/verify", body).status_code == 429
    assert gateway.calls == 100


@pytest.mark.parametrize(
    ("path", "bodies"),
    [
        ("password-recovery", [{"email": "a@example.com"}]),
        ("otp/request", [{"email": "a@example.com"}]),
        # The same number written in two ways is one account.
        ("phone-otp/request", [{"phone": "98765 43210"}, {"phone": "+919876543210"}]),
    ],
)
def test_messages_are_limited(
    client: TestClient, gateway: Gateway, path: str, bodies: list[dict]
) -> None:
    url = f"/client/api/v1/{path}"
    answers = [send(client, url, bodies[n % len(bodies)]).status_code for n in range(6)]
    assert answers == [202] * 5 + [429]
    assert gateway.calls == 5


def test_public_pages_are_limited_but_health_is_not(client: TestClient, gateway: Gateway) -> None:
    url = "/client/api/v1/public/capabilities"
    headers = {"X-Real-IP": "203.0.113.7"}
    assert {client.get(url, headers=headers).status_code for _ in range(300)} == {200}
    assert client.get(url, headers=headers).status_code == 429
    assert client.get(url, headers={"X-Real-IP": "198.51.100.9"}).status_code == 200
    assert client.get("/api/v1/health", headers=headers).status_code == 200
