"""Pending rows that never posted under their id: card holds that were released, or charges re-sent with a new id.

SimpleFIN sends a pending transaction with `posted: 0` and an id of its own. When the charge posts it
usually arrives under a new id, and the pending one simply stops being sent; a hold that is released
(an auction bid deposit, a hotel or fuel pre-authorization) stops being sent too. A row stored from a
pending transaction would otherwise stay forever and count twice, or count money that never left.

After a successful fetch, a stored row that was pending when last seen and that the provider no longer
sends is marked: category RELEASED_HOLD (excluded from spending and never income), the old category kept
in its notes. Nothing is deleted. Only rows the fetch covers are marked: the account came back with
transactions, no provider warning names its bank, and the row's date lies inside the window the fetch
reported on (RELEASE_MARGIN_DAYS inside the start, not after the newest row sent). If the id comes back,
the mark is undone. When the posted version arrived under a new id, a category the owner set by hand on the
pending row carries over to it.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.transaction import Transaction, bank_day, bank_day_column
from app.services.categorize import PROTECTED_SOURCES
from app.services.spending_rules import RELEASED_HOLD_CATEGORY

logger = logging.getLogger("tallied.released_holds")

RELEASED_HOLD = (RELEASED_HOLD_CATEGORY, "Transfers")
RELEASE_MARGIN_DAYS = 3  # rows this close to the start of the fetch window may have fallen out of it
TWIN_DAYS = 5            # the posted version is dated within this of the pending one
TWIN_AMOUNT_SHARE = 0.25  # and differs by at most this share (a tip added to a restaurant hold)
_MARKER = re.compile(r"^Released hold (\{.*\})$")


@dataclass
class FetchedAccount:
    """What one successful fetch said about one local account."""

    account_id: str
    institution: str
    name: str
    transaction_ids: set[str]
    dates: list[date] = field(default_factory=list)


def _source(provider: str) -> str:
    return f"{provider}:released"


def is_released(txn: Transaction) -> bool:
    return (txn.category_source or "").endswith(":released") and txn.category == RELEASED_HOLD[0]


def _names(institution: str, name: str) -> list[str]:
    return [w.strip().lower() for w in (institution, name) if w and len(w.strip()) >= 3]


def _named(names: list[str], warning: str) -> bool:
    return any(n in warning.lower() for n in names)


def covered_accounts(accounts: list[FetchedAccount], warnings: list[str],
                     upstream: list[tuple[str, str]] | None = None) -> list[FetchedAccount]:
    """Accounts whose rows this fetch can vouch for: they came back with transactions and no warning names
    their bank or name. A warning that names no upstream account at all (institution, name) blocks every one."""
    known = [_names(i, n) for i, n in (upstream or [(a.institution, a.name) for a in accounts])]
    if any(not any(_named(k, w) for k in known) for w in warnings):
        return []
    return [a for a in accounts
            if a.transaction_ids and a.dates and not any(_named(_names(a.institution, a.name), w) for w in warnings)]


def _note_with_marker(txn: Transaction) -> str:
    was = {"category": txn.category, "category_group": txn.category_group, "category_source": txn.category_source}
    line = "Released hold " + json.dumps(was, sort_keys=True)
    return f"{txn.notes}\n{line}" if txn.notes else line


def _split_marker(notes: str | None) -> tuple[dict | None, str | None]:
    if not notes:
        return None, notes
    kept, was = [], None
    for line in notes.split("\n"):
        m = _MARKER.match(line)
        if m and was is None:
            try:
                was = json.loads(m.group(1))
                continue
            except ValueError:
                logger.warning("Unreadable released-hold note kept as text: %r", line[:80])
        kept.append(line)
    return was, ("\n".join(kept) or None)


def restore(txn: Transaction) -> bool:
    """The provider sends this id again: undo the mark. Returns True when a mark was undone."""
    if not is_released(txn):
        return False
    was, notes = _split_marker(txn.notes)
    was = was or {}
    txn.category, txn.category_group = was.get("category"), was.get("category_group")
    txn.category_source = was.get("category_source")
    txn.notes = notes
    return True


def _twin(db: Session, txn: Transaction, fetched_ids: set[str]) -> Transaction | None:
    """The posted version of a pending row: one row on the same account, sent in this fetch, not pending,
    dated within TWIN_DAYS, same merchant, same sign and close in amount. None unless exactly one."""
    amount = Decimal(txn.amount or 0)
    merchant = (txn.merchant or "").strip().lower()
    rows = db.execute(select(Transaction).where(
        Transaction.account_id == txn.account_id, Transaction.id != txn.id, Transaction.id.in_(fetched_ids),
        bank_day_column() >= bank_day(txn) - timedelta(days=TWIN_DAYS),
        bank_day_column() <= bank_day(txn) + timedelta(days=TWIN_DAYS),
    )).scalars().all()
    found = [r for r in rows
             if not r.pending and (r.merchant or "").strip().lower() == merchant
             and Decimal(r.amount or 0) * amount > 0
             and abs(Decimal(r.amount) - amount) <= abs(amount) * Decimal(str(TWIN_AMOUNT_SHARE))]
    return found[0] if len(found) == 1 else None


def mark_released(db: Session, provider: str, accounts: list[FetchedAccount], warnings: list[str],
                  window_start: date | None, upstream: list[tuple[str, str]] | None = None) -> int:
    """Mark the pending rows this fetch no longer sends. Does not commit. Returns how many were marked.

    `upstream` is (institution, name) of every account the provider sent, configured or not, so a warning
    about an account Tallied does not sync does not block the others."""
    if window_start is None:
        return 0
    earliest = window_start + timedelta(days=RELEASE_MARGIN_DAYS)
    prefix = f"{provider}-"
    marked = 0
    for acct in covered_accounts(accounts, warnings, upstream):
        latest = max(acct.dates)
        if latest < earliest:
            continue
        rows = db.execute(select(Transaction).where(
            Transaction.account_id == acct.account_id, Transaction.pending.is_(True),
            Transaction.id.like(prefix + "%"), Transaction.id.notin_(acct.transaction_ids),
            bank_day_column() >= earliest, bank_day_column() <= latest,
        )).scalars().all()
        for txn in rows:
            # Marked before: leave it, also when the owner has since given it a category by hand.
            if is_released(txn) or _split_marker(txn.notes)[0] is not None:
                continue
            if (txn.category_source or "") in PROTECTED_SOURCES:
                twin = _twin(db, txn, acct.transaction_ids)
                if twin is not None and (twin.category_source or "") not in PROTECTED_SOURCES:
                    twin.category, twin.category_group = txn.category, txn.category_group
                    twin.category_source = txn.category_source
            txn.notes = _note_with_marker(txn)
            txn.category, txn.category_group = RELEASED_HOLD
            txn.category_source = _source(provider)
            marked += 1
    if marked:
        logger.info("%s: %d pending row(s) the provider stopped sending marked %r", provider, marked, RELEASED_HOLD[0])
    db.flush()
    return marked
