"""A card balance the bank owes the owner (a credit) that the feed sends with the sign of a debt.

Some card feeds send the balance as a negative figure both when the owner owes it and when the card is in
credit (an overpayment or a refund after the card was paid off). Nothing in the feed tells the two apart, so
the owner says so: `mark_credit` records the figure the feed sends now (always positive) on the account and
stores today's balance as positive.

While the feed keeps sending that same figure, `stored_balance` returns it as a credit. The first time the
figure changes (a purchase, a payment, the credit refunded) the mark is removed, the feed's figure is stored
as it comes, and the sync job carries a warning ending in CREDIT_MARK_DROPPED_SUFFIX so the owner can look.
Nothing here guesses; it only keeps what the owner said for as long as it can still be true.
"""
from __future__ import annotations

import logging
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.balance import BalanceSnapshot
from app.services.bank_link_health import CREDIT_MARK_DROPPED_SUFFIX

logger = logging.getLogger("tallied.card_credit")

CARD_TYPES = ("credit_card",)


class CreditMarkError(ValueError):
    """The account cannot be marked (not a card, no balance, or a balance that is already a credit)."""


def _latest(db: Session, account_id: str) -> list[BalanceSnapshot]:
    """The snapshots on the account's newest balance date (one per source)."""
    newest = db.execute(select(BalanceSnapshot.snapshot_date).where(BalanceSnapshot.account_id == account_id)
                        .order_by(BalanceSnapshot.snapshot_date.desc()).limit(1)).scalar()
    if newest is None:
        return []
    return list(db.execute(select(BalanceSnapshot).where(
        BalanceSnapshot.account_id == account_id, BalanceSnapshot.snapshot_date == newest)).scalars())


def mark_credit(db: Session, account_id: str) -> Account:
    """The owner says the card's current balance is a credit. Does not commit."""
    account = db.get(Account, account_id)
    if account is None:
        raise CreditMarkError("Account not found")
    if account.account_type not in CARD_TYPES:
        raise CreditMarkError("Only a card balance can be marked as a credit")
    rows = _latest(db, account_id)
    owed = [r for r in rows if r.balance is not None and Decimal(r.balance) < 0]
    if not owed:
        raise CreditMarkError("The card's latest balance is not shown as owed, so there is nothing to mark")
    figure = abs(Decimal(owed[0].balance))
    account.credit_balance_mark = figure
    for r in owed:
        if abs(Decimal(r.balance)) == figure:
            r.balance = figure
    db.flush()
    logger.info("Card credit marked on %s", account_id)
    return account


def clear_credit(db: Session, account_id: str) -> Account:
    """Undo the mark: today's balance goes back to the sign the feed sent. Does not commit."""
    account = db.get(Account, account_id)
    if account is None:
        raise CreditMarkError("Account not found")
    figure = account.credit_balance_mark
    account.credit_balance_mark = None
    if figure is not None:
        for r in _latest(db, account_id):
            if r.balance is not None and Decimal(r.balance) == Decimal(figure):
                r.balance = -Decimal(figure)
    db.flush()
    return account


def stored_balance(account: Account, fed: Decimal, warnings: list[str]) -> Decimal:
    """The balance to store for a figure the feed sent. Keeps a marked credit while the figure is unchanged;
    removes the mark (and says so in `warnings`) as soon as it changes."""
    figure = account.credit_balance_mark
    if figure is None or fed is None:
        return fed
    if abs(Decimal(fed)) == Decimal(figure):
        return Decimal(figure)
    account.credit_balance_mark = None
    note = (f"{account.name}: the balance changed from a credit of {Decimal(figure):.2f} to {Decimal(fed):.2f}"
            f"{CREDIT_MARK_DROPPED_SUFFIX}")
    logger.warning(note)
    warnings.append(note)
    return fed
