"""Transaction categorization by merchant rules (the sync provider sends no categories).

A rule matches on the merchant text (exact, prefix or contains, case-insensitive), optionally
only for one account type and one direction (money out or in). Rules are tried by priority,
then exact before prefix before contains, then longer patterns first.

A category the owner set by hand ("manual"), one confirmed from a receipt ("email") or one
identified from the owner's diary ("diary") is never overwritten. Rule-set categories, and WalletFeed's
fallback from its own category ("walletfeed", services/wallet_feed.py), are re-derived when the rules change.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.category_rule import CategoryRule
from app.models.transaction import Transaction

logger = logging.getLogger("tallied.categorize")

PROTECTED_SOURCES = ("manual", "email", "diary")  # the owner, a receipt, the owner's own records
REDERIVED_SOURCES = ("walletfeed",)  # a provider's own guess that a merchant rule should replace
_MATCH_ORDER = {"exact": 0, "prefix": 1, "contains": 2}


def _ordered(rules: Iterable[CategoryRule]) -> list[CategoryRule]:
    return sorted(rules, key=lambda r: (-(r.priority or 0), _MATCH_ORDER.get(r.match, 3), -len(r.pattern)))


def rule_matches(rule: CategoryRule, merchant: str | None, account_type: str | None, amount: float | None) -> bool:
    text = (merchant or "").strip().lower()
    pattern = rule.pattern.strip().lower()
    if not text or not pattern:
        return False
    if rule.account_type and rule.account_type != account_type:
        return False
    if rule.direction == "out" and not (amount is not None and amount < 0):
        return False
    if rule.direction == "in" and not (amount is not None and amount > 0):
        return False
    if rule.match == "exact":
        return text == pattern
    if rule.match == "prefix":
        return text.startswith(pattern)
    return pattern in text


def apply_rules(db: Session, transaction_ids: Iterable[str] | None = None, *, rederive: bool = False) -> int:
    """Categorize uncategorized transactions (and, with rederive, rule-set ones). Does not commit."""
    rules = _ordered(db.execute(select(CategoryRule)).scalars().all())
    if not rules:
        return 0
    stmt = select(Transaction)
    if transaction_ids is not None:
        ids = list(transaction_ids)
        if not ids:
            return 0
        stmt = stmt.where(Transaction.id.in_(ids))
    uncategorized = or_(Transaction.category.is_(None), Transaction.category == "")
    if rederive:
        stmt = stmt.where(or_(uncategorized, Transaction.category_source.like("rule:%"),
                              Transaction.category_source.in_(REDERIVED_SOURCES)))
    else:
        stmt = stmt.where(uncategorized)
    account_types = dict(db.execute(select(Account.id, Account.account_type)).all())
    changed = 0
    for txn in db.execute(stmt).scalars():
        if (txn.category_source or "") in PROTECTED_SOURCES:
            continue
        amount = float(txn.amount) if txn.amount is not None else None
        for rule in rules:
            if rule_matches(rule, txn.merchant, account_types.get(txn.account_id), amount):
                if (txn.category, txn.category_group) != (rule.category, rule.category_group):
                    changed += 1
                txn.category, txn.category_group = rule.category, rule.category_group
                txn.category_source = f"rule:{rule.source}"
                break
    db.flush()
    return changed


def canonical_group(db: Session, category: str | None, proposed: str | None) -> str | None:
    """One group per category: the group the rules give it (the most common one if they differ), else the
    group most transactions with it already have, else the one proposed. Keeps Home Improvement, say, from
    ending up under two groups because two writers spelled the group differently."""
    if not category:
        return proposed
    for model in (CategoryRule, Transaction):
        row = db.execute(
            select(model.category_group, func.count().label("n"))
            .where(model.category == category, model.category_group.is_not(None), model.category_group != "")
            .group_by(model.category_group).order_by(func.count().desc(), model.category_group).limit(1)
        ).first()
        if row is not None:
            return row[0]
    return proposed


def set_category(db: Session, txn: Transaction, category: str | None, category_group: str | None, source: str = "manual") -> None:
    """The owner's (or a receipt's) category; rules never overwrite it."""
    txn.category, txn.category_group = category, canonical_group(db, category, category_group)
    txn.category_source = source if category else None


def category_options(db: Session) -> list[tuple[str, str | None]]:
    """Every (category, group) in use by a transaction or a rule, sorted by group then name."""
    pairs = set(db.execute(select(Transaction.category, Transaction.category_group).where(Transaction.category.is_not(None))).all())
    pairs |= set(db.execute(select(CategoryRule.category, CategoryRule.category_group)).all())
    return sorted(pairs, key=lambda p: ((p[1] or ""), p[0]))


def add_rule(db: Session, *, pattern: str, match: str, category: str, category_group: str,
             account_type: str | None = None, direction: str | None = None, source: str = "manual",
             note: str | None = None, priority: int = 10) -> tuple[CategoryRule, int]:
    """Create a rule and re-derive every rule-set or uncategorized transaction. Does not commit."""
    if match not in _MATCH_ORDER:
        raise ValueError(f"match must be one of {sorted(_MATCH_ORDER)}")
    group = canonical_group(db, category.strip(), category_group.strip()) or category_group.strip()
    rule = CategoryRule(pattern=pattern.strip(), match=match, category=category.strip(),
                        category_group=group, account_type=account_type,
                        direction=direction, source=source, note=note, priority=priority)
    db.add(rule)
    db.flush()
    return rule, apply_rules(db, rederive=True)


# Rows a bank or card feed keeps sending: moving one to another day keeps the feed's date in bank_date.
FED_SOURCES = ("simplefin", "walletfeed")


def update_transaction(db: Session, txn: Transaction, changes: dict) -> Transaction:
    """Apply edits from the owner. A category chosen by hand is marked manual so rules leave it alone.
    Moving a synced row to another day keeps the bank's date in bank_date (the first time); moving it back to
    the bank's date clears it. Rows without a bank just change date."""
    if "date" in changes and changes["date"] is not None and txn.source in FED_SOURCES:
        bank = txn.bank_date or txn.date
        changes = {**changes, "bank_date": None if changes["date"] == bank else bank}
    category_changed = "category" in changes or "category_group" in changes
    if changes.get("category"):
        changes = {**changes, "category_group": canonical_group(db, changes["category"], changes.get("category_group"))}
    for key, value in changes.items():
        setattr(txn, key, value)
    if category_changed:
        txn.category_source = "manual" if txn.category else None
    db.flush()
    return txn
