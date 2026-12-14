"""Winter pilot (2026-12-14): one code per company, unlimited Axis except
leads, until a fixed end date; and no endpoint may take money while payments
are switched off."""
import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.api.v1 import billing, promo
from app.core import plans
from app.core.plans import PROMO_UNLIMITED, evaluate
from app.services import entitlement

from tests.test_promo_codes import U1, U2, _redeem, db  # noqa: F401  (fixture)


@pytest.fixture
def enforcing(monkeypatch):
    monkeypatch.setenv("BILLING_ENFORCE", "true")


def _pilot(db, end: date):
    body = promo.CreateCode(code="Fortitude", company="Fortitude Roofing", pilot=True, pilot_until=end)
    return asyncio.run(promo.create_code(body, {"id": "admin"}))


def _end():
    return (datetime.now(timezone.utc) + timedelta(days=40)).date()


def test_a_pilot_code_is_stored_without_a_migration(db):
    row = _pilot(db, _end())
    assert row["access_days"] == 0 and row["free_reports"] == 0
    assert promo.is_pilot(row)
    # expires_at is the last second of the end date in Wilmington time
    exp = datetime.fromisoformat(row["expires_at"])
    assert exp == promo.pilot_end(_end())


def test_redeeming_a_pilot_code_gives_unlimited_until_the_end_date(db, enforcing):
    row = _pilot(db, _end())
    out = _redeem(row["code"], U1)
    assert out["unlimited"] is True and out["free_reports"] == PROMO_UNLIMITED
    sub = db.tables["subscriptions"][0]
    assert sub["promo_reports_total"] == PROMO_UNLIMITED
    assert sub["promo_access_until"] == row["expires_at"]     # same day for every tester
    st = plans.promo_state(sub)
    assert st["active"] and st["unlimited"] and st["reports_left"] == 0
    for _ in range(3):                                        # a pile of reports never runs out
        assert evaluate(sub, "generate_report").would_allow is True
    assert evaluate(sub, "add_crew", crews_used=9).would_allow is True
    assert evaluate(sub, "access_app").would_allow is True


def test_pilot_testers_cannot_buy_leads(db, enforcing):
    row = _pilot(db, _end())
    _redeem(row["code"], U1)
    sub = db.tables["subscriptions"][0]
    assert evaluate(sub, "buy_lead").would_allow is False


def test_consuming_a_report_never_touches_an_unlimited_count(db, monkeypatch):
    row = _pilot(db, _end())
    _redeem(row["code"], U1)
    entitlement.consume_promo_report(db, U1["id"])
    assert db.tables["subscriptions"][0]["promo_reports_left"] == PROMO_UNLIMITED


def test_the_pilot_ends_on_the_date_and_locks(enforcing, monkeypatch):
    monkeypatch.delenv("BILLING_PAYMENTS", raising=False)
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    sub = {"promo_reports_total": PROMO_UNLIMITED, "promo_reports_left": PROMO_UNLIMITED,
           "promo_access_until": past}
    d = evaluate(sub, "access_app")
    assert d.would_allow is False
    assert "choose a plan" not in d.reason and "lance@" in d.reason


def test_pilot_end_email_does_not_pitch_a_plan(db, monkeypatch):
    sent = []
    from app.services import email_service
    monkeypatch.setattr(email_service, "send", lambda to, subj, text: sent.append((subj, text)) or True)
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    db.tables["subscriptions"] = [{"user_id": U1["id"], "promo_reports_total": PROMO_UNLIMITED,
                                   "promo_reports_left": PROMO_UNLIMITED, "promo_access_until": past,
                                   "promo_ended_sent_at": None}]
    assert promo.send_ended_emails(db) == 1
    assert "plan" not in sent[0][1].lower()


def test_a_pilot_code_cannot_be_redeemed_after_the_pilot(db):
    row = _pilot(db, _end())
    db.tables["promo_codes"][0]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with pytest.raises(HTTPException) as e:
        _redeem(row["code"], U2)
    assert e.value.status_code == 410


def test_pilot_end_date_must_be_in_the_future(db):
    with pytest.raises(HTTPException):
        _pilot(db, date(2020, 1, 1))


def test_old_style_codes_still_work_unchanged(db, enforcing):
    asyncio.run(promo.create_code(promo.CreateCode(code="Roofpro", company="Roof Pro"), {"id": "admin"}))
    code = db.tables["promo_codes"][0]
    assert not promo.is_pilot(code) and code["free_reports"] == 25 and code["access_days"] == 90


# ── Payments switched off ────────────────────────────────────────────────

def test_payments_are_off_unless_explicitly_on(monkeypatch):
    monkeypatch.delenv("BILLING_PAYMENTS", raising=False)
    assert plans.payments_enabled() is False
    monkeypatch.setenv("BILLING_PAYMENTS", "true")
    assert plans.payments_enabled() is True


def test_every_charging_endpoint_refuses_while_payments_are_off(monkeypatch):
    monkeypatch.delenv("BILLING_PAYMENTS", raising=False)
    with pytest.raises(HTTPException) as e:
        billing.require_payments()
    assert e.value.status_code == 403 and e.value.detail["error"] == "payments_paused"
    guarded = {"/subscribe", "/payment-methods/setup-intent", "/change-plan", "/resume",
               "/purchase-lead", "/purchase-report"}
    for r in billing.router.routes:
        if getattr(r, "path", "") in guarded:
            deps = [d.call for d in r.dependant.dependencies]
            assert billing.require_payments in deps, f"{r.path} can still charge"
            guarded.discard(r.path)
    assert not guarded, f"routes not found: {guarded}"
