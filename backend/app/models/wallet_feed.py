"""WalletFeed: Apple Card (and other Wallet accounts) delivered by the WalletFeed iPhone app as signed webhooks.

`wallet_feeds` (public) is the credential: which tenant a bearer token belongs to. Only the token's
HMAC is stored; the optional Standard Webhooks signing secret is encrypted (services/crypto.py).
Everything else lives in the tenant schema:

- `wallet_feed_state`: one row per connection (delivery status: last event, last test, history progress).
- `wallet_accounts`: each Wallet account seen, and how Tallied handles it (feeds an existing account,
  a new account, ignored, or waiting for the owner to choose).
- `wallet_transactions`: the latest state of every Wallet transaction received (also for accounts not
  imported yet, so choosing to import them later needs no resend), with tombstones for deleted ones.
- `wallet_claims`: a non-WalletFeed row (SimpleFIN, receipt, manual) that a WalletFeed transaction took
  over, with the row's original values so the match can be undone if a better one arrives.
- `wallet_events`: ids of the events already applied.

services/wallet_feed.py holds the logic.
"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class WalletFeed(Base):
    """Platform table: a WalletFeed connection's credential and its tenant."""

    __tablename__ = "wallet_feeds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    # HMAC-SHA256 (pepper) of the bearer token, hex. The token itself is shown once and never stored.
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    # Optional "whsec_..." signing secret from WalletFeed's Share Signing Secret, encrypted ("enc:...").
    signing_secret: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())
    key_replaced_at: Mapped[datetime | None] = mapped_column(DateTime)  # naive UTC
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)  # naive UTC


class WalletFeedState(Base):
    """Delivery status of one connection (tenant schema). The active one has disconnected_at NULL."""

    __tablename__ = "wallet_feed_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    feed_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)  # public.wallet_feeds.id
    connected_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)  # naive UTC
    disconnected_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime)  # last live event of any kind
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime)  # last livemode:false (Send Test)
    last_history_at: Mapped[datetime | None] = mapped_column(DateTime)  # last history page
    history_run: Mapped[str | None] = mapped_column(String)
    history_pages: Mapped[int] = mapped_column(Integer, default=0)
    history_done: Mapped[bool] = mapped_column(Boolean, default=False)
    history_done_at: Mapped[datetime | None] = mapped_column(DateTime)


class WalletAccount(Base):
    __tablename__ = "wallet_accounts"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # Wallet account UUID
    name: Mapped[str] = mapped_column(String, nullable=False)
    institution: Mapped[str | None] = mapped_column(String)
    account_type: Mapped[str | None] = mapped_column(String)  # liability | asset
    currency: Mapped[str | None] = mapped_column(String)
    # existing (feeds local_account_id) | new (feeds an account Tallied created) | ignored | undecided
    handling: Mapped[str] = mapped_column(String, nullable=False, default="undecided")
    handling_set_by: Mapped[str | None] = mapped_column(String)  # auto | owner
    local_account_id: Mapped[str | None] = mapped_column(String, ForeignKey("accounts.id"))
    # SimpleFIN configs switched off when this account took theirs over: [{account_name, institution}]
    simplefin_taken_over: Mapped[list | None] = mapped_column(JSON)
    booked_amount: Mapped[Decimal | None] = mapped_column(Numeric(19, 4))
    booked_as_of: Mapped[datetime | None] = mapped_column(DateTime)  # naive UTC
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime)
    removed_reason: Mapped[str | None] = mapped_column(String)


class WalletTransaction(Base):
    __tablename__ = "wallet_transactions"
    __table_args__ = (Index("ix_wallet_txn_account_amount", "wallet_account_id", "amount_cents"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)  # Wallet transaction UUID
    wallet_account_id: Mapped[str] = mapped_column(String, nullable=False)
    data: Mapped[dict | None] = mapped_column(JSON)  # the transaction as WalletFeed sent it last
    amount: Mapped[Decimal | None] = mapped_column(Numeric(19, 4))
    amount_cents: Mapped[int | None] = mapped_column(Integer)
    date: Mapped[date | None] = mapped_column(Date, nullable=True)  # purchase date in the household's time zone
    merchant: Mapped[str | None] = mapped_column(String)
    status: Mapped[str | None] = mapped_column(String)  # pending | posted
    event_at: Mapped[datetime | None] = mapped_column(DateTime)  # envelope timestamp of the event that set it
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    delete_reason: Mapped[str | None] = mapped_column(String)  # rejected | removed
    # A hand-set category kept from a deleted (reissued) transaction until its new id arrives.
    carry_category: Mapped[str | None] = mapped_column(String)
    carry_category_group: Mapped[str | None] = mapped_column(String)
    carry_category_source: Mapped[str | None] = mapped_column(String)
    carried_to: Mapped[str | None] = mapped_column(String)
    carried_from: Mapped[str | None] = mapped_column(String)


class WalletClaim(Base):
    __tablename__ = "wallet_claims"
    __table_args__ = (Index("ix_wallet_claim_account_amount", "account_id", "amount_cents"),)

    original_id: Mapped[str] = mapped_column(String, primary_key=True)  # e.g. simplefin-TRN-...
    wallet_txn_id: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    account_id: Mapped[str] = mapped_column(String, nullable=False)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(19, 4))
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    date: Mapped[date] = mapped_column(Date, nullable=False)
    merchant: Mapped[str | None] = mapped_column(String)
    source: Mapped[str | None] = mapped_column(String)
    category: Mapped[str | None] = mapped_column(String)
    category_group: Mapped[str | None] = mapped_column(String)
    category_source: Mapped[str | None] = mapped_column(String)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime)


class WalletEvent(Base):
    __tablename__ = "wallet_events"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # evt_...
    type: Mapped[str] = mapped_column(String, nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
