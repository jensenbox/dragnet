"""Outbound email through Cloudflare Email Sending's REST API.

Dragnet mails a link to a finished file, never the file: a book is easily larger
than any provider's limit, and the link keeps it behind the same login.
"""

import logging

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

SEND_URL = "https://api.cloudflare.com/client/v4/accounts/{account}/email/sending/send"
TIMEOUT = 30


class EmailError(Exception):
    """The message was refused, or Cloudflare was unreachable."""


def is_configured() -> bool:
    return all(
        (
            settings.EMAIL_ACCOUNT_ID,
            settings.EMAIL_API_TOKEN,
            settings.EMAIL_FROM,
            settings.EMAIL_REPLY_TO,
        )
    )


def send(*, to: str, subject: str, text_body: str, html_body: str) -> None:
    """Send one message, raising EmailError unless Cloudflare took it for that address."""
    if not is_configured():
        raise EmailError("email is not configured")
    try:
        response = requests.post(
            SEND_URL.format(account=settings.EMAIL_ACCOUNT_ID),
            json={
                "from": {"address": settings.EMAIL_FROM, "name": settings.EMAIL_FROM_NAME},
                "to": to,
                "reply_to": settings.EMAIL_REPLY_TO,
                "subject": subject,
                "text": text_body,
                "html": html_body,
            },
            headers={"Authorization": f"Bearer {settings.EMAIL_API_TOKEN}"},
            timeout=TIMEOUT,
        )
        payload = response.json()
    except requests.RequestException as exc:
        raise EmailError(f"Cloudflare gave no usable answer: {exc}") from exc
    if not response.ok or not payload.get("success"):
        raise EmailError(f"HTTP {response.status_code}: {str(payload.get('errors'))[:300]}")
    # A 200 can still mean the address was refused, so look for it by name.
    result = payload.get("result") or {}
    taken = [*(result.get("delivered") or []), *(result.get("queued") or [])]
    if to.casefold() not in [address.casefold() for address in taken]:
        raise EmailError(f"Cloudflare did not take the address: {str(result)[:300]}")
    logger.info("mailed %s: %s", to, subject)
