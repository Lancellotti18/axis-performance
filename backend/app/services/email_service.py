"""Transactional email: the promo welcome and the promo-ended note.

Sent through Resend's HTTP API (https://resend.com). Inert until
RESEND_API_KEY is set: every email is logged instead of sent, so the promo
flow can ship and be tested before an email provider is configured.

Tone follows the outreach rules Ryan settled on: written as one person ("I",
never "we"), plain, no hype.
"""
from __future__ import annotations

import html
import logging
from typing import Optional

logger = logging.getLogger(__name__)

RESEND_URL = "https://api.resend.com/emails"


def configured() -> bool:
    from app.core.config import settings
    return bool(settings.RESEND_API_KEY)


def send(to: str, subject: str, text: str, reply_to: Optional[str] = None) -> bool:
    """Send one plain email. Returns True only if the provider accepted it.
    Never raises: a failed email must not fail the request that triggered it."""
    from app.core.config import settings
    if not to or "@" not in to:
        return False
    if not settings.RESEND_API_KEY:
        logger.info("email (not sent, RESEND_API_KEY unset) to=%s subject=%r", to, subject)
        return False
    try:
        import httpx
        body = {"from": settings.EMAIL_FROM, "to": [to], "subject": subject, "text": text,
                "html": "<div style=\"font-family:Arial,sans-serif;font-size:15px;line-height:1.5\">"
                        + html.escape(text).replace("\n", "<br>") + "</div>"}
        if reply_to or settings.EMAIL_REPLY_TO:
            body["reply_to"] = reply_to or settings.EMAIL_REPLY_TO
        r = httpx.post(RESEND_URL, json=body, timeout=15,
                       headers={"Authorization": f"Bearer {settings.RESEND_API_KEY}"})
        if r.status_code >= 300:
            logger.warning("email to %s failed: %s %s", to, r.status_code, r.text[:200])
            return False
        return True
    except Exception as e:
        logger.warning("email to %s failed: %s", to, e)
        return False


def _site() -> str:
    from app.core.config import settings
    return (settings.FRONTEND_URL or "https://axisroofingperformance.com").rstrip("/")


def promo_welcome(company: Optional[str], reports: int, days: int, until_text: str) -> tuple[str, str]:
    """(subject, text) for the email sent right after a code is redeemed."""
    who = f" for {company}" if company else ""
    return (
        "You're in - your Axis trial is active",
        f"Hi there,\n\n"
        f"Thank you for redeeming your code{who}. Your account is set up and your trial is active.\n\n"
        f"What you have:\n"
        f"- {reports} free roof reports\n"
        f"- Full access to Axis for {days} days, until {until_text}\n"
        f"- Founding member status, so you get the best price when plans launch\n\n"
        f"To get started, log in, enter the address of a roof you're bidding, confirm the house, "
        f"and Axis measures it and builds the report and material list.\n\n"
        f"{_site()}/dashboard\n\n"
        f"If anything is unclear or doesn't look right, reply to this email - it comes straight to me.\n\n"
        f"Ryan Lancellotti\n"
        f"Axis Performance - Wilmington, NC\n\n"
        f"Axis Performance is a product of RW AI Infrastructure LLC, Wilmington, NC",
    )


def promo_ended(reports_used: int) -> tuple[str, str]:
    """(subject, text) for the email sent once a trial ends."""
    used = (f"You ran {reports_used} report{'s' if reports_used != 1 else ''} during it. "
            if reports_used else "")
    return (
        "Thank you for trying Axis",
        f"Hi there,\n\n"
        f"Thank you for trying Axis - your free trial has now ended. {used}"
        f"I hope it saved you some time on your bids.\n\n"
        f"To keep measuring roofs, building reports and material lists, choose a plan here:\n\n"
        f"{_site()}/dashboard\n\n"
        f"As a founding member, the pricing you see today stays locked in for as long as "
        f"you're subscribed.\n\n"
        f"If you have questions, or something didn't work the way you expected, just reply - "
        f"I read every one.\n\n"
        f"Ryan Lancellotti\n"
        f"Axis Performance - Wilmington, NC\n\n"
        f"Axis Performance is a product of RW AI Infrastructure LLC, Wilmington, NC",
    )


def pilot_welcome(company: Optional[str], until_text: str) -> tuple[str, str]:
    """(subject, text) right after a winter-pilot code is redeemed."""
    who = f" for {company}" if company else ""
    return (
        "You're in - your Axis pilot access is active",
        f"Hi there,\n\n"
        f"Thank you for redeeming your code{who} and for helping me test Axis this winter.\n\n"
        f"What you have, free, until {until_text}:\n"
        f"- Unlimited roof measurements and reports\n"
        f"- Material lists, CRM, inspections and dispatch\n\n"
        f"No card is needed and nothing will be charged.\n\n"
        f"To get started, log in, enter the address of a roof you're bidding, confirm the house, "
        f"and Axis measures it and builds the report and material list.\n\n"
        f"{_site()}/dashboard\n\n"
        f"If a number doesn't match your tape or another report, reply and tell me - "
        f"that is the most useful thing you can send me.\n\n"
        f"Ryan Lancellotti\n"
        f"Axis Performance - Wilmington, NC\n\n"
        f"Axis Performance is a product of RW AI Infrastructure LLC, Wilmington, NC",
    )


def pilot_ended() -> tuple[str, str]:
    """(subject, text) once the winter pilot ends. No plan pitch: pricing is
    hidden while it runs, and nobody is charged."""
    return (
        "Thank you for testing Axis",
        f"Hi there,\n\n"
        f"The winter pilot has ended - thank you for testing Axis. Your projects and reports "
        f"are still saved.\n\n"
        f"If you want to keep using it, reply to this email and I'll keep your account going.\n\n"
        f"Ryan Lancellotti\n"
        f"Axis Performance - Wilmington, NC\n\n"
        f"Axis Performance is a product of RW AI Infrastructure LLC, Wilmington, NC",
    )


def trial_request_owner(name: str, email: str, company: str, phone: str,
                        address: str | None = None) -> tuple[str, str]:
    """(subject, text) for Ryan: someone asked for a demo / free-trial code."""
    if address:
        from urllib.parse import quote_plus
        subject = f"Axis demo request: {company or name}"
        roof = (f"Roof to measure: {address}\n"
                f"Map: https://www.google.com/maps/search/?api=1&query={quote_plus(address)}\n\n")
    else:
        subject = f"Axis trial request: {company or name}"
        roof = ""
    text = (f"Someone asked to try Axis from the homepage.\n\n"
            f"Name: {name}\nCompany: {company}\nEmail: {email}\nPhone: {phone}\n\n"
            f"{roof}"
            f"Create a code for them on {_site()}/founders, then reply to this email "
            f"(it goes straight to them) with the code or its sign-up link.")
    return subject, text


def trial_request_thanks(name: str) -> tuple[str, str]:
    """(subject, text) for the person who asked — Ryan's wording, 2026-10-12."""
    first = (name or "").strip().split(" ")[0] or "there"
    subject = "Thanks for your interest in Axis"
    text = (f"Hi {first},\n\n"
            "Thank you for reaching out. We're excited you want to find the axis your "
            "business turns on.\n\n"
            "We've received your request and will be in touch shortly to schedule your "
            "demo and set up your free tester access.\n\n"
            "Axis Roofing Performance\n"
            f"{_site()}")
    return subject, text
