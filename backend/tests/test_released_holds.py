"""SYNC-HOLD-001: pending rows the provider stops sending are marked as released, never deleted."""
import asyncio
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import func, select

from app.models.account import Account
from app.models.transaction import Transaction
from app.services import sync_scheduler
from app.services.providers.base import (
    AccountSyncConfig,
    ProviderAccount,
    ProviderConnection,
    ProviderSnapshot,
    ProviderTransaction,
)
from app.services.spending_rules import EXCLUDED_CATEGORIES, RELEASED_HOLD_CATEGORY, spending_filter

WINDOW_START = date(2026, 10, 1)


@pytest.fixture
def card(db_session):
    db_session.query(Transaction).delete()
    db_session.query(Account).filter(Account.id == "fake-CARD").delete()
    db_session.add(Account(id="fake-CARD", name="Everyday Visa", account_type="credit_card",
                           display_group="Credit Cards", include_in_nw=True))
    db_session.commit()
    yield db_session
    db_session.rollback()
    db_session.query(Transaction).delete()
    db_session.commit()


def _sync(db, txns, *, warnings=(), window_start=WINDOW_START, extra_accounts=()):
    connection = ProviderConnection(credential="secret", row=SimpleNamespace(last_synced_at=None), configs={
        "CARD": AccountSyncConfig(external_id="CARD", account_name="Everyday Visa", institution="Example Bank",
                                  account_type="credit_card", sync_balances=False, sync_transactions=True,
                                  local_account_id="fake-CARD", row=SimpleNamespace(local_account_id="fake-CARD"))})
    snapshot = ProviderSnapshot(
        accounts=[ProviderAccount(id="CARD", name="Everyday Visa", institution="Example Bank", kind="credit_card",
                                  transactions=list(txns)), *extra_accounts],
        warnings=list(warnings), window_start=window_start)

    class FakeProvider:
        name = "fake"
        display_name = "Fake"

        def get_connection(self, _db):
            return connection

        async def fetch(self, _credential):
            return snapshot

    @contextmanager
    def fake_tenant_session(_schema):
        yield db

    with patch.object(sync_scheduler, "get_provider", lambda name: FakeProvider()), \
         patch.object(sync_scheduler, "tenant_session", fake_tenant_session):
        return asyncio.run(sync_scheduler.sync_tenant("tenant_test0001", "fake"))


def _t(tid, day, amount, merchant, pending=False):
    return ProviderTransaction(id=tid, date=day, amount=Decimal(amount), merchant=merchant, pending=pending)


def _spending(db) -> Decimal:
    return db.execute(spending_filter(select(func.coalesce(func.sum(Transaction.amount), 0)))).scalar()


def test_a_released_hold_and_a_reposted_charge_stop_counting_but_stay(card):
    db = card
    anchor = _t("A1", date(2026, 11, 10), "-30.00", "Corner Bakery")
    _sync(db, [anchor, _t("H1", date(2026, 11, 2), "-250.00", "Lakeside Auctions", pending=True),
               _t("P1", date(2026, 11, 3), "-12.40", "Harbor Coffee", pending=True)])
    hold = db.get(Transaction, "fake-H1")
    hold.category, hold.category_group, hold.category_source = "Car Auctions", "Auto & Transport", "rule:research"
    db.commit()
    assert db.get(Transaction, "fake-H1").pending is True
    assert _spending(db) == Decimal("-292.40")

    # Next fetch: the hold is gone (released), the coffee posted under a new id.
    _sync(db, [anchor, _t("P1-posted", date(2026, 11, 4), "-12.40", "Harbor Coffee")])

    released = db.get(Transaction, "fake-H1")
    assert (released.category, released.category_source) == (RELEASED_HOLD_CATEGORY, "fake:released")
    assert 'Released hold {"category": "Car Auctions"' in released.notes
    assert db.get(Transaction, "fake-P1").category == RELEASED_HOLD_CATEGORY
    assert db.query(Transaction).count() == 4  # nothing deleted
    assert RELEASED_HOLD_CATEGORY in EXCLUDED_CATEGORIES
    assert _spending(db) == Decimal("-42.40")  # the bakery and the posted coffee only


def test_a_hold_that_comes_back_gets_its_category_back(card):
    db = card
    anchor = _t("A1", date(2026, 11, 10), "-30.00", "Corner Bakery")
    _sync(db, [anchor, _t("H1", date(2026, 11, 2), "-250.00", "Lakeside Auctions", pending=True)])
    row = db.get(Transaction, "fake-H1")
    row.category, row.category_group, row.category_source, row.notes = "Car Auctions", "Auto & Transport", "manual", "bid deposit"
    db.commit()
    _sync(db, [anchor])
    assert db.get(Transaction, "fake-H1").category == RELEASED_HOLD_CATEGORY

    _sync(db, [anchor, _t("H1", date(2026, 11, 5), "-250.00", "Lakeside Auctions")])  # posted under the same id
    row = db.get(Transaction, "fake-H1")
    assert (row.category, row.category_group, row.category_source) == ("Car Auctions", "Auto & Transport", "manual")
    assert row.notes == "bid deposit" and row.pending is False


def test_a_category_set_by_hand_on_the_pending_row_carries_to_the_posted_one(card):
    db = card
    anchor = _t("A1", date(2026, 11, 10), "-30.00", "Corner Bakery")
    _sync(db, [anchor, _t("P1", date(2026, 11, 3), "-40.00", "Harbor Grill", pending=True)])
    row = db.get(Transaction, "fake-P1")
    row.category, row.category_group, row.category_source = "Gifts", "Gifts & Donations", "manual"
    db.commit()

    _sync(db, [anchor, _t("P1-posted", date(2026, 11, 4), "-48.00", "Harbor Grill")])  # tip added when it posted

    posted = db.get(Transaction, "fake-P1-posted")
    assert (posted.category, posted.category_source) == ("Gifts", "manual")
    assert db.get(Transaction, "fake-P1").category == RELEASED_HOLD_CATEGORY


@pytest.mark.parametrize("case", ["near_window_start", "account_sent_nothing", "warning_names_the_bank",
                                  "warning_names_no_account", "no_window", "posted_row_missing"])
def test_nothing_is_marked_when_the_fetch_cannot_vouch_for_it(card, case):
    db = card
    anchor = _t("A1", date(2026, 11, 10), "-30.00", "Corner Bakery")
    first_day = date(2026, 10, 2) if case == "near_window_start" else date(2026, 11, 2)
    _sync(db, [anchor, _t("H1", first_day, "-250.00", "Lakeside Auctions", pending=case != "posted_row_missing")])

    kwargs = {}
    txns = [anchor]
    if case == "account_sent_nothing":
        txns = []
    elif case == "warning_names_the_bank":
        kwargs["warnings"] = ["Connection to Example Bank may need attention"]
    elif case == "warning_names_no_account":
        kwargs["warnings"] = ["Something went wrong upstream"]
    elif case == "no_window":
        kwargs["window_start"] = None
    _sync(db, txns, **kwargs)
    assert db.get(Transaction, "fake-H1").category != RELEASED_HOLD_CATEGORY


def test_a_warning_about_an_account_tallied_does_not_sync_does_not_block_the_others(card):
    db = card
    anchor = _t("A1", date(2026, 11, 10), "-30.00", "Corner Bakery")
    other = ProviderAccount(id="OTHER", name="Store Card", institution="Other Lender", kind="credit_card")
    _sync(db, [anchor, _t("H1", date(2026, 11, 2), "-250.00", "Lakeside Auctions", pending=True)], extra_accounts=[other])
    _sync(db, [anchor], warnings=["Connection to Other Lender may need attention"], extra_accounts=[other])
    assert db.get(Transaction, "fake-H1").category == RELEASED_HOLD_CATEGORY


def test_a_category_given_by_hand_to_a_marked_row_stays(card):
    db = card
    anchor = _t("A1", date(2026, 11, 10), "-30.00", "Corner Bakery")
    _sync(db, [anchor, _t("H1", date(2026, 11, 2), "-250.00", "Lakeside Auctions", pending=True)])
    _sync(db, [anchor])
    row = db.get(Transaction, "fake-H1")
    assert row.category == RELEASED_HOLD_CATEGORY
    row.category, row.category_group, row.category_source = "Hobbies", "Entertainment", "manual"  # it was a real charge after all
    db.commit()

    _sync(db, [anchor])
    row = db.get(Transaction, "fake-H1")
    assert (row.category, row.category_source) == ("Hobbies", "manual")


class _FakeResponse:
    def __init__(self, status, payload, headers=None):
        self.status, self._payload, self.headers = status, payload, headers or {}

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, response):
        self.response = response

    def get(self, *_a, **_kw):
        return self.response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.parametrize("status,payload,error", [
    (307, {"x-api-message": ["Response not ready yet."], "accounts": [], "errors": []}, "not finished preparing"),
    (200, {"accounts": [], "errors": []}, None),
])
def test_a_simplefin_answer_that_is_not_ready_fails_the_fetch_instead_of_syncing_nothing(status, payload, error):
    """SYNC-HOLD-001: SimpleFIN answers 307 'Response not ready yet' with no accounts while it gathers data."""
    from app.services.providers import simplefin
    from app.services.providers.base import ProviderError

    async def fake_session(url, what, timeout):
        return _FakeSession(_FakeResponse(status, payload))

    provider = simplefin.SimpleFinProvider()
    with patch.object(simplefin, "_pinned_session", fake_session), patch.object(simplefin, "POLL_MAX_SECONDS", 0):
        if error:
            with pytest.raises(ProviderError, match=error):
                asyncio.run(provider.fetch("https://user:pass@bridge.example.com/simplefin"))
        else:
            snap = asyncio.run(provider.fetch("https://user:pass@bridge.example.com/simplefin"))
            assert snap.accounts == [] and snap.window_start is not None
