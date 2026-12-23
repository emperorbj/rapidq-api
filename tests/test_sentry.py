from collections.abc import Iterator
from typing import Any

import pytest
import sentry_sdk
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from rapidq.api.main import app, init_sentry
from rapidq.core.config import get_settings
from rapidq.services import auth as auth_service

# Kept away from the test body: Sentry attaches source lines around each stack frame
EMAIL = "private@example.com"
PASSWORD = "private-password"
API_KEY = "private-key"

captured: list[Any] = []


class _RecordingTransport(Transport):
    def capture_envelope(self, envelope: Envelope) -> None:
        if event := envelope.get_event():
            captured.append(event)


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    captured.clear()
    real_init = sentry_sdk.init
    monkeypatch.setattr(
        sentry_sdk,
        "init",
        # The switched-off features start background threads that would outlive this test
        lambda **options: real_init(
            transport=_RecordingTransport,
            auto_session_tracking=False,
            enable_backpressure_handling=False,
            **options,
        ),
    )
    monkeypatch.setattr(
        get_settings(), "sentry_dsn", SecretStr("https://key@example.invalid/1")
    )
    init_sentry()
    yield captured
    real_init(dsn="")


def test_crash_is_reported_without_private_data(
    client: TestClient, events: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(auth_service, "authenticate_user", crash)
    response = TestClient(app, raise_server_exceptions=False).post(
        "/v1/auth/login",
        json={"email": EMAIL, "password": PASSWORD},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 500
    assert len(events) == 1
    assert "boom" in str(events[0])
    for secret in (EMAIL, PASSWORD, API_KEY):
        assert secret not in str(events[0])


def test_client_errors_are_not_reported(client: TestClient, events: list[Any]) -> None:
    assert client.post("/v1/auth/login", json={}).status_code == 422
    assert client.get("/missing").status_code == 404
    assert events == []
