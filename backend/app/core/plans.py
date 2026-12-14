"""What each plan includes, and whether a contractor may do a thing.

Limits live here rather than in the database because they are business logic:
they change with a deploy, they are reviewed in a diff, and the check that
enforces them sits next to them. Prices live in Stripe, which is the only
system that can charge a card. `plan_key` is the join between the two.

ENFORCEMENT IS OFF BY DEFAULT. `BILLING_ENFORCE` must be explicitly set to
true. Until then every check returns allowed=True and records what it WOULD
have blocked, so "would this lock out someone who should have access?" is
answered from real traffic before anyone is denied. This is the pattern the
auth rollout used, and the reason it did not take the app down twice.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

logger = logging.getLogger(__name__)

Action = Literal["access_app", "generate_report", "add_crew", "buy_lead"]

# Sentinel for Fleet. Fair use is stated in the Terms — "unlimited for your own
# business's jobs" — and is a contractual limit, not one enforced by a number.
UNLIMITED = -1


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    monthly_usd: int
    annual_usd: int          # two months free
    reports: int
    crews: int
    # The regular price, shown crossed out while monthly_usd/annual_usd are the
    # founding-member price. None once the founding window closes.
    regular_monthly_usd: Optional[int] = None
    regular_annual_usd: Optional[int] = None


# Founding-member prices: $50 a month off the regular price (Ryan, 2026-10-12).
# Founders keep this price while subscribed; when the window closes, new
# customers move to the regular price on NEW Stripe prices and the founders'
# subscriptions stay on these (see project_axis_promo_codes).
PLANS: dict[str, Plan] = {
    "solo":  Plan("solo",  "Solo",  249, 2490, reports=15,        crews=3,
                  regular_monthly_usd=299, regular_annual_usd=2990),
    "crew":  Plan("crew",  "Crew",  399, 3990, reports=30,        crews=6,
                  regular_monthly_usd=449, regular_annual_usd=4490),
    "fleet": Plan("fleet", "Fleet", 549, 5490, reports=UNLIMITED, crews=UNLIMITED,
                  regular_monthly_usd=599, regular_annual_usd=5990),
}

OVERAGE_REPORT_USD = 35
LEAD_USD = 50

# Statuses that keep the lights on outright.
ACTIVE_STATUSES = {"active", "trialing"}

# past_due is NOT open-ended access. A failed card is usually a dunning problem
# worth riding out — Stripe retries for days and most recover — but "keeps
# working indefinitely while not paying" is a free plan with extra steps, and
# nothing would stop someone generating reports forever on a dead card.
# So: a bounded grace window measured from the end of the period they actually
# paid for, then the account locks like any other unpaid one.
PAST_DUE_GRACE_DAYS = 5

# How many days before a grace window closes we start warning in the UI.
GRACE_WARNING_DAYS = 5


def payments_enabled() -> bool:
    """Whether Axis takes money at all. OFF by default (Ryan, 2026-12-14): the
    winter pilot runs on free codes, so every endpoint that would start a
    charge — subscribe, change plan, buy a report, buy a lead, add a card —
    refuses until BILLING_PAYMENTS=true is set on Render. Separate from
    BILLING_ENFORCE, which keeps the app locked to code holders."""
    return (os.environ.get("BILLING_PAYMENTS") or "").strip().lower() in {"1", "true", "yes"}


def enforcing() -> bool:
    """Read at call time, not import time — Render's environment is not
    reliably visible to pydantic-settings at startup (see visualizer_service
    and the health-secret incident)."""
    return (os.environ.get("BILLING_ENFORCE") or "").strip().lower() in {"1", "true", "yes"}


@dataclass
class Decision:
    allowed: bool
    reason: str
    # What the answer WOULD be under enforcement. Differs from `allowed`
    # only while shadow mode is on — that gap is the whole point.
    would_allow: bool
    plan_key: Optional[str] = None
    status: Optional[str] = None
    # True when the only thing standing between the contractor and the action
    # is money they have not agreed to spend yet. The UI must PROMPT — "you are
    # out of included reports, buy one more for $35?" — and only proceed once
    # they accept. Never charge a card for something someone did not click.
    requires_purchase: bool = False
    purchase_price_usd: Optional[int] = None
    # Days left before a past_due grace window closes, for the UI banner.
    grace_days_left: Optional[int] = None


def _parse(ts) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def access_deadline(sub: dict) -> Optional[datetime]:
    """The moment access ends, in SERVER time.

    Read from current_period_end, which Stripe sets and we store. It is never
    derived from the caller's clock: a period boundary computed on the client
    could be moved by changing the date on a laptop, which would reset the
    report allowance on demand. It is also not the calendar month — a
    contractor who subscribes on the 20th gets the 20th to the 20th, matching
    what Stripe actually charges them for.
    """
    end = _parse(sub.get("current_period_end"))
    if end is None:
        return None
    if (sub.get("status") or "") == "past_due":
        # Grace runs from the end of the period they last paid for.
        return end + timedelta(days=PAST_DUE_GRACE_DAYS)
    return end


def period_bounds(sub: dict) -> tuple[Optional[datetime], Optional[datetime]]:
    """The billing period report usage is counted against. Server-side only."""
    return _parse(sub.get("current_period_start")), _parse(sub.get("current_period_end"))


# Crews a company-code trial may run on the dispatch board (Ryan, 2026-10-12).
PROMO_CREWS = 1

# A PILOT code (winter 2026-27) gives unlimited reports and crews until a fixed
# date instead of N reports for N days. No migration was needed: the code row
# carries access_days = 0 (its expires_at is the pilot's end date), and the
# redeeming account's promo_reports_total/left are set to this sentinel.
PROMO_UNLIMITED = -1


def evaluate(sub: Optional[dict], action: Action, *, reports_used: int = 0,
             overage_purchased: int = 0, crews_used: int = 0,
             now: Optional[datetime] = None) -> Decision:
    """Decide whether `action` is permitted. Pure — no I/O, so it is testable.

    `now` is injectable for tests only; it defaults to server time and is never
    taken from a request.

    A missing subscription row is not an error: it is every contractor who has
    signed up and not yet paid, which is the population the promo flow serves.
    """
    sub = sub or {}
    now = now or datetime.now(timezone.utc)
    status = sub.get("status") or "none"
    plan_key = sub.get("plan_key")
    plan = PLANS.get(plan_key or "")

    deadline = access_deadline(sub)
    within_period = deadline is not None and deadline > now
    in_grace = status == "past_due" and within_period
    grace_left = (
        max(0, (deadline - now).days) if (in_grace and deadline) else None
    )

    def decide(ok: bool, reason: str, *, purchase: bool = False,
               price: Optional[int] = None) -> Decision:
        # In shadow mode allowed is always True; would_allow carries the verdict.
        return Decision(
            allowed=ok if enforcing() else True,
            reason=reason,
            would_allow=ok,
            plan_key=plan_key,
            status=status,
            requires_purchase=purchase,
            purchase_price_usd=price,
            grace_days_left=grace_left,
        )

    subscribed = (
        plan is not None
        and within_period
        and (status in ACTIVE_STATUSES or in_grace)
    )

    promo = promo_state(sub, now)

    if action == "access_app":
        if subscribed:
            if in_grace:
                return decide(True, f"payment failed — {grace_left} days to update your card")
            return decide(True, "active subscription")
        # No subscription: only a running promo opens the app. There is no
        # free tier and no automatic free report (Ryan, 2026-10-08): access
        # comes from a plan or a company code, nothing else.
        if promo["active"]:
            left = "unlimited" if promo["unlimited"] else promo["reports_left"]
            return decide(True, f"promo: {promo['days_left']} days and {left} reports left")
        return decide(False, promo["ended_reason"] or "no active subscription")

    if action == "generate_report":
        if not subscribed:
            if promo["active"] and promo["unlimited"]:
                return decide(True, "pilot: unlimited reports")
            if promo["active"] and promo["reports_left"] > 0:
                return decide(True, f"promo: report {promo['reports_used_next']} of {promo['reports_total']}")
            if promo["active"]:
                return decide(False, "you've used all of your free reports — email lance@rwinfrastructure.com for more")
            return decide(False, promo["ended_reason"] or "a plan is required")

        # Everything the contractor is entitled to this period: what the plan
        # includes, plus any extra reports they have already bought and paid for.
        if plan.reports == UNLIMITED:
            return decide(True, f"{plan.name}: unlimited")
        entitled = plan.reports + max(0, overage_purchased)
        if reports_used < entitled:
            extra = f" (+{overage_purchased} purchased)" if overage_purchased else ""
            return decide(True, f"{plan.name}: {reports_used + 1} of {entitled}{extra}")

        # HARD STOP until they agree to the charge. The previous version billed
        # $35 silently the moment someone crossed the line, which is how a
        # contractor discovers a bill he never agreed to. The UI prompts; the
        # report is generated only after he accepts and the card is charged.
        return decide(
            False,
            f"{plan.name} includes {plan.reports} reports and you have used them all. "
            f"Buy another for ${OVERAGE_REPORT_USD}?",
            purchase=True, price=OVERAGE_REPORT_USD,
        )

    if action == "add_crew":
        if not subscribed:
            # A running promo is a taste of Dispatch, not a free crew board:
            # one crew, the most a trial needs to see how scheduling works.
            if promo["active"] and promo["unlimited"]:
                return decide(True, "pilot: unlimited crews")
            if promo["active"] and crews_used < PROMO_CREWS:
                return decide(True, f"promo: crew {crews_used + 1} of {PROMO_CREWS}")
            if promo["active"]:
                return decide(False, f"the free trial includes {PROMO_CREWS} crew — "
                                     f"choose a plan to add more")
            return decide(False, "dispatch crews require a plan")
        if plan.crews == UNLIMITED:
            return decide(True, f"{plan.name}: unlimited crews")
        if crews_used < plan.crews:
            return decide(True, f"{plan.name}: crew {crews_used + 1} of {plan.crews}")
        return decide(
            False,
            f"{plan.name} includes {plan.crews} crews. Upgrade to add a "
            f"{crews_used + 1}th.",
        )

    if action == "buy_lead":
        # Subscriber-only by decision: leads supplement a slow stretch for
        # someone already paying, which is what keeps this from being lead broking.
        if subscribed:
            return decide(True, f"{plan.name}: leads at ${LEAD_USD}",
                          purchase=True, price=LEAD_USD)
        return decide(False, "leads are available to subscribers only")

    return decide(True, f"unknown action {action!r} — allowed by default")

def _ts(v) -> Optional[datetime]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def promo_state(sub: Optional[dict], now: Optional[datetime] = None) -> dict:
    """Where this account's company-code promo stands.

    Active means BOTH inside its access window AND the window exists: a code
    gives free reports and full access for a fixed number of days from the
    moment THIS account redeemed it. Running out of reports does not end the
    window (the rest of the app stays open), but generating needs reports left.
    """
    sub = sub or {}
    now = now or datetime.now(timezone.utc)
    until = _ts(sub.get("promo_access_until"))
    unlimited = int(sub.get("promo_reports_total") or 0) == PROMO_UNLIMITED
    left = 0 if unlimited else max(0, int(sub.get("promo_reports_left") or 0))
    total = 0 if unlimited else max(left, int(sub.get("promo_reports_total") or 0))
    had_promo = until is not None
    active = had_promo and until > now
    # Whole days, rounded UP: 6 days and 1 hour left reads "7 days left".
    days_left = int(-(-(until - now).total_seconds() // 86400)) if active else 0
    if not had_promo:
        ended = None
    elif not active:
        ended = ("your free trial has ended — choose a plan to keep using Axis"
                 if payments_enabled() else
                 "your tester access has ended — email lance@rwinfrastructure.com to keep using Axis")
    else:
        ended = None
    return {
        "had_promo": had_promo,
        "active": active,
        "access_until": until.isoformat() if until else None,
        "days_left": days_left,
        "unlimited": unlimited,
        "reports_left": left,
        "reports_total": total,
        "reports_used_next": max(1, total - left + 1),
        "ended": had_promo and not active,
        "ended_reason": ended,
        "founding_member": bool(sub.get("founding_member")),
    }


# ── Changing plans ────────────────────────────────────────────────────────

@dataclass
class PlanChange:
    allowed: bool
    reason: str
    # 'now' for upgrades, 'period_end' for downgrades.
    effective: str = "now"
    # What must happen before the change lands, if anything. Not a blocker —
    # the downgrade is accepted and scheduled; this is what they are told.
    warning: Optional[str] = None
    action_needed: Optional[str] = None


def can_change_plan(current_key: Optional[str], target_key: str, *,
                    crews_used: int = 0, reports_used: int = 0) -> PlanChange:
    """May this contractor move to `target_key`, and when does it take effect?

    Upgrades apply immediately — Stripe prorates and the bigger allowance is
    wanted now. Downgrades are SCHEDULED for the end of the period they already
    paid for; nothing shrinks in the middle of a month they bought at the
    higher tier.

    A downgrade that would strand crews is still accepted, not refused. Telling
    a contractor "no" when they are trying to spend less is how a downgrade
    becomes a cancellation. Instead it is scheduled with a plain warning about
    what happens on the effective date, giving them the whole rest of the
    period to pick which crews to keep.
    """
    target = PLANS.get(target_key)
    if target is None:
        return PlanChange(False, f"unknown plan {target_key!r}")
    if current_key == target_key:
        return PlanChange(False, f"already on {target.name}")

    current = PLANS.get(current_key or "")
    if current is None:
        return PlanChange(True, f"subscribing to {target.name}", effective="now")

    moving_down = (
        target.monthly_usd < current.monthly_usd
        or (current.crews == UNLIMITED and target.crews != UNLIMITED)
        or (current.reports == UNLIMITED and target.reports != UNLIMITED)
    )
    if not moving_down:
        return PlanChange(True, f"Upgrading to {target.name} — effective immediately.",
                          effective="now")

    warning = None
    action = None
    if target.crews != UNLIMITED and crews_used > target.crews:
        excess = crews_used - target.crews
        warning = (
            f"You have {crews_used} crews and {target.name} includes {target.crews}. "
            f"On the change date Axis switches off up to {excess} "
            f"crew{'s' if excess > 1 else ''} that {'have' if excess > 1 else 'has'} "
            f"no upcoming work. A crew with jobs still booked is left running even if "
            f"that keeps you over the plan — nothing scheduled disappears, and no "
            f"history is deleted."
        )
        action = (
            f"Retire {excess} crew{'s' if excess > 1 else ''} in Dispatch before then "
            f"to choose which ones you keep."
        )

    return PlanChange(
        True,
        f"Switching to {target.name} at the end of your current billing period. "
        f"Nothing changes until then.",
        effective="period_end",
        warning=warning,
        action_needed=action,
    )


def limits_for(plan_key: Optional[str]) -> tuple[int, int]:
    """(reports, crews) a plan allows. Used when a scheduled change lands, so
    the new caps come from the same table the entitlement check reads — there
    is no second copy to fall out of step."""
    plan = PLANS.get(plan_key or "")
    return (plan.reports, plan.crews) if plan else (0, 0)


# ── What the contractor is told when a card is declined ───────────────────
# One place, so the wording cannot drift between the report prompt, the lead
# purchase and Settings. Never blame them, never say "invalid"; a decline is
# usually the bank being cautious, and the useful next step is simply to retry
# or use a different card.
DECLINE_MESSAGE = (
    "That payment didn't go through. Your bank declined it — this is usually "
    "temporary and nothing to do with your account. You can try again, or use "
    "a different card."
)
SUPPORT_EMAIL = "lance@rwinfrastructure.com"


# ── Copy shown where leads are actually bought ────────────────────────────
# The exclusivity promise is in the Terms, and almost nobody reads the Terms.
# It is the single strongest thing Axis can say about leads — the reason
# contractors resent Angi is being sold the same lead as four competitors — so
# it belongs on the screen where the decision is made, not only in a document.
# Kept here beside the rule it describes so the claim and the constraint that
# makes it true cannot drift apart.
LEAD_EXCLUSIVITY_HEADLINE = "Every lead is yours alone."
LEAD_EXCLUSIVITY_BODY = (
    "When you buy a lead it is permanently removed from Axis — no other "
    "contractor can ever be sold it. We don't resell leads, and this is "
    "enforced in our system, not just promised."
)
# Set against the honest caveat, on the same screen. Overselling what a lead is
# produces refund arguments; saying it plainly up front does not lose the sale.
LEAD_EXPECTATION_NOTE = (
    "Leads are property owners identified from public records — they haven't "
    "contacted you or asked to be called. You're responsible for following "
    "Do Not Call rules when you reach out."
)
LEAD_LOCKED_MESSAGE = (
    "Leads are available on any Axis plan. Choose a plan to start buying leads "
    "in your area."
)
