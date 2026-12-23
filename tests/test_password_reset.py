from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from rapidq.core.errors import EmailDeliveryError
from rapidq.models import PasswordResetToken, User
from rapidq.services import email as email_service
from tests.conftest import LoginAs, SentEmail

EMAIL = "owner@example.com"
NEW_PASSWORD = "a-new-passw0rd"


def forgot(client: TestClient, email: str = EMAIL) -> dict[str, str]:
    response = client.post("/v1/auth/forgot-password", json={"email": email})
    assert response.status_code == 202
    body: dict[str, str] = response.json()
    return body


def token_from(message: SentEmail) -> str:
    return message.text.splitlines()[0].rsplit(" ", 1)[1]


def reset(client: TestClient, token: str, password: str = NEW_PASSWORD) -> int:
    return client.post(
        "/v1/auth/reset-password", json={"token": token, "new_password": password}
    ).status_code


def login(client: TestClient, password: str) -> int:
    return client.post(
        "/v1/auth/login", json={"email": EMAIL, "password": password}
    ).status_code


def test_reset_replaces_password_and_works_once(
    client: TestClient, auth_headers: dict[str, str], outbox: list[SentEmail]
) -> None:
    forgot(client)
    token = token_from(outbox[-1])
    assert reset(client, token) == 200
    assert login(client, "s3cure-pass") == 401
    assert login(client, NEW_PASSWORD) == 200
    assert reset(client, token, "another-passw0rd") == 400


def test_reset_signs_out_earlier_logins(
    client: TestClient,
    auth_headers: dict[str, str],
    outbox: list[SentEmail],
    db: Session,
) -> None:
    assert client.get("/v1/auth/me", headers=auth_headers).status_code == 200
    forgot(client)
    assert reset(client, token_from(outbox[-1])) == 200
    changed_at = db.scalar(select(User.password_changed_at).where(User.email == EMAIL))
    assert changed_at is not None
    # Move the change past the old token's whole-second issue time
    db.execute(update(User).values(password_changed_at=changed_at + timedelta(days=1)))
    db.commit()
    db.expire_all()
    assert client.get("/v1/auth/me", headers=auth_headers).status_code == 401


def test_login_right_after_reset_is_accepted(
    client: TestClient, auth_headers: dict[str, str], outbox: list[SentEmail]
) -> None:
    forgot(client)
    reset(client, token_from(outbox[-1]))
    response = client.post(
        "/v1/auth/login", json={"email": EMAIL, "password": NEW_PASSWORD}
    )
    headers = {"Authorization": f"Bearer {response.json()['data']['access_token']}"}
    assert client.get("/v1/auth/me", headers=headers).status_code == 200


def test_new_request_replaces_the_old_token(
    client: TestClient, auth_headers: dict[str, str], outbox: list[SentEmail]
) -> None:
    forgot(client)
    forgot(client)
    assert reset(client, token_from(outbox[-2])) == 400
    assert reset(client, token_from(outbox[-1])) == 200


def test_expired_and_invalid_tokens_are_rejected(
    client: TestClient,
    auth_headers: dict[str, str],
    outbox: list[SentEmail],
    db: Session,
) -> None:
    assert reset(client, "made-up") == 400
    forgot(client)
    token = token_from(outbox[-1])
    # Too short a password must not use up the token
    assert reset(client, token, "short") == 422
    db.execute(
        update(PasswordResetToken).values(
            expires_at=datetime.now(UTC) - timedelta(seconds=1)
        )
    )
    db.commit()
    assert reset(client, token) == 400
    assert login(client, "s3cure-pass") == 200


def test_token_is_stored_hashed(
    client: TestClient,
    auth_headers: dict[str, str],
    outbox: list[SentEmail],
    db: Session,
) -> None:
    forgot(client)
    stored = db.scalar(select(PasswordResetToken.token_hash))
    assert stored and stored != token_from(outbox[-1])


def test_unknown_email_and_email_outage_look_the_same(
    client: TestClient,
    login_as: LoginAs,
    outbox: list[SentEmail],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    login_as(EMAIL)
    sent = len(outbox)
    unknown = forgot(client, "ghost@example.com")
    assert len(outbox) == sent

    def failing_send(**_: str) -> None:
        raise EmailDeliveryError("down")

    monkeypatch.setattr(email_service, "send_email", failing_send)
    assert forgot(client) == unknown


def test_reset_verifies_an_unverified_email(
    client: TestClient, outbox: list[SentEmail], db: Session
) -> None:
    client.post("/v1/auth/register", json={"email": EMAIL, "password": "s3cure-pass"})
    forgot(client)
    assert reset(client, token_from(outbox[-1])) == 200
    db.expire_all()
    assert db.scalar(select(User.email_verified_at).where(User.email == EMAIL))
