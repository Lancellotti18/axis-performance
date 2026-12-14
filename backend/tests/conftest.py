"""
Test config — wire the backend app into sys.path so `from app.*` imports work
regardless of which directory pytest is invoked from, and provide stubs for the
env vars the settings module demands at import time.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Ensure backend/ is on sys.path so `import app.*` resolves without installing the package
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Settings loads from env at import; give it enough to not blow up
os.environ.setdefault("SUPABASE_URL", "http://test.local")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")
os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("GROQ_API_KEY", "test-key")


@pytest.fixture(autouse=True)
def _payments_on(monkeypatch):
    """The suite was written with payments live. Production runs with them OFF
    for the winter pilot (plans.payments_enabled); tests about that switch
    turn it off themselves."""
    monkeypatch.setenv("BILLING_PAYMENTS", "true")
    yield


@pytest.fixture(autouse=True)
def _reset_promo_and_entitlement_state():
    """Process-wide throttles and caches must not leak between tests."""
    from app.api.v1 import promo
    from app.services import entitlement
    promo._access_cache.clear()
    promo._failed_redeems.clear()
    entitlement._denial_logged.clear()
    yield


@pytest.fixture(autouse=True)
def _pin_dispatch_org():
    """Endpoint functions are called directly in tests, which skips the
    require_sched_user dependency that pins the per-request org. Pin the
    original board's org here; the tenancy tests set their own."""
    try:
        from app.api.v1 import scheduling as sc
    except Exception:
        yield
        return
    token = sc._ORG_CTX.set(sc.ORG)
    yield
    sc._ORG_CTX.reset(token)
