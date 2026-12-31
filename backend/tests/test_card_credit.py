"""ACCT-CREDIT-001: a card credit the feed sends with a debt's sign, marked by the owner."""
import asyncio
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models.account import Account
from app.models.balance import BalanceSnapshot
from app.services import bank_link_health, card_credit, sync_scheduler
from app.services.providers.base import AccountSyncConfig, ProviderAccount, ProviderConnection, ProviderSnapshot


@pytest.fixture
def card(db_session):
    db_session.query(BalanceSnapshot).filter(BalanceSnapshot.account_id.in_(["fake-VISA", "chk"])).delete()
    db_session.query(Account).filter(Account.id.in_(["fake-VISA", "chk"])).delete()
    db_session.add(Account(id="fake-VISA", name="Rewards Visa", institution="Example Bank", account_type="credit_card",
                           display_group="Credit Cards", include_in_nw=True, is_active=True))
    db_session.add(Account(id="chk", name="Checking", account_type="cash", display_group="Cash", include_in_nw=True, is_active=True))
    db_session.add(BalanceSnapshot(account_id="fake-VISA", snapshot_date=date(2026, 11, 1), balance=Decimal("-120.55"), source="simplefin"))
    db_session.add(BalanceSnapshot(account_id="chk", snapshot_date=date(2026, 11, 1), balance=Decimal("900"), source="simplefin"))
    db_session.commit()
    yield db_session
    db_session.rollback()


def _sync(db, balance: str, day: date):
    connection = ProviderConnection(credential="secret", row=SimpleNamespace(last_synced_at=None), configs={
        "VISA": AccountSyncConfig(external_id="VISA", account_name="Rewards Visa", institution="Example Bank",
                                  account_type="credit_card", sync_balances=True, sync_transactions=False,
                                  local_account_id="fake-VISA", row=SimpleNamespace(local_account_id="fake-VISA"))})
    snapshot = ProviderSnapshot(accounts=[ProviderAccount(id="VISA", name="Rewards Visa", institution="Example Bank",
                                                          kind="credit_card", balance=Decimal(balance), balance_date=day)])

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


def _balance(db, day: date) -> Decimal:
    return db.query(BalanceSnapshot).filter_by(account_id="fake-VISA", snapshot_date=day).one().balance


def test_the_owner_marks_a_card_credit_and_net_worth_counts_it_as_money_owed_to_them(client, card):
    res = client.post("/api/v1/accounts/fake-VISA/credit-mark")
    assert res.status_code == 200, res.text
    assert res.json()["credit_balance_mark"] == 120.55
    assert _balance(card, date(2026, 11, 1)) == Decimal("120.55")
    assert client.get("/api/v1/snapshot").json()["net_worth"] == 1020.55

    assert client.post("/api/v1/accounts/chk/credit-mark").status_code == 400          # not a card
    assert client.post("/api/v1/accounts/nope/credit-mark").status_code == 404
    assert client.post("/api/v1/accounts/fake-VISA/credit-mark").status_code == 400    # already shown as a credit

    res = client.delete("/api/v1/accounts/fake-VISA/credit-mark")
    assert res.status_code == 200 and res.json()["credit_balance_mark"] is None
    assert _balance(card, date(2026, 11, 1)) == Decimal("-120.55")


def test_the_sync_keeps_the_credit_while_the_figure_holds_and_drops_the_mark_when_it_changes(client, card):
    card_credit.mark_credit(card, "fake-VISA")
    card.commit()

    result = _sync(card, "-120.55", date(2026, 11, 2))             # the feed still sends the same figure
    assert result["warnings"] == []
    assert _balance(card, date(2026, 11, 2)) == Decimal("120.55")
    assert card.get(Account, "fake-VISA").credit_balance_mark == Decimal("120.55")

    result = _sync(card, "-35.10", date(2026, 11, 3))              # a purchase: the figure moved
    assert _balance(card, date(2026, 11, 3)) == Decimal("-35.10")
    assert card.get(Account, "fake-VISA").credit_balance_mark is None
    assert result["warnings"] == [
        "Rewards Visa: the balance changed from a credit of 120.55 to -35.10; the mark that it is a credit was removed."]
    # The note is the scheduler's own, not the bank's: it never counts as the bank link being down.
    assert not bank_link_health._names_bank(result["warnings"], bank_link_health._norm("Rewards Visa"))

    _sync(card, "-120.55", date(2026, 11, 4))                       # the old figure again: no mark any more
    assert _balance(card, date(2026, 11, 4)) == Decimal("-120.55")
