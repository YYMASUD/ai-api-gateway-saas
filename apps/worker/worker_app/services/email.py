"""Outbound email delivery for worker jobs (Resend HTTP API).

The API key and sender address are optional; when either is blank the sender
returns ``skipped`` without making a network call, so local development and CI
work without credentials. Recipient addresses and message bodies are never
logged.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

import httpx
import structlog

from worker_app.config import WorkerSettings

logger = structlog.get_logger(__name__)

RESEND_ENDPOINT = "https://api.resend.com/emails"


class EmailDeliveryError(RuntimeError):
    """A configured provider rejected or failed the send."""


@dataclass(frozen=True, slots=True)
class EmailResult:
    """Outcome of one delivery attempt; safe to log (no address or body)."""

    status: Literal["sent", "skipped"]
    detail: str | None = None


class EmailSender(Protocol):
    """Provider boundary so tests can substitute a fake."""

    async def send(
        self, *, to: str, subject: str, text: str, idempotency_key: str | None = None
    ) -> EmailResult: ...


class ResendEmailSender:
    """Minimal Resend sender using httpx (no SDK dependency)."""

    def __init__(
        self,
        *,
        api_key: str,
        email_from: str,
        email_from_name: str = "AI API Gateway",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._email_from = email_from
        self._email_from_name = email_from_name
        self._client = client

    @classmethod
    def from_settings(cls, settings: WorkerSettings) -> ResendEmailSender:
        return cls(
            api_key=settings.resend_api_key,
            email_from=settings.email_from,
            email_from_name=settings.email_from_name,
        )

    @property
    def configured(self) -> bool:
        """Whether the required provider credentials and sender are present."""
        return bool(self._api_key.strip() and self._email_from.strip())

    async def send(
        self, *, to: str, subject: str, text: str, idempotency_key: str | None = None
    ) -> EmailResult:
        if not self.configured:
            return EmailResult(status="skipped", detail="email_not_configured")
        payload = {
            "from": f"{self._email_from_name} <{self._email_from}>",
            "to": [to],
            "subject": subject,
            "text": text,
        }
        headers = {"Authorization": f"Bearer {self._api_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0))
        try:
            response = await client.post(RESEND_ENDPOINT, json=payload, headers=headers)
            if response.status_code >= 400:
                raise EmailDeliveryError(f"resend_status_{response.status_code}")
            return EmailResult(status="sent")
        except EmailDeliveryError:
            raise
        except Exception as exc:
            # Never include the request payload in the exception chain.
            raise EmailDeliveryError("resend_request_failed") from exc
        finally:
            if owns_client:
                await client.aclose()
