"""FEED-WALLET-005: a WalletFeed feed that stops reaches the phone (BANK LINK DOWN) and the weekly recap.

Drives the real scheduled path (sync_all_tenants → report_wallet_feed → bank_link_health) and the real
webhook on SQLite; the clock is passed in or patched. Claudius Banks; all data invented.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.api import wallet_feed as wallet_feed_api
from app.models.account import Account
from app.models.simplefin_link import SimpleFinAccountConfig, SimpleFinLink
from app.models.sync_job import SyncJob
from app.models.tenant import Tenant
from app.models.transaction import Transaction
from app.models.wallet_feed import WalletFeedState
from app.services import bank_link_health, sync_scheduler, wallet_feed
from app.services.providers.base import ProviderAccount, ProviderSnapshot
from app.services.providers.simplefin import SimpleFinProvider
from app.services.recap_email import render
from app.services.weekly_recap import weekly_recap
from tests.walletfeed_samples import Phone, body, headers

SCHEMA = "tenant_test0001"
CARD = "simplefin-ACT-APPLE"
CHECKING = "cb-checking"
# Twenty days ago at 06:00 UTC: the connection. The recap's own "today" sees the same history.
T0 = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)).replace(hour=6, minute=0, second=0, microsecond=0)
D = timedelta(days=1)


@pytest.fixture
def feed(db_session, client):
    wallet_feed_api.feed_limiter._requests.clear()
    db_session.add_all([
        Tenant(slug="claudius", display_name="Claudius Banks", schema_name=SCHEMA, is_active=True),
        Account(id=CARD, name="Apple Card", institution="Apple Card", account_type="credit_card", display_group="Credit Cards"),
        Account(id=CHECKING, name="Checking (...4521)", institution="Springfield Savings", account_type="cash", display_group="Cash"),
    ])
    db_session.flush()
    tenant = db_session.execute(select(Tenant)).scalar_one()
    _f, token = wallet_feed.connect(db_session, tenant.id, now=T0)
    db_session.commit()

    @contextmanager
    def same(schema, **_kw):
        assert schema == SCHEMA
        yield db_session

    with patch.object(wallet_feed_api, "tenant_session", same), patch.object(sync_scheduler, "tenant_session", same), \
         patch.object(sync_scheduler, "_get_tenant_schemas", lambda: [SCHEMA]), \
         patch.object(sync_scheduler, "refresh_company_stock", lambda schema: None):
        yield type("F", (), {"db": db_session, "client": client, "auth": f"Bearer {token}", "phone": Phone(seed=3)})


def deliver(f, event, when: datetime):
    with patch.object(wallet_feed, "_utcnow", lambda: when):
        r = f.client.post("/api/v1/wallet-feed/events", content=body(event), headers=headers(event, f.auth))
    assert r.status_code == 200, r.text


def purchase(f, when: datetime, amount=-6.75):
    p = f.phone
    deliver(f, p.created(p.txn(amount=amount, when=when.replace(tzinfo=timezone.utc))), when)


def scheduled(f, caplog, when: datetime, providers=()) -> list[str]:
    """One scheduled cycle at `when`; the BANK LINK lines it logged."""
    caplog.clear()
    with patch.object(sync_scheduler, "ALL_PROVIDERS", list(providers)), patch.object(sync_scheduler, "_utcnow", lambda: when), \
         patch.object(bank_link_health, "_utcnow", lambda: when), caplog.at_level(logging.INFO, logger="tallied.sync"):
        asyncio.run(sync_scheduler.sync_all_tenants())
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("BANK LINK")]


def test_a_new_feed_does_not_warn_and_a_silent_one_warns_once_weekly_and_recovers(feed, caplog):
    purchase(feed, T0 + timedelta(hours=1))  # day one: the card is adopted and delivers
    assert scheduled(feed, caplog, T0 + timedelta(hours=12)) == []
    assert scheduled(feed, caplog, T0 + 14 * D) == []  # 14 days is not more than 14
    out = scheduled(feed, caplog, T0 + 15 * D)
    since = T0.date().isoformat()
    assert out == [f"BANK LINK DOWN: Apple Card since {since}: purchases after {since} may be missing "
                   "because WalletFeed stopped sending; open WalletFeed on the iPhone"]
    assert "SimpleFIN" not in out[0] and "$" not in out[0]
    assert scheduled(feed, caplog, T0 + 15 * D + timedelta(minutes=5)) == []  # a restart does not repeat it
    assert scheduled(feed, caplog, T0 + 21 * D) == []
    assert scheduled(feed, caplog, T0 + 22 * D)[0].startswith("BANK LINK DOWN: Apple Card")  # weekly
    purchase(feed, T0 + 23 * D)
    assert scheduled(feed, caplog, T0 + 23 * D + timedelta(hours=1)) == ["BANK LINK RESTORED: Apple Card"]
    assert scheduled(feed, caplog, T0 + 24 * D) == []
    job = feed.db.execute(select(SyncJob).where(SyncJob.provider == "walletfeed").order_by(SyncJob.id.desc())).scalars().first()
    assert job.link_alerts[-1]["event"] == "restored"


def test_a_connected_feed_that_never_delivered_does_not_warn(feed, caplog):
    assert scheduled(feed, caplog, T0 + timedelta(hours=2)) == []
    assert feed.db.execute(select(SyncJob)).first() is None  # nothing to note, no row


def test_a_card_payment_the_feed_did_not_see(feed, caplog):
    purchase(feed, T0 + timedelta(hours=1))
    pay_day = T0 + 10 * D
    db = feed.db
    db.add_all([
        Transaction(id="cb-pay-1", account_id=CHECKING, date=pay_day.date(), amount=Decimal("-512.40"),
                    merchant="APPLECARD GSBANK PAYMENT", category="Credit Card Payment", category_group="Transfers"),
        Transaction(id="cb-pay-2", account_id=CHECKING, date=pay_day.date(), amount=Decimal("-300"),
                    merchant="Chase Card Autopay", category="Credit Card Payment", category_group="Transfers"),
        Transaction(id="cb-pay-0", account_id=CHECKING, date=(T0 - 3 * D).date(), amount=Decimal("-75"),
                    merchant="APPLECARD GSBANK PAYMENT", category="Credit Card Payment", category_group="Transfers"),
    ])
    db.commit()
    purchase(feed, pay_day + 2 * D)  # the feed is alive, but the payment is not on the card
    assert scheduled(feed, caplog, pay_day + 4 * D) == []  # within 5 days
    out = scheduled(feed, caplog, pay_day + 6 * D)
    assert out and out[0].startswith(f"BANK LINK DOWN: Apple Card since {pay_day.date().isoformat()}:")
    assert out[0].endswith("open WalletFeed on the iPhone")
    # WalletFeed catches up: the payment arrives on the card (positive, FinanceKit type transfer).
    p = feed.phone
    credit = p.txn(amount=512.4, when=(pay_day + D).replace(tzinfo=timezone.utc), merchant="Payment", category=None,
                   mcc=None, ftype="transfer")
    deliver(feed, p.created(credit), pay_day + 7 * D)
    assert db.get(Transaction, "walletfeed-" + credit["id"]).category == "Credit Card Payment"
    assert scheduled(feed, caplog, pay_day + 7 * D + timedelta(hours=1)) == ["BANK LINK RESTORED: Apple Card"]


def test_names_card_needs_every_significant_word():
    assert bank_link_health.names_card("APPLECARD GSBANK PAYMENT", "Apple Card")
    assert bank_link_health.names_card("Apple Card Payment", "Apple Card")
    assert not bank_link_health.names_card("Chase Card Autopay", "Apple Card")
    assert not bank_link_health.names_card("APPLE.COM/BILL", "Apple Card")


def test_the_recap_says_the_feed_stopped_and_how_to_fix_it(feed, caplog):
    purchase(feed, T0 + timedelta(hours=1))
    db = feed.db
    state = db.execute(select(WalletFeedState)).scalar_one()
    now = T0 + 20 * D
    scheduled(feed, caplog, now)
    today = now.date()
    with patch.object(bank_link_health, "_utcnow", lambda: now):
        r = weekly_recap(db, today, today - timedelta(days=(today.weekday() + 1) % 7))
    assert r["link_problems"] and not r["spending_complete"]
    p = r["link_problems"][0]
    assert p["kind"] == "card feed" and "WalletFeed on the iPhone" in p["message"] and "SimpleFIN" not in p["message"]
    mail = render(r, "https://x")
    assert "A bank or card feed is down" in mail["html"]
    assert state.last_event_at is not None


def test_taking_over_from_simplefin_closes_its_down_episode_silently(feed, caplog):
    db = feed.db
    link = SimpleFinLink(access_url="https://user:pass@bridge.example.com/simplefin")
    db.add(link)
    db.flush()
    db.add(SimpleFinAccountConfig(simplefin_link_id=link.id, simplefin_account_id="ACT-APPLE", account_name="Apple Card",
                                  institution="Apple Card", account_type="credit_card", sync_balances=True,
                                  sync_transactions=True, local_account_id=CARD))
    db.commit()
    warning = "Connection to Apple Card may need attention. Auth required"

    async def fake_fetch(self, credential):
        return ProviderSnapshot(warnings=[warning], accounts=[ProviderAccount(
            id="ACT-APPLE", name="Apple Card", institution="Apple Card", kind="credit_card", balance=Decimal("-200"),
            balance_date=(T0 - 9 * D).date())])

    with patch.object(SimpleFinProvider, "fetch", fake_fetch):
        assert scheduled(feed, caplog, T0 - 8 * D, ["simplefin"]) == []
        down = scheduled(feed, caplog, T0 - 7 * D, ["simplefin"])
        assert down and down[0].startswith("BANK LINK DOWN: Apple Card") and "SimpleFIN" in down[0]
        purchase(feed, T0 - 6 * D)  # WalletFeed adopts the card: SimpleFIN is switched off for it
        assert db.execute(select(SimpleFinAccountConfig)).scalar_one().sync_balances is False
        assert scheduled(feed, caplog, T0 - 6 * D + timedelta(hours=12), ["simplefin"]) == []  # no RESTORED, no DOWN
    notes = [n for j in db.execute(select(SyncJob).where(SyncJob.provider == "simplefin")).scalars() for n in (j.link_alerts or [])]
    assert notes[-1]["event"] == "switched off"
    today = date.today()
    probs = bank_link_health.problems_in_week(db, today - timedelta(days=60), today)
    sf = [p for p in probs if p["kind"] == "bank link"]
    assert sf and sf[0]["still_down"] is False


def _moved_card(feed, *, second_account=False) -> None:
    """A card SimpleFIN stopped updating ten days before WalletFeed took it over at T0, noted as down."""
    db = feed.db
    link = SimpleFinLink(access_url="https://user:pass@bridge.example.com/simplefin")
    db.add(link)
    db.flush()
    db.add(SimpleFinAccountConfig(simplefin_link_id=link.id, simplefin_account_id="ACT-APPLE", account_name="Claudius",
                                  institution="Apple Card (Updated Monthly)", account_type="credit_card", sync_balances=True,
                                  sync_transactions=True, local_account_id=CARD))
    if second_account:  # another account at the same bank, which stays on SimpleFIN
        db.add(SimpleFinAccountConfig(simplefin_link_id=link.id, simplefin_account_id="ACT-SAVE", account_name="Savings",
                                      institution="Apple Card (Updated Monthly)", account_type="cash", sync_balances=True,
                                      sync_transactions=True))
    down = T0 - 10 * D
    db.add(SyncJob(provider="simplefin", status="succeeded", trigger="scheduled", started_at=down, finished_at=down, link_alerts=[
        {"key": "apple card (updated monthly)", "event": "down", "institution": "Apple Card (Updated Monthly)",
         "since": down.date().isoformat(), "last_transaction": None, "syncs_transactions": True}]))
    db.commit()


def _history(feed, oldest: datetime) -> None:
    p = feed.phone
    txns = [p.txn(amount=-12.5, when=w.replace(tzinfo=timezone.utc)) for w in (T0 - D, T0 - 8 * D, oldest)]
    for page in p.history(txns):
        deliver(feed, page, T0 + timedelta(hours=1))


def _bank_problems(feed, start: date, end: date) -> list[dict]:
    with patch.object(bank_link_health, "_utcnow", lambda: T0 + 2 * D):
        return [x for x in bank_link_health.problems_in_week(feed.db, start, end) if x["kind"] == "bank link"]


def test_the_recap_drops_a_simplefin_outage_that_walletfeed_history_filled_in(feed):
    _moved_card(feed)
    week = (T0 - 8 * D).date(), (T0 - 2 * D).date()
    purchase(feed, T0 + timedelta(minutes=30))  # taken over, but no history yet: still a gap
    assert _bank_problems(feed, *week)
    _history(feed, T0 - 40 * D)
    assert _bank_problems(feed, *week) == []
    with patch.object(bank_link_health, "_utcnow", lambda: T0 + 2 * D):
        r = weekly_recap(feed.db, week[1], week[0])
    assert r["link_problems"] == [] and r["spending_complete"]
    mail = render(r, "https://x")
    assert "feed is down" not in mail["html"] and "missing" not in mail["subject"]


def test_the_recap_keeps_the_outage_when_the_history_does_not_reach_that_week(feed):
    _moved_card(feed)
    _history(feed, T0 - 8 * D)  # WalletFeed only goes back to the 8th day before
    assert _bank_problems(feed, (T0 - 10 * D).date(), (T0 - 9 * D).date())


def test_the_recap_keeps_the_outage_of_another_account_at_that_bank(feed):
    _moved_card(feed, second_account=True)
    _history(feed, T0 - 40 * D)
    assert _bank_problems(feed, (T0 - 8 * D).date(), (T0 - 2 * D).date())


def test_the_scheduled_check_writes_rows_that_are_missing(feed, caplog):
    _history(feed, T0 - 40 * D)
    db = feed.db
    rows = db.execute(select(Transaction).where(Transaction.account_id == CARD)).scalars().all()
    assert len(rows) == 3
    gone = rows[0].id
    db.delete(rows[0])
    db.commit()
    scheduled(feed, caplog, T0 + timedelta(hours=12))
    assert db.get(Transaction, gone) is not None
    assert len(db.execute(select(Transaction).where(Transaction.account_id == CARD)).scalars().all()) == 3
    assert wallet_feed.restore_missing_rows(db) == 0


def test_a_wallet_name_with_a_non_breaking_space_is_stored_plainly(feed):
    event = feed.phone.account("account.updated")
    event["data"]["name"] = "Apple\u00a0Card"
    deliver(feed, event, T0 + timedelta(hours=1))
    assert [w.name for w in wallet_feed.fed_accounts(feed.db)] == ["Apple Card"]
