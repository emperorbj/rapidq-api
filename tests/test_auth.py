import uuid
from datetime import UTC, datetime, timedelta

import jwt
from fastapi.testclient import TestClient

from rapidq.core.config import get_settings, require_jwt_secret
from rapidq.core.security import (
    JWT_ALGORITHM,
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)

CREDENTIALS = {"email": "Dev@Example.com", "password": "s3cure-pass"}


def test_password_hash_round_trip() -> None:
    hashed = hash_password("s3cure-pass")
    assert hashed != "s3cure-pass"
    assert verify_password("s3cure-pass", hashed)
    assert not verify_password("wrong-pass", hashed)


def test_access_token_round_trip() -> None:
    user_id = uuid.uuid4()
    token, expires_in = create_access_token(user_id)
    decoded = decode_access_token(token)
    assert decoded is not None and decoded.user_id == user_id
    assert expires_in == get_settings().access_token_expire_minutes * 60


def test_tampered_or_foreign_tokens_are_rejected() -> None:
    token, _ = create_access_token(uuid.uuid4())
    assert decode_access_token(token[:-2] + "xx") is None
    foreign = jwt.encode({"sub": str(uuid.uuid4())}, "x" * 32, JWT_ALGORITHM)
    assert decode_access_token(foreign) is None


def test_register_returns_user_without_password_hash(client: TestClient) -> None:
    response = client.post("/v1/auth/register", json=CREDENTIALS)
    assert response.status_code == 201
    assert "verification code" in response.json()["message"]
    body = response.json()["data"]
    assert body["email"] == "dev@example.com"
    assert "password_hash" not in body and "password" not in body


def test_register_rejects_duplicate_email_case_insensitively(
    client: TestClient,
) -> None:
    client.post("/v1/auth/register", json=CREDENTIALS)
    response = client.post(
        "/v1/auth/register", json={**CREDENTIALS, "email": "DEV@example.COM"}
    )
    assert response.status_code == 409


def test_register_validates_input(client: TestClient) -> None:
    assert (
        client.post(
            "/v1/auth/register", json={**CREDENTIALS, "password": "short"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/auth/register", json={**CREDENTIALS, "email": "nope"}
        ).status_code
        == 422
    )


def test_login_then_me(client: TestClient) -> None:
    client.post("/v1/auth/register", json=CREDENTIALS)
    login = client.post("/v1/auth/login", json=CREDENTIALS)
    assert login.status_code == 200
    assert login.json()["message"]
    token = login.json()["data"]["access_token"]
    me = client.get("/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["email"] == "dev@example.com"


def test_login_failures_look_identical(client: TestClient) -> None:
    client.post("/v1/auth/register", json=CREDENTIALS)
    wrong_password = client.post(
        "/v1/auth/login", json={**CREDENTIALS, "password": "wrong-pass"}
    )
    unknown_email = client.post(
        "/v1/auth/login", json={**CREDENTIALS, "email": "ghost@example.com"}
    )
    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json() == unknown_email.json()


def test_me_requires_valid_token(client: TestClient) -> None:
    missing = client.get("/v1/auth/me")
    assert missing.status_code == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"
    garbage = client.get("/v1/auth/me", headers={"Authorization": "Bearer not-a-jwt"})
    assert garbage.status_code == 401


def test_expired_token_is_rejected(client: TestClient) -> None:
    user_id = client.post("/v1/auth/register", json=CREDENTIALS).json()["data"]["id"]
    past = datetime.now(UTC) - timedelta(hours=2)
    expired = jwt.encode(
        {"sub": user_id, "iat": past, "exp": past + timedelta(minutes=1)},
        require_jwt_secret(),
        JWT_ALGORITHM,
    )
    response = client.get("/v1/auth/me", headers={"Authorization": f"Bearer {expired}"})
    assert response.status_code == 401
