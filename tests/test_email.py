from typing import Any

import httpx
import pytest

from rapidq.core.config import Settings
from rapidq.core.errors import EmailDeliveryError
from rapidq.services import email as email_service

# Captured at import, before the autouse fixture swaps it for a fake
real_send_email = email_service.send_email

MESSAGE = {
    "to": "user@example.com",
    "subject": "Hi",
    "text": "Hello",
    "html": "<p>Hello</p>",
}


def use_settings(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> None:
    values: dict[str, Any] = {
        "database_url": "postgresql://u:p@host/db",
        "jwt_secret_key": "k" * 32,
        "brevo_api_key": "test-key",
        "brevo_sender_email": "sender@example.com",
        "environment": "development",
        **overrides,
    }
    settings = Settings(_env_file=None, **values)  # type: ignore[call-arg]
    monkeypatch.setattr(email_service, "get_settings", lambda: settings)


def capture_posts(
    monkeypatch: pytest.MonkeyPatch, status: int = 201
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        calls.append({"url": url, **kwargs})
        return httpx.Response(status, request=httpx.Request("POST", url), text="{}")

    monkeypatch.setattr(email_service.httpx, "post", fake_post)
    return calls


def test_mail_is_sent_to_the_given_recipient(monkeypatch: pytest.MonkeyPatch) -> None:
    use_settings(monkeypatch)
    calls = capture_posts(monkeypatch)
    real_send_email(**MESSAGE)
    payload = calls[0]["json"]
    assert payload["to"] == [{"email": "user@example.com"}]
    assert payload["sender"]["email"] == "sender@example.com"
    assert calls[0]["headers"]["api-key"] == "test-key"


def test_provider_error_raises_delivery_error(monkeypatch: pytest.MonkeyPatch) -> None:
    use_settings(monkeypatch)
    capture_posts(monkeypatch, status=401)
    with pytest.raises(EmailDeliveryError):
        real_send_email(**MESSAGE)


def test_unconfigured_email_logs_in_development(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_settings(monkeypatch, brevo_api_key=None)
    calls = capture_posts(monkeypatch)
    real_send_email(**MESSAGE)
    assert calls == []


def test_unconfigured_email_fails_outside_development(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_settings(monkeypatch, brevo_api_key=None, environment="production")
    with pytest.raises(EmailDeliveryError):
        real_send_email(**MESSAGE)
