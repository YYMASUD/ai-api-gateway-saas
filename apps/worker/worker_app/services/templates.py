"""Plain-text worker email templates. No HTML, no secrets, no card data."""

from __future__ import annotations

from dataclasses import dataclass

MICROCREDITS_PER_CREDIT = 1_000_000


@dataclass(frozen=True, slots=True)
class RenderedEmail:
    subject: str
    text: str


def _credits(microcredits: int) -> str:
    whole = microcredits // MICROCREDITS_PER_CREDIT
    remainder = microcredits % MICROCREDITS_PER_CREDIT
    if remainder == 0:
        return f"{whole}"
    return f"{whole} + {remainder} microcredits"


def render_email(template: str, *, amount_microcredits: int | None = None) -> RenderedEmail:
    """Render one of the allow-listed templates.

    Unknown templates raise ``ValueError`` so a caller cannot turn this job into
    an arbitrary-content mailer.
    """
    if template == "receipt":
        amount = max(0, amount_microcredits or 0)
        return RenderedEmail(
            subject="Your AI API Gateway credit purchase",
            text=(
                "Thank you for your purchase.\n\n"
                f"Credits added: {_credits(amount)} ({amount} microcredits).\n"
                "Credits are available in your dashboard after verification.\n"
            ),
        )
    if template == "low_credit":
        amount = max(0, amount_microcredits or 0)
        return RenderedEmail(
            subject="Your AI API Gateway credit balance is low",
            text=(
                "Your available credit balance is low.\n\n"
                f"Available: {_credits(amount)} ({amount} microcredits).\n"
                "Top up from the billing page to avoid interrupted requests.\n"
            ),
        )
    raise ValueError(f"unknown email template: {template}")
