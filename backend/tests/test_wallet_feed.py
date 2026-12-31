"""FEED-WALLET-001..004: Apple Card from the iPhone through WalletFeed webhooks.

Every test posts real request bodies (tests/walletfeed_samples.py, built from the documented contract)
to POST /api/v1/wallet-feed/events through the app, on SQLite; only the tenant session is pointed at the
test session. Claudius Banks' Apple Card; all data invented.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.api import wallet_feed as wallet_feed_api
from app.config import settings
from app.middleware.rate_limit import invalid_api_key_limiter
from app.models.account import Account
from app.models.balance import BalanceSnapshot
from app.models.category_rule import CategoryRule
from app.models.simplefin_link import SimpleFinAccountConfig, SimpleFinLink
from app.models.tenant import Tenant
from app.models.transaction import Transaction
from app.models.wallet_feed import WalletAccount, WalletClaim, WalletEvent, WalletFeedState, WalletTransaction
from app.services import sync_scheduler, wallet_feed
from app.services.balances import latest_balances
from app.services.categorize import add_rule
from app.services.providers.base import ProviderAccount, ProviderSnapshot, ProviderTransaction
from app.services.providers.simplefin import SimpleFinProvider
from app.services.spending_rules import spending_filter
from tests.walletfeed_samples import (
    APPLE_CARD_ID,
    APPLE_CASH_ID,
    SAVINGS_ID,
    Phone,
    body,
    headers,
    interleave,
    new_signing_secret,
    scenario,
    spending_by_month,
)

SCHEMA = "tenant_test0001"
URL = "/api/v1/wallet-feed/events"
CARD = "simplefin-ACT-APPLE"  # Claudius' Apple Card as SimpleFIN created it


@contextmanager
def _same_session(db):
    @contextmanager
    def fake(schema, **_kw):
        assert schema == SCHEMA
        yield db
    with patch.object(wallet_feed_api, "tenant_session", fake), patch.object(sync_scheduler, "tenant_session", fake):
        yield


@pytest.fixture
def feed(db_session, client):
    wallet_feed_api.feed_limiter._requests.clear()
    invalid_api_key_limiter._requests.clear()
    tenant = Tenant(slug="claudius", display_name="Claudius Banks", schema_name=SCHEMA, is_active=True)
    db_session.add(tenant)
    db_session.flush()
    _f, token = wallet_feed.connect(db_session, tenant.id)
    db_session.commit()
    with _same_session(db_session):
        yield SimpleNamespace(token=token, auth=f"Bearer {token}", tenant=tenant, client=client, db=db_session,
                              phone=Phone(seed=1))


def send(f, event, auth: str | None = "default", **kw):
    auth = f.auth if auth == "default" else auth
    return f.client.post(URL, content=body(event), headers=headers(event, auth, **kw))


def ok(f, event):
    r = send(f, event)
    assert r.status_code == 200, r.text
    return r.json()["status"]


def card_account(db, *, simplefin: bool = True) -> Account:
    acct = Account(id=CARD, name="Apple Card", institution="Apple Card", account_type="credit_card",
                   display_group="Credit Cards", include_in_nw=True, is_active=True)
    db.add(acct)
    if simplefin:
        link = SimpleFinLink(access_url="https://user:pass@bridge.example.com/simplefin")
        db.add(link)
        db.flush()
        db.add(SimpleFinAccountConfig(simplefin_link_id=link.id, simplefin_account_id="ACT-APPLE", account_name="Apple Card",
                                      institution="Apple Card", account_type="credit_card", sync_balances=True,
                                      sync_transactions=True, local_account_id=CARD))
    db.commit()
    return acct


def rows(db, account_id=None):
    q = select(Transaction)
    if account_id:
        q = q.where(Transaction.account_id == account_id)
    return {t.id: t for t in db.execute(q).scalars()}


def wf_rows(db):
    return {k: v for k, v in rows(db).items() if k.startswith("walletfeed-")}


def at(days_ago: float, hour: int = 15) -> datetime:
    d = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return d.replace(hour=hour, minute=2, second=11, microsecond=0)


# ── Credential, transport, test events ──────────────────────────────────────

def test_send_test_changes_nothing_but_the_test_time(feed):
    p = feed.phone
    for kind in ("transaction.created", "transaction.updated", "transaction.deleted", "transaction.backfilled", "balance.updated"):
        assert ok(feed, p.test_event(kind)) == "test"
    db = feed.db
    state = db.execute(select(WalletFeedState)).scalar_one()
    assert state.last_test_at is not None and state.last_event_at is None
    assert db.execute(select(WalletAccount)).first() is None
    assert db.execute(select(WalletTransaction)).first() is None
    assert db.execute(select(WalletEvent)).first() is None
    assert rows(db) == {}
    assert db.execute(select(BalanceSnapshot)).first() is None


def test_missing_wrong_or_revoked_token_is_401_and_never_410(feed, caplog):
    p = feed.phone
    ev = p.created(p.purchase(at(1)))
    with caplog.at_level(logging.INFO):
        assert send(feed, ev, auth=None).status_code == 401
        assert send(feed, ev, auth="Bearer not-the-token").status_code == 401
        assert send(feed, ev, auth=feed.token).status_code == 401  # without "Bearer"
        # never from the URL
        r = feed.client.post(f"{URL}?token={feed.token}", content=body(ev), headers=headers(ev, None))
        assert r.status_code == 401
    ours = [r for r in caplog.records if r.name.startswith(("tallied", "app"))]  # not the test client's own log
    assert ours and all(feed.token not in r.getMessage() for r in ours)
    assert rows(feed.db) == {}
    wallet_feed.disconnect(feed.db, feed.tenant.id)
    feed.db.commit()
    assert send(feed, ev).status_code == 401  # revoked
    assert all(rec.levelno < logging.ERROR for rec in caplog.records)


def test_replacing_the_key_stops_the_old_one_and_status_never_shows_it(feed):
    p = feed.phone
    r = feed.client.post("/api/v1/wallet-feed/key")
    assert r.status_code == 200
    new_auth = r.json()["authorization"]
    assert new_auth.startswith("Bearer ") and len(new_auth) > 40
    assert send(feed, p.created(p.purchase(at(1)))).status_code == 401
    assert send(feed, p.created(p.purchase(at(1))), auth=new_auth).status_code == 200
    status = feed.client.get("/api/v1/wallet-feed/status").json()
    assert "authorization" not in status and new_auth.split()[1] not in str(status)
    assert status["url"].endswith("/api/v1/wallet-feed/events")


def test_connect_answers_the_authorization_once(db_session, client):
    db_session.add(Tenant(id=1, slug="c", display_name="C", schema_name=SCHEMA, is_active=True))
    db_session.commit()
    r = client.post("/api/v1/wallet-feed/connect")
    assert r.status_code == 200 and r.json()["connected"] and r.json()["authorization"].startswith("Bearer ")
    assert client.post("/api/v1/wallet-feed/connect").status_code == 409
    token = r.json()["authorization"].split()[1]
    from app.models.wallet_feed import WalletFeed
    stored = db_session.execute(select(WalletFeed)).scalar_one()
    assert stored.token_hash != token and token not in stored.token_hash and len(stored.token_hash) == 64


def test_signature_is_checked_once_a_secret_is_saved(feed):
    p = feed.phone
    secret = new_signing_secret()
    r = feed.client.put("/api/v1/wallet-feed/signing-secret", json={"secret": secret})
    assert r.status_code == 200 and r.json()["signing_secret_set"]
    ev = p.created(p.purchase(at(1)))
    assert send(feed, ev).status_code == 401  # signed with another key
    assert send(feed, ev, secret=secret, ts=int(time.time()) - 600).status_code == 401  # 10 minutes old
    assert send(feed, ev, secret=secret).status_code == 200
    assert feed.client.put("/api/v1/wallet-feed/signing-secret", json={"secret": "not-a-secret"}).status_code == 400


def test_body_size_limit_rate_limit_and_csrf(feed):
    p = feed.phone
    big = p.created(p.purchase(at(1)))
    big["data"]["description"] = "x" * (settings.wallet_feed_max_body_kb * 1024)
    assert send(feed, big).status_code == 413
    ev = p.created(p.purchase(at(1)))
    r = feed.client.post(URL, content=body(ev), headers={**headers(ev, feed.auth), "Origin": "https://evil.example"})
    assert r.status_code == 200  # the cross-origin check does not apply to a bearer-only webhook
    with patch.object(wallet_feed_api, "feed_limiter", wallet_feed_api.RateLimiter(requests_per_hour=2)):
        assert send(feed, p.created(p.purchase(at(1)))).status_code == 200
        assert send(feed, p.created(p.purchase(at(1)))).status_code == 200
        r = send(feed, p.created(p.purchase(at(1))))
        assert r.status_code == 429 and r.headers["Retry-After"]


def test_history_of_years_does_not_trip_the_rate_limit(feed):
    p = feed.phone
    txns = [p.purchase(at(d / 3)) for d in range(1, 5 * 365 * 3, 3)]  # five years, about 1,800 purchases
    for ev in p.history(txns):
        assert send(feed, ev).status_code == 200
    assert len(wf_rows(feed.db)) == len(txns)
    assert settings.wallet_feed_rate_limit_per_hour >= 20 * len(p.history(txns))


def test_a_failure_answers_503_so_walletfeed_retries(feed):
    from sqlalchemy.orm import Session

    p = feed.phone
    ev = p.created(p.purchase(at(1)))
    # A session on a savepoint, so the route's rollback undoes only its own work, as in production.
    inner = Session(bind=feed.db.connection(), join_transaction_mode="create_savepoint")

    @contextmanager
    def own_session(schema, **_kw):
        yield inner

    with patch.object(wallet_feed_api, "tenant_session", own_session):
        with patch.object(wallet_feed, "_finish", side_effect=RuntimeError("disk full")):
            r = send(feed, ev)
        assert r.status_code == 503 and r.headers["Retry-After"]
        assert inner.execute(select(WalletEvent)).first() is None  # nothing half-saved
        assert ok(feed, ev) == "applied"  # the retry (same id) is applied
    assert len(wf_rows(inner)) == 1
    inner.close()


def test_demo_mode_refuses_events(feed, monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    p = feed.phone
    r = send(feed, p.created(p.purchase(at(1))))
    assert r.status_code == 403
    assert rows(feed.db) == {}


def test_not_version_2_is_400(feed):
    p = feed.phone
    ev = p.created(p.purchase(at(1)))
    ev.pop("version")
    assert send(feed, ev).status_code == 400


# ── Every event type ──────────────────────────────────────────────────────────

def test_every_event_type(feed):
    p, db = feed.phone, feed.db
    assert ok(feed, p.account("account.added")) == "applied"
    wa = db.get(WalletAccount, APPLE_CARD_ID)
    assert wa.handling == "new" and wa.local_account_id == "walletfeed-account-" + APPLE_CARD_ID  # no card account yet
    acct = db.get(Account, wa.local_account_id)
    assert (acct.name, acct.account_type, acct.display_group) == ("Apple Card", "credit_card", "Credit Cards")

    t = p.txn(amount=-6.75, when=at(2), status="pending")
    ok(feed, p.created(t))
    row = db.get(Transaction, "walletfeed-" + t["id"])
    assert row.amount == Decimal("-6.75") and row.merchant == "Blue Bottle Coffee" and row.source == "walletfeed"
    assert (row.category, row.category_source) == ("Restaurants", "walletfeed")

    t2 = {**t, "status": "posted", "wallet_status": "booked", "amount": -8.25}
    ok(feed, p.updated(t2))
    assert db.get(Transaction, "walletfeed-" + t["id"]).amount == Decimal("-8.25")

    d = p.txn(amount=-40, when=at(1), status="pending", merchant="Shell", category="fuel", mcc="5541")
    ok(feed, p.created(d))
    ok(feed, p.deleted(d["id"], "rejected"))  # declined
    assert db.get(Transaction, "walletfeed-" + d["id"]) is None

    page = [p.purchase(at(30 + i)) for i in range(3)]
    ok(feed, p.backfilled(page, run="RUN-1", has_more=False, source="catch_up"))
    assert all(db.get(Transaction, "walletfeed-" + x["id"]) for x in page)

    ok(feed, p.balance(-1243.18, as_of=at(0, hour=8)))
    snap = db.execute(select(BalanceSnapshot).where(BalanceSnapshot.account_id == wa.local_account_id)).scalar_one()
    assert snap.balance == Decimal("-1243.18") and snap.source == "walletfeed"

    ok(feed, p.account("account.updated"))
    ok(feed, p.account_removed(APPLE_CARD_ID))
    assert db.get(WalletAccount, APPLE_CARD_ID).removed_at is not None
    assert ok(feed, p.envelope("statement.ready", {"id": "X"})) == "ignored"  # a future type
    assert db.execute(select(WalletFeedState)).scalar_one().last_event_at is not None


def test_a_repeated_event_is_skipped(feed):
    p, db = feed.phone, feed.db
    t = p.purchase(at(3))
    ev = p.created(t)
    assert ok(feed, ev) == "applied"
    row = db.get(Transaction, "walletfeed-" + t["id"])
    row.notes = "checked"
    db.commit()
    assert ok(feed, ev) == "duplicate"
    assert db.execute(select(WalletEvent)).scalars().all()[0].id == ev["id"]
    assert len(wf_rows(db)) == 1


def test_an_older_version_does_not_overwrite_a_newer_one(feed):
    p, db = feed.phone, feed.db
    t = p.txn(amount=-20, when=at(4), status="pending")
    old = p.created(t)
    new = p.updated({**t, "status": "posted", "amount": -24.5})
    ok(feed, new)
    ok(feed, old)  # arrives late
    assert db.get(Transaction, "walletfeed-" + t["id"]).amount == Decimal("-24.5")
    assert db.get(WalletTransaction, t["id"]).status == "posted"


def test_a_late_event_does_not_bring_a_deleted_transaction_back(feed):
    p, db = feed.phone, feed.db
    t = p.purchase(at(5))
    created, deleted = p.created(t), p.deleted(t["id"], "removed")
    later = p.updated({**t, "amount": -1})
    ok(feed, deleted)  # unknown id: a tombstone
    ok(feed, created)
    ok(feed, later)
    assert db.get(Transaction, "walletfeed-" + t["id"]) is None
    t2 = p.purchase(at(5))
    ok(feed, p.created(t2))
    ok(feed, p.deleted(t2["id"], "rejected"))
    ok(feed, p.updated(t2))
    assert db.get(Transaction, "walletfeed-" + t2["id"]) is None


def test_the_date_is_the_purchase_day_in_the_household_time_zone(feed, monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    monkeypatch.setenv("TZ", "EST5EDT,M3.2.0,M11.1.0")  # POSIX rule: needs no tz database
    time.tzset()
    try:
        p, db = feed.phone, feed.db
        t = p.txn(amount=-12, when=datetime(2026, 3, 1, 3, 30, tzinfo=timezone.utc), status="pending")
        ok(feed, p.created(t))
        assert db.get(Transaction, "walletfeed-" + t["id"]).date == date(2026, 2, 28)
        posted = {**t, "status": "posted", "posted_at": "2026-03-02T08:00:00Z"}
        ok(feed, p.updated(posted))
        assert db.get(Transaction, "walletfeed-" + t["id"]).date == date(2026, 2, 28)  # stable when it posts
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


# ── Money meaning ────────────────────────────────────────────────────────────

def _spent(db, account_id, start=None, end=None) -> Decimal:
    q = spending_filter(select(Transaction.amount).where(Transaction.account_id == account_id))
    if start:
        q = q.where(Transaction.date >= start, Transaction.date <= end)
    return -sum(db.execute(q).scalars(), Decimal(0))


def test_refunds_net_spending_and_card_payments_are_neither_spending_nor_income(feed):
    p, db = feed.phone, feed.db
    buy = p.txn(amount=-120, when=at(10), merchant="Nike", category="shopping", mcc="5661")
    refund = p.txn(amount=120 - 30, when=at(8), merchant="Nike", category=None, mcc=None, ftype="refund")
    payment = p.txn(amount=900, when=at(6), merchant="Payment", description="ACH Deposit Internet Transfer",
                    category=None, mcc=None, ftype="transfer")
    bill = p.txn(amount=250, when=at(5), merchant="Payment", category=None, mcc=None, ftype="billPayment")
    for t in (buy, refund, payment, bill):
        ok(feed, p.created(t))
    local = db.get(WalletAccount, APPLE_CARD_ID).local_account_id
    assert _spent(db, local) == Decimal("30")
    for t in (payment, bill):
        row = db.get(Transaction, "walletfeed-" + t["id"])
        assert (row.category, row.category_group, row.category_source) == ("Credit Card Payment", "Transfers", "walletfeed:payment")
    assert db.get(Transaction, "walletfeed-" + refund["id"]).category == "Clothing"  # the merchant's purchase
    from app.services.weekly_recap import weekly_recap
    week = weekly_recap(db, date.today(), None)
    assert week["income"] == 0


def test_merchant_rules_come_first_and_a_new_rule_replaces_walletfeeds_guess(feed):
    p, db = feed.phone, feed.db
    db.add(CategoryRule(pattern="trader joe", match="contains", category="Groceries (TJ)", category_group="Food & Dining",
                        source="manual", priority=10))
    db.commit()
    tj = p.txn(amount=-74, when=at(3), merchant="Trader Joe's", category="groceries", mcc="5411")
    uber = p.txn(amount=-23, when=at(3), merchant="Uber", category="transport", mcc="4121")
    ok(feed, p.created(tj))
    ok(feed, p.created(uber))
    assert db.get(Transaction, "walletfeed-" + tj["id"]).category_source == "rule:manual"
    row = db.get(Transaction, "walletfeed-" + uber["id"])
    assert (row.category, row.category_source) == ("Taxi & Rideshare", "walletfeed")
    add_rule(db, pattern="uber", match="contains", category="Commute", category_group="Auto & Transport")
    db.commit()
    assert db.get(Transaction, "walletfeed-" + uber["id"]).category == "Commute"


def test_apple_cash_withdrawals_are_transfers_and_daily_cash_is_a_reward(feed):
    """FEED-WALLET-006: money moved from Apple Cash to the bank is a transfer; Daily Cash is a reward, not pay."""
    p, db = feed.phone, feed.db
    out = p.txn(amount=-40, when=at(4), merchant="Withdrawal", category="other", mcc=None, ftype="withdrawal", account_id=APPLE_CASH_ID)
    daily = p.txn(amount=1.12, when=at(3), merchant="Deposit", category="other", mcc=None, ftype="deposit", account_id=APPLE_CASH_ID)
    for t in (out, daily):
        t["merchant_name"] = None
        ok(feed, p.created(t))
    assert feed.client.put(f"/api/v1/wallet-feed/accounts/{APPLE_CASH_ID}", json={"handling": "new"}).status_code == 200
    got = {t["id"]: db.get(Transaction, "walletfeed-" + t["id"]) for t in (out, daily)}
    assert (got[out["id"]].category, got[out["id"]].category_group) == ("Transfer", "Transfers")
    assert (got[daily["id"]].category, got[daily["id"]].category_group) == ("Rewards", "Income")
    local = "walletfeed-account-" + APPLE_CASH_ID
    assert _spent(db, local) == Decimal("0")


@pytest.mark.parametrize("merchant,category,mcc,expected", [
    ("Springfield Food Bank", "services", "8398", ("Donations", "Gifts & Donations")),
    ("Oak Street Auto Parts", "shopping", "5533", ("Vehicle Parts", "Auto & Transport")),
    ("Metro Transit", "travel", "4111", ("Public Transit", "Auto & Transport")),
    ("Downtown Parking", "transport", "7523", ("Parking", "Auto & Transport")),
    ("Notes App", "subscriptions", "5817", ("Software & AI", "Software & Subscriptions")),
    ("Trail Maps Pro", "shopping", "5734", ("Software & AI", "Software & Subscriptions")),
    ("Septic Services Co", "services", "7349", ("Home Services", "Housing")),
    ("Back Clinic", "health", "8049", ("Medical", "Health")),
    ("Corner Pharmacy", "health", "5912", ("Pharmacy", "Health")),
    ("Hardware Barn", "shopping", "5251", ("Home Improvement", "Housing")),
])
def test_merchant_codes_pick_the_category_the_household_uses(feed, merchant, category, mcc, expected):
    """FEED-WALLET-006: charities are donations, auto parts are vehicle parts, transit, parking and apps
    are not shopping or streaming, and each category lands in the one group the household uses."""
    p, db = feed.phone, feed.db
    t = p.txn(amount=-42, when=at(2), merchant=merchant, category=category, mcc=mcc)
    ok(feed, p.created(t))
    row = db.get(Transaction, "walletfeed-" + t["id"])
    assert (row.category, row.category_group, row.category_source) == (*expected, "walletfeed")


def test_rederiving_fixes_rows_categorized_by_the_old_maps_and_leaves_the_rest(feed):
    """FEED-WALLET-006: wallet_feed.rederive_categories re-runs rules and the maps over WalletFeed's own guesses."""
    p, db = feed.phone, feed.db
    gift = p.txn(amount=-25, when=at(9), merchant="Springfield Food Bank", category="services", mcc="8398")
    parts = p.txn(amount=-60, when=at(8), merchant="Oak Street Auto Parts", category="shopping", mcc="5533")
    mine = p.txn(amount=-18, when=at(7), merchant="Oak Street Auto Parts", category="shopping", mcc="5533")
    for t in (gift, parts, mine):
        ok(feed, p.created(t))
    old = {gift["id"]: ("Home Services", "Home", "walletfeed"), parts["id"]: ("Shopping", "Shopping", "walletfeed"),
           mine["id"]: ("Hobbies", "Shopping", "manual")}
    for tid, (c, g, src) in old.items():   # what the maps used to say, and one the owner set by hand
        row = db.get(Transaction, "walletfeed-" + tid)
        row.category, row.category_group, row.category_source = c, g, src
    db.commit()
    assert wallet_feed.rederive_categories(db) == 2
    db.commit()
    got = {tid: (r.category, r.category_group) for tid in old for r in [db.get(Transaction, "walletfeed-" + tid)]}
    assert got == {gift["id"]: ("Donations", "Gifts & Donations"), parts["id"]: ("Vehicle Parts", "Auto & Transport"),
                   mine["id"]: ("Hobbies", "Shopping")}


# ── Which account, and taking over from SimpleFIN ────────────────────────────

def _simplefin_sync(db, accounts: list[ProviderAccount]):
    async def fake_fetch(self, credential):
        return ProviderSnapshot(accounts=accounts)
    with patch.object(SimpleFinProvider, "fetch", fake_fetch):
        return asyncio.run(sync_scheduler.sync_tenant(SCHEMA, "simplefin"))


def test_apple_card_adopts_the_simplefin_card_and_simplefin_never_writes_to_it_again(feed):
    p, db = feed.phone, feed.db
    card_account(db)
    db.add(Transaction(id="simplefin-TRN-1", account_id=CARD, date=at(40).date(), amount=Decimal("-55.10"),
                       merchant="TARGET", source="simplefin", category="Shopping", category_group="Shopping",
                       category_source="rule:research"))
    db.commit()
    ok(feed, p.created(p.purchase(at(1))))
    wa = db.get(WalletAccount, APPLE_CARD_ID)
    assert (wa.handling, wa.local_account_id, wa.handling_set_by) == ("existing", CARD, "auto")
    cfg = db.execute(select(SimpleFinAccountConfig)).scalar_one()
    assert (cfg.sync_balances, cfg.sync_transactions) == (False, False)
    before = set(rows(db))

    # SimpleFIN's next sync (its config was switched off), then a reconnect under a new id, then a
    # /connect that configured the new id again with balances on: never a row or balance for the card.
    txn = ProviderTransaction(id="TRN-9", date=at(0).date(), amount=Decimal("-9.99"), merchant="APPLE.COM/BILL")
    _simplefin_sync(db, [ProviderAccount(id="ACT-APPLE", name="Apple Card", institution="Apple Card", kind="credit_card",
                                         balance=Decimal("-500"), balance_date=at(0).date(), transactions=[txn])])
    _simplefin_sync(db, [ProviderAccount(id="ACT-NEW", name="Apple Card", institution="Apple Card", kind="credit_card",
                                         balance=Decimal("-500"), balance_date=at(0).date(), transactions=[txn])])
    assert db.execute(select(SimpleFinAccountConfig)).scalar_one().simplefin_account_id == "ACT-NEW"  # adopted, still off
    link = db.execute(select(SimpleFinLink)).scalar_one()
    db.add(SimpleFinAccountConfig(simplefin_link_id=link.id, simplefin_account_id="ACT-NEWER", account_name="Apple Card",
                                  institution="Apple Card", account_type="credit_card", sync_balances=True,
                                  sync_transactions=True))
    db.commit()
    _simplefin_sync(db, [ProviderAccount(id="ACT-NEWER", name="Apple Card", institution="Apple Card", kind="credit_card",
                                         balance=Decimal("-500"), balance_date=at(0).date(), transactions=[txn])])
    assert set(rows(db)) == before
    assert db.execute(select(BalanceSnapshot).where(BalanceSnapshot.source == "simplefin")).first() is None
    assert db.get(Account, "simplefin-ACT-NEWER") is None
    newer = db.execute(select(SimpleFinAccountConfig).where(SimpleFinAccountConfig.simplefin_account_id == "ACT-NEWER")).scalar_one()
    assert (newer.sync_balances, newer.sync_transactions) == (False, False)


def test_two_matching_card_accounts_wait_for_a_choice(feed):
    p, db = feed.phone, feed.db
    for i in (1, 2):
        db.add(Account(id=f"card-{i}", name=f"Apple Card {i}", account_type="credit_card", display_group="Credit Cards"))
    db.commit()
    t = p.purchase(at(1))
    ok(feed, p.created(t))
    assert db.get(WalletAccount, APPLE_CARD_ID).handling == "undecided"
    assert wf_rows(db) == {}
    r = feed.client.put(f"/api/v1/wallet-feed/accounts/{APPLE_CARD_ID}", json={"handling": "existing", "local_account_id": "card-2"})
    assert r.status_code == 200
    assert db.get(Transaction, "walletfeed-" + t["id"]).account_id == "card-2"


def test_apple_cash_and_savings_are_not_imported_until_chosen(feed):
    p, db = feed.phone, feed.db
    cash = p.txn(amount=-25, when=at(3), merchant="Alex", category=None, mcc=None, ftype="transfer", account_id=APPLE_CASH_ID)
    sav = p.txn(amount=14.2, when=at(2), merchant="Interest", category=None, mcc=None, ftype="interest", account_id=SAVINGS_ID)
    ok(feed, p.created(cash))
    ok(feed, p.created(sav))
    ok(feed, p.balance(5012.48, as_of=at(0, hour=8), account_id=SAVINGS_ID))
    assert {w.id: w.handling for w in db.execute(select(WalletAccount)).scalars()} == {APPLE_CASH_ID: "undecided", SAVINGS_ID: "undecided"}
    assert rows(db) == {} and db.execute(select(BalanceSnapshot)).first() is None
    status = feed.client.get("/api/v1/wallet-feed/status").json()
    assert [a["handling"] for a in status["accounts"]] == ["undecided", "undecided"]

    r = feed.client.put(f"/api/v1/wallet-feed/accounts/{SAVINGS_ID}", json={"handling": "new"})
    assert r.status_code == 200
    local = "walletfeed-account-" + SAVINGS_ID
    row = db.get(Transaction, "walletfeed-" + sav["id"])
    assert row.account_id == local and (row.category, row.category_group) == ("Interest", "Income")
    assert db.execute(select(BalanceSnapshot.balance).where(BalanceSnapshot.account_id == local)).scalar_one() == Decimal("5012.48")
    assert db.get(Account, local).account_type == "cash"
    r = feed.client.put(f"/api/v1/wallet-feed/accounts/{APPLE_CASH_ID}", json={"handling": "ignored"})
    assert r.status_code == 200 and db.get(Transaction, "walletfeed-" + cash["id"]) is None


# ── Balances ─────────────────────────────────────────────────────────────────

def test_balances_honour_as_of_and_net_worth_reads_walletfeed_not_the_frozen_simplefin_one(feed):
    p, db = feed.phone, feed.db
    card_account(db)
    db.add(BalanceSnapshot(account_id=CARD, snapshot_date=at(20).date(), balance=Decimal("-300"), source="simplefin"))
    db.add(BalanceSnapshot(account_id=CARD, snapshot_date=at(0).date(), balance=Decimal("-310"), source="simplefin"))
    db.commit()
    newer, older = p.balance(-1243.18, as_of=at(0, hour=8)), p.balance(-999, as_of=at(1, hour=8))
    ok(feed, newer)
    ok(feed, older)  # older as_of: kept out
    assert db.get(WalletAccount, APPLE_CARD_ID).booked_amount == Decimal("-1243.18")
    nw = {b.account_id: b for b in latest_balances(db)}
    assert nw[CARD].balance == -1243.18  # same day as a SimpleFIN row: WalletFeed wins
    ok(feed, p.balance(None, as_of=at(0, hour=9)))  # null keeps what we have
    assert {b.account_id: b.balance for b in latest_balances(db)}[CARD] == -1243.18


# ── No double counting: history over existing SimpleFIN rows ────────────────

def _monthly(pairs) -> dict[str, Decimal]:
    out: dict[str, Decimal] = defaultdict(Decimal)
    for d, amount in pairs:
        out[d.strftime("%Y-%m")] += amount
    return dict(out)


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6])
def test_history_over_existing_simplefin_rows_in_any_order_counts_every_purchase_once(feed, seed):
    """Property: whatever order history pages and live events arrive in, every month's spending equals the
    truth set, every Wallet transaction has exactly one row, and every SimpleFIN row was taken over."""
    db = feed.db
    card_account(db)
    sc = scenario(seed)
    db.add_all([Transaction(id=r["id"], account_id=CARD, date=r["date"], amount=Decimal(str(r["amount"])),
                            merchant=r["merchant"], source="simplefin") for r in sc.simplefin])
    db.commit()
    for ev in interleave(sc, seed, any_order=seed % 3 != 0):
        assert send(feed, ev).status_code == 200
    got = rows(db, CARD)
    assert set(got) == {"walletfeed-" + tid for tid in sc.truth}  # no row lost, none twice, no SimpleFIN row left
    assert len(db.execute(select(WalletClaim)).scalars().all()) == len(sc.simplefin)
    for tid, t in sc.truth.items():
        assert got["walletfeed-" + tid].amount == Decimal(str(t["amount"]))
    spent = spending_filter(select(Transaction.date, Transaction.amount).where(Transaction.account_id == CARD))
    have = {k: float(round(v, 2)) for k, v in _monthly((d, -a) for d, a in db.execute(spent).all()).items()}
    assert have == spending_by_month(sc.truth)
    status = feed.client.get("/api/v1/wallet-feed/status").json()
    assert status["history"]["done"] and status["matched"] == len(sc.simplefin)
    assert status["accounts"][0]["leftovers"]["count"] == 0


def test_matching_is_the_same_in_any_order_and_one_to_one(feed):
    """Two equal charges on one day need two rows; a nearer row is preferred over a farther one."""
    p, db = feed.phone, feed.db
    card_account(db)
    d0 = at(30).date()
    for i, off in enumerate((0, 0, 4)):
        db.add(Transaction(id=f"simplefin-TRN-eq{i}", account_id=CARD, date=d0 + timedelta(days=off), amount=Decimal("-6.75"),
                           merchant="BLUE BOTTLE COFFEE", source="simplefin", category="Coffee Shops",
                           category_group="Food & Dining", category_source="manual" if i == 0 else None))
    db.commit()
    a = p.txn(amount=-6.75, when=at(30, hour=9))
    b = p.txn(amount=-6.75, when=at(30, hour=16))
    c = p.txn(amount=-6.75, when=at(26, hour=12))
    for ev in (p.created(c), p.created(a), p.created(b)):  # the far one first
        ok(feed, ev)
    claims = {cl.wallet_txn_id: cl.original_id for cl in db.execute(select(WalletClaim)).scalars()}
    assert claims[c["id"]] == "simplefin-TRN-eq2"
    assert {claims[a["id"]], claims[b["id"]]} == {"simplefin-TRN-eq0", "simplefin-TRN-eq1"}
    assert len(rows(db, CARD)) == 3
    assert all(r.category == "Coffee Shops" for r in rows(db, CARD).values())  # the rows' categories were kept


def test_a_reissued_charge_keeps_its_hand_set_category_in_either_order(feed):
    p, db = feed.phone, feed.db
    for first in ("deleted", "created"):
        old = p.purchase(at(9))
        ok(feed, p.created(old))
        row = db.get(Transaction, "walletfeed-" + old["id"])
        row.category, row.category_group, row.category_source = "Gifts", "Gifts & Donations", "manual"
        db.commit()
        new = {**old, "id": p.purchase(at(9))["id"]}
        evs = [p.deleted(old["id"], "removed"), p.created(new)]
        for ev in (evs if first == "deleted" else evs[::-1]):
            ok(feed, ev)
        assert db.get(Transaction, "walletfeed-" + old["id"]) is None
        got = db.get(Transaction, "walletfeed-" + new["id"])
        assert (got.category, got.category_source) == ("Gifts", "manual"), first


def test_leftover_simplefin_rows_are_reported_after_the_history_and_kept(feed):
    p, db = feed.phone, feed.db
    card_account(db)
    db.add(Transaction(id="simplefin-TRN-stray", account_id=CARD, date=at(20).date(), amount=Decimal("-19.99"),
                       merchant="PENDING HOLD", source="simplefin"))
    db.commit()
    txns = [p.purchase(at(d)) for d in (40, 30, 10)]
    evs = p.history(txns, page=2)
    for ev in evs[:-1]:
        ok(feed, ev)
    status = feed.client.get("/api/v1/wallet-feed/status").json()
    assert not status["history"]["done"] and status["accounts"][0]["leftovers"] is None
    ok(feed, evs[-1])
    status = feed.client.get("/api/v1/wallet-feed/status").json()
    assert status["history"]["done"] and status["accounts"][0]["leftovers"]["count"] == 1
    assert db.get(Transaction, "simplefin-TRN-stray") is not None
