import logging

import httpx

from rapidq.core.config import get_settings
from rapidq.core.errors import EmailDeliveryError

logger = logging.getLogger(__name__)

BREVO_SEND_URL = "https://api.brevo.com/v3/smtp/email"


def send_email(to: str, subject: str, text: str, html: str) -> None:
    settings = get_settings()
    api_key = (
        settings.brevo_api_key.get_secret_value() if settings.brevo_api_key else ""
    )

    if not api_key or not settings.brevo_sender_email:
        if settings.environment == "development":
            logger.warning(
                "Email not configured; would send %r to %s:\n%s", subject, to, text
            )
            return
        raise EmailDeliveryError("Email provider is not configured")

    payload = {
        "sender": {
            "email": settings.brevo_sender_email,
            "name": settings.brevo_sender_name,
        },
        "to": [{"email": to}],
        "subject": subject,
        "textContent": text,
        "htmlContent": html,
    }
    try:
        response = httpx.post(
            BREVO_SEND_URL,
            json=payload,
            headers={"api-key": api_key, "accept": "application/json"},
            timeout=10,
        )
    except httpx.HTTPError as exc:
        logger.error("Brevo request failed: %s", exc)
        raise EmailDeliveryError("Could not send email, try again later") from exc
    if response.is_error:
        logger.error(
            "Brevo rejected email (%s): %s", response.status_code, response.text
        )
        raise EmailDeliveryError("Could not send email, try again later")
