import logging
from typing import Any

import httpx

from rapidq.core.config import get_settings
from rapidq.core.errors import (
    EmailDeliveryError,
    EmailOutcomeUnknownError,
    EmailRejectedError,
)

logger = logging.getLogger(__name__)

BREVO_SEND_URL = "https://api.brevo.com/v3/smtp/email"
# Our API key or Brevo's load, not the message, is at fault: keep the recipient for a retry
NOT_THE_MESSAGES_FAULT = {401, 403, 408, 429}


def is_configured() -> bool:
    settings = get_settings()
    return bool(settings.brevo_api_key and settings.brevo_sender_email)


def send_via_brevo(
    to: str,
    subject: str,
    text: str,
    html: str | None = None,
    *,
    to_name: str | None = None,
    reply_to: str | None = None,
) -> str:
    """Send one email and return Brevo's message id."""
    settings = get_settings()
    if not settings.brevo_api_key or not settings.brevo_sender_email:
        raise EmailDeliveryError("Email provider is not configured")

    recipient = {"email": to, **({"name": to_name} if to_name else {})}
    payload: dict[str, Any] = {
        "sender": {
            "email": settings.brevo_sender_email,
            "name": settings.brevo_sender_name,
        },
        "to": [recipient],
        "subject": subject,
        "textContent": text,
    }
    if html:
        payload["htmlContent"] = html
    if reply_to:
        payload["replyTo"] = {"email": reply_to}
    try:
        response = httpx.post(
            BREVO_SEND_URL,
            json=payload,
            headers={
                "api-key": settings.brevo_api_key.get_secret_value(),
                "accept": "application/json",
            },
            timeout=10,
        )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        logger.error("Could not reach Brevo: %s", exc)
        raise EmailDeliveryError("Could not send email, try again later") from exc
    except httpx.HTTPError as exc:
        # The request may have arrived even though the answer didn't
        logger.error("Brevo request failed mid-way: %s", exc)
        raise EmailOutcomeUnknownError("No answer from the email provider") from exc
    if response.is_error:
        logger.error(
            "Brevo rejected email (%s): %s", response.status_code, response.text
        )
        if (
            response.status_code < 500
            and response.status_code not in NOT_THE_MESSAGES_FAULT
        ):
            raise EmailRejectedError(
                f"Email provider refused the message: {_reason(response)}"
            )
        raise EmailDeliveryError("Could not send email, try again later")
    return str(response.json().get("messageId", ""))


def _reason(response: httpx.Response) -> str:
    try:
        return str(response.json().get("message", response.status_code))[:300]
    except ValueError:
        return str(response.status_code)


def send_email(to: str, subject: str, text: str, html: str) -> None:
    if not is_configured() and get_settings().environment == "development":
        logger.warning(
            "Email not configured; would send %r to %s:\n%s", subject, to, text
        )
        return
    send_via_brevo(to, subject, text, html)
