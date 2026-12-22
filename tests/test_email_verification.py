from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from rapidq.core.errors import EmailDeliveryError
from rapidq.models import EmailVerificationCode, User
from rapidq.services import auth as auth_service
from rapidq.services import email as email_service
from tests.conftest import SentEmail

CREDENTIALS = {"email": "new@example.com", "password": "s3cure-pass"}


def register(client: TestClient) -> str:
    response = client.post("/v1/auth/register", json=CREDENTIALS)
    assert response.status_code == 201
    user_id: str = response.json()["data"]["id"]
    return user_id


def verify(client: TestClient, code: str) -> int:
    response = client.post(
        "/v1/auth/verify-email", json={"email": CREDENTIALS["email"], "code": code}
    )
    return response.status_code


def login_headers(client: TestClient) -> dict[str, str]:
    token = client.post("/v1/auth/login", json=CREDENTIALS).json()["data"][
        "access_token"
    ]
    return {"Authorization": f"Bearer {token}"}


def code_record(db: Session, user_id: str) -> EmailVerificationCode | None:
    db.expire_all()
    return db.get(EmailVerificationCode, user_id)


def wrong_code(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


def test_register_sends_code_and_user_starts_unverified(
    client: TestClient, outbox: list[SentEmail]
) -> None:
    register(client)
    assert len(outbox) == 1
    assert outbox[0].to == CREDENTIALS["email"]
    me = client.get("/v1/auth/me", headers=login_headers(client)).json()
    assert me["email_verified_at"] is None


def test_unverified_user_can_log_in_but_not_use_projects(client: TestClient) -> None:
    register(client)
    response = client.get("/v1/projects", headers=login_headers(client))
    assert response.status_code == 403


def test_correct_code_verifies_once(
    client: TestClient, outbox: list[SentEmail], db: Session
) -> None:
    user_id = register(client)
    assert verify(client, outbox[0].code) == 200
    assert code_record(db, user_id) is None
    assert client.get("/v1/projects", headers=login_headers(client)).status_code == 200
    assert verify(client, outbox[0].code) == 400


def test_code_locks_after_max_attempts(
    client: TestClient, outbox: list[SentEmail], db: Session
) -> None:
    user_id = register(client)
    for _ in range(auth_service.OTP_MAX_ATTEMPTS):
        assert verify(client, wrong_code(outbox[0].code)) == 400
    record = code_record(db, user_id)
    assert record is not None and record.attempts == auth_service.OTP_MAX_ATTEMPTS
    assert verify(client, outbox[0].code) == 400


def test_expired_code_is_rejected(
    client: TestClient, outbox: list[SentEmail], db: Session
) -> None:
    user_id = register(client)
    record = code_record(db, user_id)
    assert record is not None
    record.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    assert verify(client, outbox[0].code) == 400


def test_malformed_code_is_rejected_by_validation(client: TestClient) -> None:
    register(client)
    assert verify(client, "12ab56") == 422


def test_resend_respects_cooldown_and_replaces_old_code(
    client: TestClient, outbox: list[SentEmail], db: Session
) -> None:
    user_id = register(client)
    resend = {"email": CREDENTIALS["email"]}

    assert client.post("/v1/auth/resend-verification", json=resend).status_code == 202
    assert len(outbox) == 1

    record = code_record(db, user_id)
    assert record is not None
    record.sent_at = datetime.now(UTC) - auth_service.OTP_RESEND_COOLDOWN
    db.commit()

    assert client.post("/v1/auth/resend-verification", json=resend).status_code == 202
    assert len(outbox) == 2
    old_code, new_code = outbox[0].code, outbox[1].code
    if old_code != new_code:
        assert verify(client, old_code) == 400
    assert verify(client, new_code) == 200


def test_resend_for_unknown_email_looks_the_same(
    client: TestClient, outbox: list[SentEmail]
) -> None:
    response = client.post(
        "/v1/auth/resend-verification", json={"email": "ghost@example.com"}
    )
    assert response.status_code == 202
    assert outbox == []


def test_registration_survives_email_outage(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_send(**_: str) -> None:
        raise EmailDeliveryError("Could not send email, try again later")

    monkeypatch.setattr(email_service, "send_email", failing_send)
    user_id = register(client)
    assert db.get(User, user_id) is not None
    assert code_record(db, user_id) is not None
