from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from rapidq.api.deps import get_client_ip
from rapidq.api.main import app
from rapidq.models import AuthRateLimitWindow
from rapidq.services import auth_limits
from rapidq.services.rate_limits import delete_old_windows
from tests.conftest import SentEmail

CREDENTIALS = {"email": "dev@example.com", "password": "s3cure-pass"}
WRONG = {**CREDENTIALS, "password": "wrong-pass"}


@pytest.fixture(autouse=True)
def small_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    # A day-long window makes it very unlikely that a test straddles two windows
    window = timedelta(days=1)
    for name, maximum in {
        "LOGIN_PER_IP": 3,
        "LOGIN_PER_ACCOUNT": 5,
        "REGISTER_PER_IP": 2,
        "EMAIL_PER_IP": 4,
        "EMAIL_PER_ACCOUNT": 2,
    }.items():
        monkeypatch.setattr(auth_limits, name, auth_limits.Limit(name, maximum, window))


def call_from(ip: str) -> None:
    # The client fixture clears dependency overrides after each test
    app.dependency_overrides[get_client_ip] = lambda: ip


def login(client: TestClient, body: dict[str, str]) -> int:
    return client.post("/v1/auth/login", json=body).status_code


def test_login_is_limited_per_ip_even_with_the_right_password(
    client: TestClient,
) -> None:
    client.post("/v1/auth/register", json=CREDENTIALS)
    call_from("203.0.113.1")
    assert [login(client, WRONG) for _ in range(3)] == [401] * 3
    blocked = client.post("/v1/auth/login", json=CREDENTIALS)
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0

    call_from("203.0.113.2")
    assert login(client, CREDENTIALS) == 200


def test_one_ip_cannot_lock_an_account_for_others(client: TestClient) -> None:
    client.post("/v1/auth/register", json=CREDENTIALS)
    call_from("203.0.113.1")
    for _ in range(20):
        login(client, WRONG)
    call_from("203.0.113.2")
    assert login(client, CREDENTIALS) == 200


def test_login_is_limited_per_account_across_ips(client: TestClient) -> None:
    for number in range(5):
        call_from(f"203.0.113.{number}")
        assert login(client, {**WRONG, "email": "DEV@example.com"}) == 401
    call_from("203.0.113.99")
    assert login(client, WRONG) == 429
    assert login(client, {**WRONG, "email": "other@example.com"}) == 401


def test_register_is_limited_per_ip(client: TestClient) -> None:
    def register(number: int) -> int:
        body = {**CREDENTIALS, "email": f"user{number}@example.com"}
        return client.post("/v1/auth/register", json=body).status_code

    assert [register(n) for n in range(3)] == [201, 201, 429]


def test_email_requests_share_one_limit(
    client: TestClient, outbox: list[SentEmail]
) -> None:
    client.post("/v1/auth/register", json=CREDENTIALS)
    body = {"email": CREDENTIALS["email"]}
    assert client.post("/v1/auth/resend-verification", json=body).status_code == 202
    assert client.post("/v1/auth/forgot-password", json=body).status_code == 202
    sent = len(outbox)
    assert client.post("/v1/auth/forgot-password", json=body).status_code == 429
    assert client.post("/v1/auth/resend-verification", json=body).status_code == 429
    assert len(outbox) == sent


def test_ipv6_addresses_in_one_64_count_together(client: TestClient) -> None:
    for number in range(3):
        call_from(f"2001:db8:1:1::{number}")
        assert login(client, WRONG) == 401
    call_from("2001:db8:1:1:ffff::1")
    assert login(client, WRONG) == 429
    call_from("2001:db8:1:2::1")
    assert login(client, WRONG) == 401


def test_cleanup_removes_old_windows(client: TestClient, db: Session) -> None:
    db.add(
        AuthRateLimitWindow(
            key="old", window_start=datetime.now(UTC) - timedelta(hours=3), count=1
        )
    )
    db.add(AuthRateLimitWindow(key="new", window_start=datetime.now(UTC), count=1))
    db.commit()
    assert delete_old_windows(db) == 1
    assert db.scalar(select(func.count()).select_from(AuthRateLimitWindow)) == 1
