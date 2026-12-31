"""TXN-BANKDATE-001: the owner can count a synced row on another day; syncs keep the bank's date beside it."""
import asyncio
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models.account import Account
from app.models.transaction import Transaction, set_bank_day
from app.services import sync_scheduler
from app.services.categorize import update_transaction
from app.services.providers.base import (
    AccountSyncConfig,
    ProviderAccount,
    ProviderConnection,
    ProviderSnapshot,
    ProviderTransaction,
)
from app.services.spending_rules import RELEASED_HOLD_CATEGORY


@pytest.fixture
def chk(db_session):
    db_session.query(Transaction).delete()
    db_session.query(Account).filter(Account.id == "fake-CHK").delete()
    db_session.add(Account(id="fake-CHK", name="Everyday Checking", account_type="cash", display_group="Cash",
                           include_in_nw=True, is_active=True))
    db_session.commit()
    yield db_session
    db_session.rollback()
    db_session.query(Transaction).delete()
    db_session.commit()


def _sync(db, txns, external_id="CHK"):
    cfg = SimpleNamespace(local_account_id="fake-CHK", simplefin_account_id="CHK")
    connection = ProviderConnection(credential="secret", row=SimpleNamespace(last_synced_at=None), configs={
        "CHK": AccountSyncConfig(external_id="CHK", account_name="Everyday Checking", institution="Springfield Savings",
                                 account_type="cash", sync_balances=False, sync_transactions=True,
                                 local_account_id="fake-CHK", row=cfg)})
    snapshot = ProviderSnapshot(accounts=[ProviderAccount(id=external_id, name="Everyday Checking", institution="Springfield Savings",
                                                          kind="checking", transactions=list(txns))],
                                window_start=date(2026, 11, 1))

    class FakeProvider:
        name = "fake"
        display_name = "Fake"

        def get_connection(self, _db):
            return connection

        async def fetch(self, _credential):
            return snapshot

        def rebind(self, c, new_id):
            c.row.simplefin_account_id = new_id
            c.external_id = new_id

    @contextmanager
    def fake_tenant_session(_schema):
        yield db

    with patch.object(sync_scheduler, "get_provider", lambda name: FakeProvider()), \
         patch.object(sync_scheduler, "tenant_session", fake_tenant_session):
        return asyncio.run(sync_scheduler.sync_tenant("tenant_test0001", "fake"))


REFUND = dict(date=date(2026, 12, 16), amount=Decimal("480.00"), merchant="Check Deposit")


def _moved(db):
    _sync(db, [ProviderTransaction(id="R1", **REFUND), ProviderTransaction(id="A1", date=date(2026, 12, 20), amount=Decimal("-12"), merchant="Corner Bakery")])
    row = db.get(Transaction, "fake-R1")
    row.source = "simplefin"   # a bank-fed row, as SimpleFIN writes it
    update_transaction(db, row, {"date": date(2026, 11, 27)})
    db.commit()
    return row


def test_a_moved_row_keeps_its_day_while_syncs_keep_updating_the_rest(client, chk):
    row = _moved(chk)
    assert (row.date, row.bank_date) == (date(2026, 11, 27), date(2026, 12, 16))
    assert client.get("/api/v1/transactions/fake-R1").json()["bank_date"] == "2026-12-16"

    _sync(chk, [ProviderTransaction(id="R1", date=date(2026, 12, 17), amount=Decimal("480.50"), merchant="Check Deposit", pending=True),
                ProviderTransaction(id="A1", date=date(2026, 12, 20), amount=Decimal("-12"), merchant="Corner Bakery")])
    row = chk.get(Transaction, "fake-R1")
    assert row.date == date(2026, 11, 27)                                   # the owner's day stays
    assert (row.bank_date, row.amount, row.pending) == (date(2026, 12, 17), Decimal("480.50"), True)   # the rest follows the bank
    assert chk.query(Transaction).filter(Transaction.amount == Decimal("480.50")).count() == 1


def test_a_reconnect_resending_the_row_under_a_new_id_does_not_add_a_second_copy(chk):
    _moved(chk)
    _sync(chk, [ProviderTransaction(id="R1-new", **REFUND)], external_id="CHK-new")   # bank re-linked: new ids
    rows = chk.query(Transaction).filter(Transaction.amount == REFUND["amount"]).all()
    assert [r.id for r in rows] == ["fake-R1-new"]
    assert (rows[0].date, rows[0].bank_date) == (date(2026, 11, 27), date(2026, 12, 16))


def test_moving_it_back_to_the_bank_date_clears_it_and_rows_without_a_bank_just_move(chk):
    row = _moved(chk)
    update_transaction(chk, row, {"date": date(2026, 12, 2)})                  # moved again: the bank's date is kept
    assert (row.date, row.bank_date) == (date(2026, 12, 2), date(2026, 12, 16))
    update_transaction(chk, row, {"date": date(2026, 12, 16)})                 # back on the bank's day
    assert (row.date, row.bank_date) == (date(2026, 12, 16), None)

    cash = Transaction(id="hand-1", account_id="fake-CHK", date=date(2026, 12, 5), amount=Decimal("-20"), merchant="Market",
                       source="manual", is_recurring=False)
    chk.add(cash)
    update_transaction(chk, cash, {"date": date(2026, 12, 6)})
    assert (cash.date, cash.bank_date) == (date(2026, 12, 6), None)

    synced = Transaction(id="x", date=date(2026, 12, 1), bank_date=date(2026, 12, 3))
    set_bank_day(synced, date(2026, 12, 1))                                    # the bank now agrees with the owner
    assert (synced.date, synced.bank_date) == (date(2026, 12, 1), None)


def test_released_hold_marking_judges_a_moved_row_by_the_bank_date(chk):
    _sync(chk, [ProviderTransaction(id="R1", pending=True, **REFUND),
                ProviderTransaction(id="A1", date=date(2026, 12, 20), amount=Decimal("-12"), merchant="Corner Bakery")])
    row = chk.get(Transaction, "fake-R1")
    row.source = "simplefin"
    update_transaction(chk, row, {"date": date(2026, 10, 1)})   # moved outside the fetch window, still sent
    chk.commit()
    _sync(chk, [ProviderTransaction(id="R1", pending=True, **REFUND),
                ProviderTransaction(id="A1", date=date(2026, 12, 20), amount=Decimal("-12"), merchant="Corner Bakery")])
    assert chk.get(Transaction, "fake-R1").category != RELEASED_HOLD_CATEGORY
    assert chk.get(Transaction, "fake-R1").date == date(2026, 10, 1)
