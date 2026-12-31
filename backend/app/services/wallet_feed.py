"""WalletFeed: Apple Card data from the iPhone's Wallet, delivered as webhooks (format version 2).

WalletFeed (an iPhone app) reads Apple Card, Apple Cash and Savings through FinanceKit and POSTs one
JSON event per change to `POST /api/v1/wallet-feed/events`. The contract is
https://walletfeed.app/docs/webhooks/ ; research notes are in docs/research/walletfeed.md.

Credential. Tallied makes a random 256-bit token; WalletFeed sends it as `Authorization: Bearer <token>`.
Only its HMAC is stored (public.wallet_feeds), so the tenant is found by hash. An optional Standard
Webhooks signing secret (WalletFeed's "Share Signing Secret") is stored encrypted; once set, every
event must also carry a valid signature.

Correctness. An event is applied and committed before the answer, in one transaction with its id, so a
repeat is skipped. Transactions are upserted by their Wallet UUID (local id `walletfeed-<UUID>`); an
event older than the one that last set a transaction is ignored, and a deleted transaction stays
deleted. `livemode: false` (Send Test, sample data) only records the test time.

Accounts. Each Wallet account seen gets a wallet_accounts row. A liability (Apple Card) whose name
matches exactly one credit-card account adopts it, so its history continues; with no match Tallied
creates the account; other accounts (Apple Cash, Savings) wait until the owner chooses in Settings,
and their transactions are kept so choosing imports them without a resend. Adopting an account that
a SimpleFIN config feeds switches that config off in the same transaction, and the scheduler keeps it
off after a reconnect (`blocked_simplefin_configs`).

No double counting. A WalletFeed transaction takes over an unclaimed non-WalletFeed row on the same
account with the same amount within MATCH_DAYS days instead of adding a second row (the row keeps a
category set by hand, by a receipt or by a rule). Which rows pair up is solved for all transactions of
that account and amount together (most pairs, then closest dates, then the best merchant match), so
the result does not depend on the order in which history pages and live events arrive; a pairing
that a later arrival improves is undone from the stored original values.

Money. Signs are WalletFeed's (purchases and owed balances negative). A positive transaction on a card
that is not a refund (FinanceKit type) is a card payment. Otherwise merchant rules come first, then a
fallback from WalletFeed's category and MCC to categories Tallied already uses (category_source
"walletfeed", which rules may re-derive). Dates are the purchase date in the household's time zone.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.models.account import Account
from app.models.simplefin_link import SimpleFinAccountConfig
from app.models.transaction import Transaction, bank_day, bank_day_column, set_bank_day
from app.models.wallet_feed import (
    WalletAccount,
    WalletClaim,
    WalletEvent,
    WalletFeed,
    WalletFeedState,
    WalletTransaction,
)
from app.services.balances import record_balance
from app.services.categorize import PROTECTED_SOURCES, apply_rules, canonical_group, category_options
from app.services.crypto import decrypt_secret, encrypt_secret
from app.services.providers.base import TYPE_TO_GROUP
from app.services.spending_rules import EXCLUDED_CATEGORIES

logger = logging.getLogger("tallied.walletfeed")

PROVIDER = "walletfeed"
SOURCE = "walletfeed"
TXN_PREFIX = "walletfeed-"
ACCOUNT_PREFIX = "walletfeed-account-"
CATEGORY_SOURCE = "walletfeed"  # fallback from WalletFeed's category/MCC; rules may re-derive it
PAYMENT_SOURCE = "walletfeed:payment"  # a payment to the card, from FinanceKit's type
IMPORTED = ("existing", "new")
HANDLINGS = ("existing", "new", "ignored", "undecided")
MATCH_DAYS = 5
CARRY_DAYS = 5
CARRY_WINDOW = timedelta(days=7)  # a reissued charge's new id arrives within this of the old one's removal
SIGNATURE_TOLERANCE_SECONDS = 300
FORMAT_VERSION = 2
CARD_PAYMENT = ("Credit Card Payment", "Transfers")
LOCK_KEY = 0x77616C6C6574  # serializes WalletFeed events (pg_advisory_xact_lock)

# FinanceKit TransactionType values (developer.apple.com/documentation/financekit/transactiontype) that
# put money back on a card without being a payment: they net spending like a refund.
CARD_CREDIT_TYPES = frozenset({"refund", "adjustment", "fee", "interest"})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ── Credential ────────────────────────────────────────────────────────────────

def hash_token(token: str) -> str:
    return hmac.new(settings.api_key_pepper.encode(), token.encode(), hashlib.sha256).hexdigest()


def bearer_token(header: str | None) -> str | None:
    """The token from `Authorization: Bearer <token>`, or None."""
    if not header:
        return None
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def resolve_feed(db: Session, authorization: str | None) -> WalletFeed | None:
    """The active connection the bearer token belongs to, or None (missing, wrong or revoked)."""
    token = bearer_token(authorization)
    if token is None:
        return None
    feed = db.execute(select(WalletFeed).where(WalletFeed.token_hash == hash_token(token))).scalar_one_or_none()
    if feed is None or feed.revoked_at is not None:
        return None
    return feed


def active_feed(db: Session, tenant_id: int) -> WalletFeed | None:
    return db.execute(
        select(WalletFeed).where(WalletFeed.tenant_id == tenant_id, WalletFeed.revoked_at.is_(None))
        .order_by(WalletFeed.id.desc()).limit(1)
    ).scalar_one_or_none()


def active_state(db: Session) -> WalletFeedState | None:
    return db.execute(
        select(WalletFeedState).where(WalletFeedState.disconnected_at.is_(None))
        .order_by(WalletFeedState.id.desc()).limit(1)
    ).scalar_one_or_none()


def connect(db: Session, tenant_id: int, now: datetime | None = None) -> tuple[WalletFeed, str]:
    """A new connection and its token (returned once; only the hash is kept). Does not commit."""
    if active_feed(db, tenant_id) is not None:
        raise ValueError("WalletFeed is already connected; replace the key or disconnect first.")
    now = now or _utcnow()
    token = secrets.token_urlsafe(32)  # 256 bits
    feed = WalletFeed(tenant_id=tenant_id, token_hash=hash_token(token), created_at=now)
    db.add(feed)
    db.flush()
    for old in db.execute(select(WalletFeedState).where(WalletFeedState.disconnected_at.is_(None))).scalars():
        old.disconnected_at = now
    db.add(WalletFeedState(feed_id=feed.id, connected_at=now, history_pages=0, history_done=False))
    db.flush()
    return feed, token


def replace_key(db: Session, tenant_id: int, now: datetime | None = None) -> str:
    """A new token for the active connection; the old one stops working at once. Does not commit."""
    feed = active_feed(db, tenant_id)
    if feed is None:
        raise LookupError("WalletFeed is not connected.")
    token = secrets.token_urlsafe(32)
    feed.token_hash = hash_token(token)
    feed.key_replaced_at = now or _utcnow()
    db.flush()
    return token


def disconnect(db: Session, tenant_id: int, now: datetime | None = None) -> None:
    """Revoke the token. Received data stays; SimpleFIN stays switched off for the adopted card. Does not commit."""
    now = now or _utcnow()
    feed = active_feed(db, tenant_id)
    if feed is None:
        raise LookupError("WalletFeed is not connected.")
    feed.revoked_at = now
    feed.signing_secret = None
    for state in db.execute(select(WalletFeedState).where(WalletFeedState.disconnected_at.is_(None))).scalars():
        state.disconnected_at = now
    db.flush()


def set_signing_secret(db: Session, tenant_id: int, secret: str | None) -> None:
    """Store (encrypted) or clear the whsec_ signing secret. Does not commit."""
    feed = active_feed(db, tenant_id)
    if feed is None:
        raise LookupError("WalletFeed is not connected.")
    if secret is None or not secret.strip():
        feed.signing_secret = None
    else:
        secret = secret.strip()
        if not secret.startswith("whsec_") or _secret_key(secret) is None:
            raise ValueError("The signing secret starts with whsec_ (Share Signing Secret in WalletFeed).")
        feed.signing_secret = encrypt_secret(secret)
    db.flush()


def _secret_key(secret: str) -> bytes | None:
    try:
        key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    except (binascii.Error, ValueError):
        return None
    return key or None


def signature_ok(feed: WalletFeed, headers, raw: bytes, now_ts: float) -> bool:
    """Standard Webhooks check (HMAC-SHA256 over id.timestamp.body, 5-minute tolerance), if a secret is set."""
    if not feed.signing_secret:
        return True
    key = _secret_key(decrypt_secret(feed.signing_secret))
    msg_id, ts, sig = headers.get("webhook-id"), headers.get("webhook-timestamp"), headers.get("webhook-signature")
    if key is None or not (msg_id and ts and sig):
        return False
    try:
        sent = int(ts)
    except ValueError:
        return False
    if abs(now_ts - sent) > SIGNATURE_TOLERANCE_SECONDS:
        return False
    expected = base64.b64encode(hmac.new(key, f"{msg_id}.{ts}.".encode() + raw, hashlib.sha256).digest()).decode()
    for part in sig.split():
        version, _, value = part.partition(",")
        if version == "v1" and hmac.compare_digest(value, expected):
            return True
    return False


# ── Parsing ───────────────────────────────────────────────────────────────────

class EventRejected(ValueError):
    """The body is not a version-2 WalletFeed event (answered 400, which WalletFeed does not retry at once)."""


def parse_envelope(raw: bytes) -> dict:
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise EventRejected("The body is not JSON.") from exc
    if not isinstance(body, dict) or not isinstance(body.get("id"), str) or not isinstance(body.get("type"), str):
        raise EventRejected("The body is not a WalletFeed event (id and type are missing).")
    if body.get("version") != FORMAT_VERSION:
        raise EventRejected("Tallied reads WalletFeed's webhook format version 2 (WalletFeed 1.2 or newer).")
    if body.get("data") is not None and not isinstance(body["data"], dict):
        raise EventRejected("data must be an object.")
    return body


def _parse_ts(value) -> datetime | None:
    """ISO 8601 (UTC, 'Z') to naive UTC."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def local_date(utc_naive: datetime) -> date:
    """The calendar day in the household's time zone (the process's local zone, set by TZ, like date.today())."""
    return utc_naive.replace(tzinfo=timezone.utc).astimezone().date()


def _decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _cents(amount) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1")))


def merchant_of(t: dict) -> str:
    for key in ("merchant_name", "description", "original_description"):
        v = t.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", (s or "").lower())).strip()


def _tokens(s: str | None) -> set[str]:
    return {w for w in _norm(s).split() if len(w) > 1}


# ── Applying one event ────────────────────────────────────────────────────────

@dataclass
class _Batch:
    db: Session
    now: datetime
    dirty: set[tuple[str, int]] = field(default_factory=set)  # (local account id, amount in cents)
    touched: set[str] = field(default_factory=set)  # wallet transaction ids whose row may have changed
    new_ids: list[str] = field(default_factory=list)  # wallet transactions seen for the first time
    tombstones: list[str] = field(default_factory=list)  # wallet transactions deleted in this event
    groups: dict[str, str] = field(default_factory=dict)  # category -> its one group (canonical_group)
    _options: list[tuple[str, str | None]] | None = None

    def options(self) -> list[tuple[str, str | None]]:
        if self._options is None:
            self._options = category_options(self.db)
        return self._options


def _lock(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})


def process_event(db: Session, envelope: dict, now: datetime | None = None) -> str:
    """Apply one parsed event and commit. Returns what happened: test | duplicate | applied | ignored.

    Raises on a real failure (the caller rolls back and answers 5xx so WalletFeed retries).
    """
    now = now or _utcnow()
    _lock(db)
    state = active_state(db)
    if state is None:  # the connection's state row is missing (a database restored without it)
        state = WalletFeedState(feed_id=0, connected_at=now, history_pages=0, history_done=False)
        db.add(state)
    if envelope.get("livemode") is not True:
        state.last_test_at = now
        db.commit()
        return "test"
    event_id = envelope["id"]
    if db.get(WalletEvent, event_id) is not None:
        return "duplicate"  # nothing written; the caller's session ends the transaction

    etype = envelope["type"]
    data = envelope.get("data") or {}
    ts = _parse_ts(envelope.get("timestamp")) or now
    b = _Batch(db=db, now=now)
    outcome = "applied"
    if etype in ("transaction.created", "transaction.updated"):
        _upsert_transaction(b, data, ts)
    elif etype == "transaction.deleted":
        _delete_transaction(b, data, ts)
    elif etype == "transaction.backfilled":
        for t in data.get("transactions") or []:
            if isinstance(t, dict):
                _upsert_transaction(b, t, ts)
        if data.get("source") == "history":
            run = str(data.get("run") or "")
            if run != (state.history_run or ""):
                state.history_run, state.history_pages, state.history_done, state.history_done_at = run, 0, False, None
            state.history_pages = (state.history_pages or 0) + 1
            state.last_history_at = now
            if data.get("has_more") is False:
                state.history_done, state.history_done_at = True, now
    elif etype == "balance.updated":
        _balance(b, data)
    elif etype in ("account.added", "account.updated"):
        if data.get("id"):
            _wallet_account(b, str(data["id"]), name=data.get("name"), institution=data.get("institution_name"),
                            account_type=data.get("account_type"), currency=data.get("currency"))
    elif etype == "account.removed":
        wa = db.get(WalletAccount, str(data.get("id") or ""))
        if wa is not None:
            wa.removed_at, wa.removed_reason = now, data.get("reason")
    else:
        outcome = "ignored"  # a type added after format version 2; accepted so WalletFeed does not stop
    _finish(b)
    db.add(WalletEvent(id=event_id, type=etype[:100], received_at=now))
    state.last_event_at = now
    db.commit()
    return outcome


def _finish(b: _Batch) -> None:
    for key in sorted(b.dirty):
        _reconcile(b, *key)
    _ensure_rows(b)
    _categorize(b)
    _carry_categories(b)
    b.db.flush()


# ── Wallet accounts and which local account they feed ───────────────────────

def _wallet_account(b: _Batch, account_id: str, *, name=None, institution=None, account_type=None, currency=None) -> WalletAccount:
    db = b.db
    if isinstance(name, str):
        name = re.sub(r"\s+", " ", name).strip()  # Wallet writes "Apple Card" with a non-breaking space
    wa = db.get(WalletAccount, account_id)
    if wa is None:
        wa = WalletAccount(id=account_id, name=(name or "Wallet account")[:200], institution=institution,
                           account_type=account_type, currency=currency, handling="undecided", first_seen_at=b.now)
        db.add(wa)
        db.flush()
        logger.info("WalletFeed: new Wallet account %s (%s)", wa.name, account_type or "type unknown")
    else:
        if name:
            wa.name = name[:200]
        if institution:
            wa.institution = institution
        if account_type:
            wa.account_type = account_type
        if currency:
            wa.currency = currency
        if wa.removed_at is not None:
            wa.removed_at, wa.removed_reason = None, None
    if wa.handling == "undecided" and wa.handling_set_by is None and wa.account_type:
        _auto_handling(b, wa)
    return wa


def card_matches(db: Session, wallet_name: str, exclude_wallet_id: str | None = None) -> list[Account]:
    """Active credit-card accounts whose normalised name or institution contains the Wallet account's name,
    not already fed by another Wallet account."""
    n = _norm(wallet_name)
    if not n:
        return []
    taken = {w.local_account_id for w in db.execute(select(WalletAccount).where(
        WalletAccount.handling.in_(IMPORTED), WalletAccount.id != (exclude_wallet_id or ""))).scalars()}
    out = []
    for a in db.execute(select(Account).where(Account.account_type == "credit_card", Account.is_active.is_(True))
                        .order_by(Account.id)).scalars():
        if a.id in taken:
            continue
        if n in _norm(a.name) or n in _norm(a.institution):
            out.append(a)
    return out


def _auto_handling(b: _Batch, wa: WalletAccount) -> None:
    if wa.account_type != "liability":
        return  # Apple Cash and Savings wait for the owner's choice
    matches = card_matches(b.db, wa.name, wa.id)
    if len(matches) == 1:
        _import(b, wa, "existing", matches[0].id, by="auto")
        logger.info("WalletFeed: %s feeds the existing account %s", wa.name, matches[0].id)
    elif not matches:
        _import(b, wa, "new", None, by="auto")
        logger.info("WalletFeed: %s feeds a new account %s", wa.name, wa.local_account_id)
    else:
        logger.warning("WalletFeed: %s matches %d card accounts; waiting for a choice in Settings", wa.name, len(matches))


def _import(b: _Batch, wa: WalletAccount, handling: str, local_account_id: str | None, *, by: str) -> None:
    db = b.db
    if handling == "new":
        local_account_id = ACCOUNT_PREFIX + wa.id
        if db.get(Account, local_account_id) is None:
            account_type = "credit_card" if wa.account_type == "liability" else "cash"
            db.add(Account(id=local_account_id, name=wa.name, institution=wa.institution or "Apple",
                           account_type=account_type, display_group=TYPE_TO_GROUP.get(account_type, "Cash"),
                           include_in_nw=True, is_active=True))
            db.flush()
    elif db.get(Account, local_account_id or "") is None:
        raise ValueError("That account does not exist.")
    wa.handling, wa.local_account_id, wa.handling_set_by = handling, local_account_id, by
    take_over_simplefin(db, wa)
    db.flush()
    for wt in db.execute(select(WalletTransaction).where(
            WalletTransaction.wallet_account_id == wa.id, WalletTransaction.deleted_at.is_(None),
            WalletTransaction.amount.isnot(None))).scalars():
        _project(b, wa, wt, None)
    if wa.booked_amount is not None and wa.booked_as_of is not None:
        record_balance(db, local_account_id, wa.booked_amount, local_date(wa.booked_as_of), SOURCE)


def take_over_simplefin(db: Session, wa: WalletAccount) -> list[SimpleFinAccountConfig]:
    """Switch off the SimpleFIN configs that feed this Wallet account's local account, and remember them by
    name so a reconnect under a new id stays off. Does not commit."""
    configs = db.execute(select(SimpleFinAccountConfig).where(
        SimpleFinAccountConfig.local_account_id == wa.local_account_id)).scalars().all()
    names = list(wa.simplefin_taken_over or [])
    for cfg in configs:
        cfg.sync_balances = False
        cfg.sync_transactions = False
        entry = {"account_name": cfg.account_name, "institution": cfg.institution or ""}
        if entry not in names:
            names.append(entry)
        logger.info("WalletFeed takes over %s from SimpleFIN; its SimpleFIN sync is switched off", cfg.account_name)
    if names != (wa.simplefin_taken_over or []):
        wa.simplefin_taken_over = names
    return configs


def blocked_simplefin_configs(db: Session, configs) -> set[str]:
    """External ids of SimpleFIN configs that a live WalletFeed connection has taken over: the config of an
    account WalletFeed feeds, or one with the same name and institution (a reconnect under a new id).
    Switches them off if something switched them on again. Used by the sync loop; does not commit."""
    if active_state(db) is None:
        return set()
    fed = db.execute(select(WalletAccount).where(WalletAccount.handling.in_(IMPORTED),
                                                 WalletAccount.local_account_id.isnot(None))).scalars().all()
    if not fed:
        return set()
    fed_ids = {w.local_account_id for w in fed}
    names = {(e.get("account_name"), e.get("institution") or "") for w in fed for e in (w.simplefin_taken_over or [])}
    blocked = set()
    for cfg in configs:
        if cfg.local_account_id in fed_ids or (cfg.account_name, cfg.institution or "") in names:
            blocked.add(cfg.external_id)
            if cfg.sync_balances or cfg.sync_transactions:
                logger.warning("SimpleFIN config %s is fed by WalletFeed; switched off again", cfg.account_name)
                cfg.sync_balances = cfg.sync_transactions = False
                cfg.row.sync_balances = cfg.row.sync_transactions = False
    return blocked


def set_handling(db: Session, wallet_account_id: str, handling: str, local_account_id: str | None = None,
                 now: datetime | None = None) -> WalletAccount:
    """The owner's choice for one Wallet account (Settings). Importing replays its stored transactions
    and latest balance. Does not commit."""
    if handling not in ("existing", "new", "ignored"):
        raise ValueError("handling must be existing, new or ignored")
    # The same lock as incoming events: a history page stored while this runs would otherwise still see the
    # account as undecided and leave its transactions out of Tallied.
    _lock(db)
    b = _Batch(db=db, now=now or _utcnow())
    wa = db.get(WalletAccount, wallet_account_id, populate_existing=True)
    if wa is None:
        raise LookupError("No such Wallet account.")
    if handling == "ignored":
        wa.handling, wa.handling_set_by = "ignored", "owner"
        db.flush()
        return wa
    if handling == "existing" and not local_account_id:
        raise ValueError("Choose the account it feeds.")
    if wa.handling in IMPORTED:
        if handling == wa.handling and (handling == "new" or local_account_id == wa.local_account_id):
            return wa
        raise ValueError("This Wallet account already feeds an account. Set it to Ignore first.")
    target = ACCOUNT_PREFIX + wa.id if handling == "new" else local_account_id
    if wa.local_account_id and wa.local_account_id != target:
        has_rows = db.execute(select(Transaction.id).where(Transaction.account_id == wa.local_account_id,
                                                           Transaction.id.like(TXN_PREFIX + "%")).limit(1)).first()
        if has_rows:
            raise ValueError("Its transactions are already in another account; choose that account again.")
    if handling == "existing" and local_account_id not in {a.id for a in importable_accounts(db, wa.id)}:
        raise ValueError("That account cannot take this feed (another Wallet account feeds it, or it does not exist).")
    _import(b, wa, handling, local_account_id, by="owner")
    _finish(b)
    return wa


def restore_missing_rows(db: Session, now: datetime | None = None) -> int:
    """Write the row of every live Wallet transaction of an imported account that has none (a safety net the
    scheduler runs; normally there are none). Returns how many were missing. Commits."""
    _lock(db)
    b = _Batch(db=db, now=now or _utcnow())
    have = set(db.execute(select(Transaction.id).where(Transaction.id.like(TXN_PREFIX + "%"))).scalars())
    missing = 0
    for wa in fed_accounts(db):
        for wt in db.execute(select(WalletTransaction).where(
                WalletTransaction.wallet_account_id == wa.id, WalletTransaction.deleted_at.is_(None),
                WalletTransaction.amount.isnot(None))).scalars():
            if TXN_PREFIX + wt.id not in have:
                _project(b, wa, wt, None)
                missing += 1
    if missing:
        _finish(b)
        logger.warning("WalletFeed: %d transactions had no row; written now", missing)
    db.commit()
    return missing


def importable_accounts(db: Session, wallet_account_id: str | None = None) -> list[Account]:
    """Active accounts a Wallet account may feed: not already fed by another Wallet account."""
    taken = {w.local_account_id for w in db.execute(select(WalletAccount).where(
        WalletAccount.handling.in_(IMPORTED), WalletAccount.id != (wallet_account_id or ""))).scalars()}
    return [a for a in db.execute(select(Account).where(Account.is_active.is_(True)).order_by(Account.name)).scalars()
            if a.id not in taken and a.account_type in ("credit_card", "cash")]


# ── Transactions ─────────────────────────────────────────────────────────────

def _upsert_transaction(b: _Batch, t: dict, ts: datetime) -> None:
    db = b.db
    wid, account_id = t.get("id"), t.get("account_id")
    amount = _decimal(t.get("amount"))
    if not isinstance(wid, str) or not wid or not isinstance(account_id, str) or not account_id or amount is None:
        logger.warning("WalletFeed: skipped a transaction without id, account or amount")
        return
    when = _parse_ts(t.get("transacted_at")) or _parse_ts(t.get("posted_at")) or ts
    wa = _wallet_account(b, account_id, name=t.get("account_name"), account_type=t.get("account_type"),
                         currency=t.get("currency"))
    wt = db.get(WalletTransaction, wid)
    if wt is not None and wt.deleted_at is not None:
        return  # deleted stays deleted
    if wt is not None and wt.event_at is not None and ts < wt.event_at:
        return  # an older version than the one we have
    old_cents = wt.amount_cents if wt is not None else None
    if wt is None:
        wt = WalletTransaction(id=wid, first_seen_at=b.now)
        db.add(wt)
        b.new_ids.append(wid)
    wt.wallet_account_id = account_id
    wt.data = dict(t)
    wt.amount, wt.amount_cents = amount, _cents(amount)
    wt.date = local_date(when)
    wt.merchant = merchant_of(t)[:300] or None
    wt.status = t.get("status") if isinstance(t.get("status"), str) else None
    wt.event_at = ts
    db.flush()
    _project(b, wa, wt, old_cents)


def _project(b: _Batch, wa: WalletAccount, wt: WalletTransaction, old_cents: int | None) -> None:
    """Write the Wallet transaction into its local row (if its account is imported)."""
    if wa.handling not in IMPORTED or not wa.local_account_id or wt.deleted_at is not None or wt.amount is None:
        return
    db = b.db
    row = db.get(Transaction, TXN_PREFIX + wt.id)
    if row is None:
        row = Transaction(id=TXN_PREFIX + wt.id, is_recurring=False, date=wt.date)
        db.add(row)
    set_bank_day(row, wt.date)   # a row the owner moved to another day keeps it
    row.account_id, row.amount, row.merchant, row.source = (wa.local_account_id, wt.amount, wt.merchant, SOURCE)
    db.flush()
    b.dirty.add((wa.local_account_id, wt.amount_cents))
    if old_cents is not None and old_cents != wt.amount_cents:
        b.dirty.add((wa.local_account_id, old_cents))
    b.touched.add(wt.id)


def _delete_transaction(b: _Batch, data: dict, ts: datetime) -> None:
    db = b.db
    wid = data.get("id")
    if not isinstance(wid, str) or not wid:
        return
    account_id = str(data.get("account_id") or "")
    wt = db.get(WalletTransaction, wid)
    if wt is None:  # unknown id: keep a tombstone so a late created/updated cannot bring it back
        wt = WalletTransaction(id=wid, wallet_account_id=account_id, first_seen_at=b.now)
        db.add(wt)
        if account_id:
            _wallet_account(b, account_id)
    if wt.deleted_at is not None:
        return
    reason = data.get("reason") if isinstance(data.get("reason"), str) else None
    row = db.get(Transaction, TXN_PREFIX + wid)
    if row is not None and reason == "removed" and row.category and (row.category_source or "") in PROTECTED_SOURCES:
        wt.carry_category, wt.carry_category_group, wt.carry_category_source = (
            row.category, row.category_group, row.category_source)
    claim = db.execute(select(WalletClaim).where(WalletClaim.wallet_txn_id == wid)).scalar_one_or_none()
    if claim is not None:
        _release(b, claim)  # the taken-over row is the original again
    elif row is not None:
        db.delete(row)
    wt.deleted_at, wt.delete_reason = b.now, reason
    db.flush()
    wa = db.get(WalletAccount, wt.wallet_account_id)
    if wa is not None and wa.local_account_id and wt.amount_cents is not None:
        b.dirty.add((wa.local_account_id, wt.amount_cents))
    b.tombstones.append(wid)


# ── Matching against rows that are already there ─────────────────────────────

@dataclass
class _Cand:
    orig_id: str
    date: date
    merchant: str | None


def _merchant_penalty(a: str | None, b: str | None) -> int:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 50
    return round(50 * (1 - len(ta & tb) / len(ta | tb)))


def _hungarian(cost: list[list[int]]) -> list[int]:
    """Minimum-cost assignment on a square matrix (row -> column)."""
    n = len(cost)
    inf = float("inf")
    u = [0] * (n + 1)
    v = [0] * (n + 1)
    p = [0] * (n + 1)
    way = [0] * (n + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (n + 1)
        used = [False] * (n + 1)
        while True:
            used[j0] = True
            i0, delta, j1 = p[j0], inf, 0
            for j in range(1, n + 1):
                if not used[j]:
                    cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j], way[j] = cur, j0
                    if minv[j] < delta:
                        delta, j1 = minv[j], j
            for j in range(n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    out = [0] * n
    for j in range(1, n + 1):
        if p[j]:
            out[p[j] - 1] = j - 1
    return out


def assign(wallet: list[WalletTransaction], cands: list[_Cand]) -> dict[str, str]:
    """Pair Wallet transactions with existing rows (same account and amount): as many pairs as possible,
    then the closest dates, then the best merchant match. Deterministic for the same sets."""
    ws = sorted(wallet, key=lambda w: (w.date, w.id))
    cs = sorted(cands, key=lambda c: (c.date, c.orig_id))
    edges: dict[tuple[int, int], int] = {}
    for i, w in enumerate(ws):
        for j, c in enumerate(cs):
            dist = abs((w.date - c.date).days)
            if dist <= MATCH_DAYS:
                edges[(i, j)] = dist * 100 + _merchant_penalty(w.merchant, c.merchant)
    if not edges:
        return {}
    parent = list(range(len(ws) + len(cs)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, j in edges:
        parent[find(i)] = find(len(ws) + j)
    comps: dict[int, tuple[list[int], list[int]]] = {}
    for i in range(len(ws)):
        comps.setdefault(find(i), ([], []))[0].append(i)
    for j in range(len(cs)):
        comps.setdefault(find(len(ws) + j), ([], []))[1].append(j)
    big = 10 ** 6
    out: dict[str, str] = {}
    for rows, cols in comps.values():
        if not rows or not cols:
            continue
        n = max(len(rows), len(cols))
        matrix = [[0] * n for _ in range(n)]
        for a, i in enumerate(rows):
            for k, j in enumerate(cols):
                if (i, j) in edges:
                    matrix[a][k] = edges[(i, j)] - big
        for a, k in enumerate(_hungarian(matrix)):
            if a < len(rows) and k < len(cols) and (rows[a], cols[k]) in edges:
                out[ws[rows[a]].id] = cs[cols[k]].orig_id
    return out


def _reconcile(b: _Batch, account_id: str, cents: int) -> None:
    db = b.db
    ws = db.execute(
        select(WalletTransaction).join(WalletAccount, WalletAccount.id == WalletTransaction.wallet_account_id)
        .where(WalletAccount.local_account_id == account_id, WalletAccount.handling.in_(IMPORTED),
               WalletTransaction.amount_cents == cents, WalletTransaction.deleted_at.is_(None),
               WalletTransaction.amount.isnot(None))
    ).scalars().all()
    ws_ids = {w.id for w in ws}
    claims = db.execute(select(WalletClaim).where(WalletClaim.account_id == account_id,
                                                  WalletClaim.amount_cents == cents)).scalars().all()
    amount = Decimal(cents) / 100
    unclaimed = list(db.execute(select(Transaction).where(
        Transaction.account_id == account_id, Transaction.amount > amount - Decimal("0.005"),
        Transaction.amount < amount + Decimal("0.005"), ~Transaction.id.like(TXN_PREFIX + "%"))).scalars())
    cands = [_Cand(r.id, bank_day(r), r.merchant) for r in unclaimed]
    cands += [_Cand(c.original_id, c.date, c.merchant) for c in claims]
    desired = assign(ws, cands)

    # Release first (so no id is in use twice): pairs that are no longer wanted, and claims held by these
    # Wallet transactions in another group (their amount changed).
    for c in claims:
        if desired.get(c.wallet_txn_id) != c.original_id:
            _release(b, c)
    if ws_ids:
        for c in db.execute(select(WalletClaim).where(WalletClaim.wallet_txn_id.in_(ws_ids))).scalars().all():
            if c.account_id != account_id or c.amount_cents != cents:
                _release(b, c)
    current = {c.wallet_txn_id: c.original_id for c in db.execute(
        select(WalletClaim).where(WalletClaim.account_id == account_id, WalletClaim.amount_cents == cents)).scalars()}
    for w in sorted(ws, key=lambda w: (w.date, w.id)):
        target = desired.get(w.id)
        if target and current.get(w.id) != target:
            _take_over(b, w, target)
        b.touched.add(w.id)


def _keeps_category(row: Transaction) -> bool:
    """A category on an existing row that a takeover keeps: set by hand, a receipt, the diary, a rule,
    or older code that did not record who set it. A provider's or WalletFeed's own guess is not kept."""
    return bool(row.category) and (row.category_source or "") not in ("simplefin", CATEGORY_SOURCE, PAYMENT_SOURCE)


def _take_over(b: _Batch, w: WalletTransaction, orig_id: str) -> None:
    db = b.db
    srow = db.get(Transaction, orig_id)
    if srow is None:
        return
    fresh = db.get(Transaction, TXN_PREFIX + w.id)
    fresh_cat = (fresh.category, fresh.category_group, fresh.category_source) if fresh is not None and fresh.category else None
    if fresh is not None:
        db.delete(fresh)
        db.flush()
    db.add(WalletClaim(original_id=srow.id, wallet_txn_id=w.id, account_id=srow.account_id, amount=srow.amount,
                       amount_cents=_cents(srow.amount), date=srow.date, merchant=srow.merchant, source=srow.source,
                       category=srow.category, category_group=srow.category_group,
                       category_source=srow.category_source, claimed_at=b.now))
    srow.id = TXN_PREFIX + w.id
    set_bank_day(srow, w.date)
    srow.amount, srow.merchant, srow.source = w.amount, w.merchant, SOURCE
    if not _keeps_category(srow):
        if fresh_cat and (fresh_cat[2] or "") in PROTECTED_SOURCES:
            srow.category, srow.category_group, srow.category_source = fresh_cat
        else:
            srow.category = srow.category_group = srow.category_source = None
    db.flush()
    b.touched.add(w.id)


def _release(b: _Batch, claim: WalletClaim) -> None:
    db = b.db
    row = db.get(Transaction, TXN_PREFIX + claim.wallet_txn_id)
    if row is None:
        row = Transaction(id=claim.original_id, is_recurring=False, category=claim.category,
                          category_group=claim.category_group, category_source=claim.category_source)
        db.add(row)
    else:
        row.id = claim.original_id
        if not row.category or (row.category_source or "") in (CATEGORY_SOURCE, PAYMENT_SOURCE):
            row.category, row.category_group, row.category_source = (
                claim.category, claim.category_group, claim.category_source)
    row.account_id, row.date, row.amount, row.merchant, row.source = (
        claim.account_id, claim.date, claim.amount, claim.merchant, claim.source)
    db.delete(claim)
    db.flush()
    b.touched.add(claim.wallet_txn_id)


def _ensure_rows(b: _Batch) -> None:
    """Every live Wallet transaction of an imported account has exactly one row (a release can leave one
    without its row until it is written again here)."""
    db = b.db
    for wid in sorted(b.touched):
        wt = db.get(WalletTransaction, wid)
        if wt is None or wt.deleted_at is not None or wt.amount is None:
            continue
        wa = db.get(WalletAccount, wt.wallet_account_id)
        if wa is None or wa.handling not in IMPORTED or not wa.local_account_id:
            continue
        if db.get(Transaction, TXN_PREFIX + wid) is None:
            db.add(Transaction(id=TXN_PREFIX + wid, account_id=wa.local_account_id, date=wt.date, amount=wt.amount,
                               merchant=wt.merchant, source=SOURCE, is_recurring=False))
    db.flush()


# ── Categories ───────────────────────────────────────────────────────────────

# WalletFeed's category (from the MCC) -> categories Tallied uses, in order of preference; the first
# one the household already has wins, else the first. MCC-specific choices come first.
CATEGORY_MAP: dict[str, list[tuple[str, str]]] = {
    "groceries": [("Groceries", "Food & Dining")],
    "dining": [("Restaurants", "Food & Dining")],
    "transport": [("Taxi & Rideshare", "Auto & Transport"), ("Auto & Transport", "Auto & Transport")],
    "fuel": [("Gas", "Auto & Transport")],
    "travel": [("Travel", "Travel")],
    "shopping": [("Shopping", "Shopping")],
    "entertainment": [("Entertainment & Recreation", "Entertainment")],
    "subscriptions": [("Streaming", "Entertainment"), ("Subscriptions", "Entertainment")],
    "utilities": [("Gas & Electric", "Bills & Utilities"), ("Utilities", "Bills & Utilities")],
    "health": [("Medical", "Health"), ("Pharmacy", "Health")],
    "services": [("Home Services", "Housing"), ("Services", "Services")],
    "cash": [("Cash & ATM", "Cash & ATM")],
}
# Merchant category codes (ISO 18245). Groups are the ones the rules use; canonical_group has the last word.
MCC_MAP: dict[str, list[tuple[str, str]]] = {
    "5411": [("Groceries", "Food & Dining")],
    "5300": [("Groceries", "Food & Dining")],
    "5814": [("Restaurants", "Food & Dining")],
    "5812": [("Restaurants", "Food & Dining")],
    "5541": [("Gas", "Auto & Transport")],
    "5542": [("Gas", "Auto & Transport")],
    "4121": [("Taxi & Rideshare", "Auto & Transport")],
    "4111": [("Public Transit", "Auto & Transport")],     # commuter transport, ferries
    "4112": [("Public Transit", "Auto & Transport")],     # passenger railways
    "4784": [("Tolls", "Auto & Transport")],
    "7523": [("Parking", "Auto & Transport")],           # parking lots, garages, parking apps
    "5531": [("Vehicle Parts", "Auto & Transport")],     # auto and home supply stores
    "5533": [("Vehicle Parts", "Auto & Transport")],     # automotive parts and accessories
    "7538": [("Auto Maintenance", "Auto & Transport")],  # auto service shops
    "7011": [("Hotels", "Travel")],
    "4814": [("Phone", "Bills & Utilities")],
    "4899": [("Internet & Cable", "Bills & Utilities")],
    "4900": [("Gas & Electric", "Bills & Utilities")],
    "5912": [("Pharmacy", "Health")],
    "8011": [("Medical", "Health")],
    "8021": [("Dentist", "Health")],
    "8049": [("Medical", "Health")],                     # podiatrists, chiropractors
    "7997": [("Fitness", "Health")],
    "5200": [("Home Improvement", "Housing")],
    "5211": [("Home Improvement", "Housing")],
    "5251": [("Home Improvement", "Housing")],
    "7349": [("Home Services", "Housing")],               # cleaning and maintenance services
    "5712": [("Household", "Housing")],                   # furniture and home furnishings
    "5732": [("Electronics", "Shopping")],
    "5734": [("Software & AI", "Software & Subscriptions")],   # computer software stores
    "5817": [("Software & AI", "Software & Subscriptions")],   # digital goods: applications
    "5192": [("Books & Media", "Shopping")],              # books, periodicals, newspapers
    "5942": [("Books & Media", "Shopping")],              # book stores
    "5651": [("Clothing", "Shopping")],
    "5661": [("Clothing", "Shopping")],
    "5691": [("Clothing", "Shopping")],
    "5699": [("Clothing", "Shopping")],
    "8398": [("Donations", "Gifts & Donations")],         # charitable and social service organizations
    "0742": [("Pets", "Pets")],
    "5995": [("Pets", "Pets")],
}
TYPE_MAP: dict[str, list[tuple[str, str]]] = {
    "fee": [("Fees & Charges", "Fees & Charges")],
    "interest": [("Interest Charge", "Fees & Charges"), ("Fees & Charges", "Fees & Charges")],
    "atm": [("Cash & ATM", "Cash & ATM")],
}


def kind_of(wa: WalletAccount, wt: WalletTransaction) -> str:
    """payment (to the card) | refund (money back that nets spending) | reward | other."""
    if wt.amount is None or wt.amount <= 0:
        return "other"
    ftype = (wt.data or {}).get("type")
    if wa.account_type == "liability":
        if ftype in CARD_CREDIT_TYPES:
            return "refund"
        if ftype == "dividend":
            return "reward"
        return "payment"
    return "refund" if ftype in ("refund", "adjustment") else "other"


def _pick(b: _Batch, candidates: list[tuple[str, str]]) -> tuple[str, str] | None:
    if not candidates:
        return None
    have = {c for c, _g in b.options()}
    c, g = next(((c, g) for c, g in candidates if c in have), candidates[0])
    if c not in b.groups:
        b.groups[c] = canonical_group(b.db, c, g) or g
    return c, b.groups[c]


def _is_apple_cash(wa: WalletAccount) -> bool:
    return wa.account_type == "asset" and _norm(wa.name) == "apple cash"


def _fallback(b: _Batch, wa: WalletAccount, wt: WalletTransaction, row: Transaction) -> tuple[str, str] | None:
    t = wt.data or {}
    ftype, kind = t.get("type"), kind_of(wa, wt)
    if ftype == "transfer":
        return "Transfer", "Transfers"
    if kind == "reward":
        return _pick(b, [("Rewards", "Income")])
    if ftype == "withdrawal" and wa.account_type == "asset" and wt.amount is not None and wt.amount < 0:
        return _pick(b, [("Transfer", "Transfers")])      # money moved out to the owner's bank account
    if (ftype == "deposit" and _is_apple_cash(wa) and wt.amount is not None and wt.amount > 0
            and not t.get("merchant_name")):
        return _pick(b, [("Rewards", "Income")])          # Daily Cash from the card: a reward, not pay
    if wt.amount is not None and wt.amount > 0 and ftype in ("interest", "dividend", "deposit", "directDeposit"):
        return _pick(b, [("Interest", "Income")] if ftype in ("interest", "dividend") else [("Deposit", "Income")])
    candidates = MCC_MAP.get(str(t.get("merchant_category_code") or ""), []) + CATEGORY_MAP.get(str(t.get("category") or ""), [])
    if wt.amount is not None and wt.amount < 0:
        candidates = TYPE_MAP.get(str(ftype or ""), []) + candidates
    picked = _pick(b, candidates)
    if picked or kind != "refund":
        return picked
    # A refund needs a spending category to net spending: the merchant's last purchase on this account.
    last = b.db.execute(select(Transaction.category, Transaction.category_group).where(
        Transaction.account_id == row.account_id, Transaction.merchant == row.merchant, Transaction.amount < 0,
        Transaction.category.isnot(None), Transaction.category.notin_(EXCLUDED_CATEGORIES))
        .order_by(Transaction.date.desc()).limit(1)).first()
    if last:
        return last[0], last[1]
    return _pick(b, [("Shopping", "Shopping")])


def _categorize(b: _Batch) -> None:
    db = b.db
    pending: list[tuple[WalletAccount, WalletTransaction, Transaction]] = []
    for wid in sorted(b.touched):
        wt = db.get(WalletTransaction, wid)
        if wt is None or wt.deleted_at is not None:
            continue
        wa = db.get(WalletAccount, wt.wallet_account_id)
        row = db.get(Transaction, TXN_PREFIX + wid)
        if wa is None or row is None or wa.handling not in IMPORTED:
            continue
        protected = (row.category_source or "") in PROTECTED_SOURCES
        if kind_of(wa, wt) == "payment":
            if not protected and row.category not in EXCLUDED_CATEGORIES:
                row.category, row.category_group = CARD_PAYMENT
                row.category_source = PAYMENT_SOURCE
            continue
        if (row.category_source or "") in (CATEGORY_SOURCE, PAYMENT_SOURCE):
            row.category = row.category_group = row.category_source = None
        if not row.category:
            pending.append((wa, wt, row))
    if not pending:
        return
    db.flush()
    apply_rules(db, [row.id for _wa, _wt, row in pending])
    for wa, wt, row in pending:
        if row.category:
            continue
        picked = _fallback(b, wa, wt, row)
        if picked:
            row.category, row.category_group = picked
            row.category_source = CATEGORY_SOURCE
    db.flush()


def rederive_categories(db: Session, now: datetime | None = None) -> int:
    """Re-run rules and the category/MCC fallback over every imported WalletFeed row whose category WalletFeed
    chose (or that has none), after the maps above change. Rows set by hand, by a receipt, from the diary
    or by a rule are left alone. Does not commit. Returns how many rows changed category."""
    _lock(db)
    b = _Batch(db=db, now=now or _utcnow())
    ids = db.execute(select(WalletTransaction.id).where(WalletTransaction.deleted_at.is_(None))).scalars().all()
    rows = {wid: db.get(Transaction, TXN_PREFIX + wid) for wid in ids}
    before = {wid: (r.category, r.category_group) for wid, r in rows.items() if r is not None}
    b.touched = set(before)
    _categorize(b)
    changed = sum(1 for wid, was in before.items() if (rows[wid].category, rows[wid].category_group) != was)
    logger.info("WalletFeed: re-derived categories, %d row(s) changed", changed)
    return changed


def _carry_categories(b: _Batch) -> None:
    """A posted charge Wallet reissues comes as deleted(old id, removed) + created(new id), in either
    order: the old row's hand-set category moves to the new one (same account and amount, close date)."""
    db = b.db
    since = b.now - CARRY_WINDOW

    def apply(old: WalletTransaction, new: WalletTransaction) -> bool:
        row = db.get(Transaction, TXN_PREFIX + new.id)
        if row is None or (row.category_source or "") in PROTECTED_SOURCES:
            return False
        row.category, row.category_group, row.category_source = (
            old.carry_category, old.carry_category_group, old.carry_category_source)
        old.carried_to, new.carried_from = new.id, old.id
        return True

    for wid in b.new_ids:
        new = db.get(WalletTransaction, wid)
        if new is None or new.deleted_at is not None or new.date is None or new.carried_from:
            continue
        olds = db.execute(select(WalletTransaction).where(
            WalletTransaction.wallet_account_id == new.wallet_account_id, WalletTransaction.amount_cents == new.amount_cents,
            WalletTransaction.deleted_at >= since, WalletTransaction.delete_reason == "removed",
            WalletTransaction.carry_category.isnot(None), WalletTransaction.carried_to.is_(None))).scalars().all()
        olds = [o for o in olds if o.date and abs((o.date - new.date).days) <= CARRY_DAYS]
        for old in sorted(olds, key=lambda o: (abs((o.date - new.date).days), o.id)):
            if apply(old, new):
                break
    for wid in b.tombstones:
        old = db.get(WalletTransaction, wid)
        if old is None or not old.carry_category or old.carried_to or old.date is None:
            continue
        news = db.execute(select(WalletTransaction).where(
            WalletTransaction.wallet_account_id == old.wallet_account_id, WalletTransaction.amount_cents == old.amount_cents,
            WalletTransaction.deleted_at.is_(None), WalletTransaction.first_seen_at >= since,
            WalletTransaction.carried_from.is_(None), WalletTransaction.id != old.id)).scalars().all()
        news = [n for n in news if n.date and abs((n.date - old.date).days) <= CARRY_DAYS]
        for new in sorted(news, key=lambda n: (abs((n.date - old.date).days), n.id)):
            if apply(old, new):
                break
    db.flush()


# ── Balances ─────────────────────────────────────────────────────────────────

def _balance(b: _Batch, data: dict) -> None:
    account_id = data.get("account_id")
    if not isinstance(account_id, str) or not account_id:
        return
    wa = _wallet_account(b, account_id, name=data.get("account_name"), account_type=data.get("account_type"),
                         currency=data.get("currency"))
    booked = data.get("booked")
    amount = _decimal(booked.get("amount")) if isinstance(booked, dict) else None
    if amount is None:
        return  # null keeps the balance we have
    as_of = _parse_ts(booked.get("as_of")) or b.now
    if wa.booked_as_of is not None and as_of < wa.booked_as_of:
        return  # older than the one we have
    wa.booked_amount, wa.booked_as_of = amount, as_of
    if wa.handling in IMPORTED and wa.local_account_id:
        record_balance(b.db, wa.local_account_id, amount, local_date(as_of), SOURCE)


# ── Status for Settings ──────────────────────────────────────────────────────

def leftovers(db: Session, wa: WalletAccount) -> dict | None:
    """SimpleFIN rows inside the dates WalletFeed's history covers that no WalletFeed transaction claimed."""
    if wa.handling not in IMPORTED or not wa.local_account_id:
        return None
    lo, hi = db.execute(select(func.min(WalletTransaction.date), func.max(WalletTransaction.date)).where(
        WalletTransaction.wallet_account_id == wa.id, WalletTransaction.deleted_at.is_(None))).one()
    if lo is None:
        return {"count": 0, "amount": 0.0, "from": None, "to": None}
    rows = db.execute(select(Transaction.amount).where(
        Transaction.account_id == wa.local_account_id, Transaction.id.like("simplefin-%"),
        bank_day_column() >= lo, bank_day_column() <= hi)).scalars().all()
    return {"count": len(rows), "amount": round(float(sum((r or 0) for r in rows)), 2),
            "from": lo.isoformat(), "to": hi.isoformat()}


def status(db: Session, tenant_id: int) -> dict:
    feed = active_feed(db, tenant_id)
    state = active_state(db) if feed is not None else None
    accounts = db.execute(select(WalletAccount).order_by(WalletAccount.first_seen_at, WalletAccount.id)).scalars().all()
    live = (WalletTransaction.deleted_at.is_(None), WalletTransaction.amount.isnot(None))
    total, purchases, oldest, newest = db.execute(select(
        func.count(WalletTransaction.id), func.count(WalletTransaction.id).filter(WalletTransaction.amount < 0),
        func.min(WalletTransaction.date), func.max(WalletTransaction.date)).where(*live)).one()
    per_account = dict(db.execute(select(WalletTransaction.wallet_account_id, func.count(WalletTransaction.id))
                                  .where(*live).group_by(WalletTransaction.wallet_account_id)).all())
    history_done = bool(state and state.history_done)
    out_accounts = []
    for wa in accounts:
        local = db.get(Account, wa.local_account_id) if wa.local_account_id else None
        out_accounts.append({
            "id": wa.id, "name": wa.name, "institution": wa.institution, "account_type": wa.account_type,
            "handling": wa.handling, "handling_set_by": wa.handling_set_by,
            "local_account_id": wa.local_account_id, "local_account_name": local.name if local else None,
            "transactions": int(per_account.get(wa.id, 0)),
            "simplefin_switched_off": [e.get("account_name") for e in (wa.simplefin_taken_over or [])],
            "removed": wa.removed_at is not None,
            "leftovers": leftovers(db, wa) if history_done else None,
            "card_matches": [a.id for a in card_matches(db, wa.name, wa.id)] if wa.handling == "undecided" else [],
        })
    return {
        "connected": feed is not None,
        "url": settings.base_url.rstrip("/") + "/api/v1/wallet-feed/events",
        "created_at": feed.created_at.isoformat() if feed and feed.created_at else None,
        "key_replaced_at": feed.key_replaced_at.isoformat() if feed and feed.key_replaced_at else None,
        "signing_secret_set": bool(feed and feed.signing_secret),
        "last_test_at": state.last_test_at.isoformat() if state and state.last_test_at else None,
        "last_event_at": state.last_event_at.isoformat() if state and state.last_event_at else None,
        "history": {
            "pages": state.history_pages if state else 0,
            "last_page_at": state.last_history_at.isoformat() if state and state.last_history_at else None,
            "done": history_done,
            "done_at": state.history_done_at.isoformat() if state and state.history_done_at else None,
        },
        "transactions": int(total or 0),
        "purchases": int(purchases or 0),
        "oldest": oldest.isoformat() if oldest else None,
        "newest": newest.isoformat() if newest else None,
        "matched": int(db.execute(select(func.count(WalletClaim.original_id))).scalar() or 0),
        "accounts": out_accounts,
        "importable_accounts": [{"id": a.id, "name": a.name, "institution": a.institution, "account_type": a.account_type}
                                for a in importable_accounts(db)],
    }


def fed_accounts(db: Session) -> list[WalletAccount]:
    """Wallet accounts that feed a local account (for the dropped-feed check)."""
    return db.execute(select(WalletAccount).where(WalletAccount.handling.in_(IMPORTED),
                                                  WalletAccount.local_account_id.isnot(None))
                      .order_by(WalletAccount.id)).scalars().all()

