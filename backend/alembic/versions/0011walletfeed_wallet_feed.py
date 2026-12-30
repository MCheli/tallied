"""wallet feed

Revision ID: 0011walletfeed
Revises: 0010linkalerts
Create Date: 2026-12-30

Apple Card from the iPhone through WalletFeed webhooks (services/wallet_feed.py). The platform table
public.wallet_feeds maps a bearer token's hash to its tenant; each tenant schema gets the delivery
state, the Wallet accounts seen and how each is handled, the latest state of every Wallet transaction,
the existing rows WalletFeed took over, and the ids of applied events. The tables are written out here
(not taken from the models) so this revision keeps meaning the same thing. Runs on an empty database.
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0011walletfeed"
down_revision: str | None = "0010linkalerts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = ("wallet_events", "wallet_claims", "wallet_transactions", "wallet_accounts", "wallet_feed_state")


def _wallet_feeds(metadata: sa.MetaData) -> sa.Table:
    return sa.Table(
        "wallet_feeds", metadata,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey("public.tenants.id"), nullable=False, index=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True, index=True),
        sa.Column("signing_secret", sa.Text),
        sa.Column("created_at", sa.DateTime, server_default=sa.func.now()),
        sa.Column("key_replaced_at", sa.DateTime),
        sa.Column("revoked_at", sa.DateTime),
        schema="public",
    )


def _tenant_tables(metadata: sa.MetaData, schema: str) -> list[sa.Table]:
    return [
        sa.Table(
            "wallet_feed_state", metadata,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("feed_id", sa.Integer, nullable=False, index=True),
            sa.Column("connected_at", sa.DateTime, nullable=False),
            sa.Column("disconnected_at", sa.DateTime),
            sa.Column("last_event_at", sa.DateTime),
            sa.Column("last_test_at", sa.DateTime),
            sa.Column("last_history_at", sa.DateTime),
            sa.Column("history_run", sa.String),
            sa.Column("history_pages", sa.Integer),
            sa.Column("history_done", sa.Boolean),
            sa.Column("history_done_at", sa.DateTime),
            schema=schema,
        ),
        sa.Table(
            "wallet_accounts", metadata,
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("name", sa.String, nullable=False),
            sa.Column("institution", sa.String),
            sa.Column("account_type", sa.String),
            sa.Column("currency", sa.String),
            sa.Column("handling", sa.String, nullable=False),
            sa.Column("handling_set_by", sa.String),
            sa.Column("local_account_id", sa.String, sa.ForeignKey(f"{schema}.accounts.id")),
            sa.Column("simplefin_taken_over", sa.JSON),
            sa.Column("booked_amount", sa.Numeric(19, 4)),
            sa.Column("booked_as_of", sa.DateTime),
            sa.Column("first_seen_at", sa.DateTime),
            sa.Column("removed_at", sa.DateTime),
            sa.Column("removed_reason", sa.String),
            schema=schema,
        ),
        sa.Table(
            "wallet_transactions", metadata,
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("wallet_account_id", sa.String, nullable=False),
            sa.Column("data", sa.JSON),
            sa.Column("amount", sa.Numeric(19, 4)),
            sa.Column("amount_cents", sa.Integer),
            sa.Column("date", sa.Date),
            sa.Column("merchant", sa.String),
            sa.Column("status", sa.String),
            sa.Column("event_at", sa.DateTime),
            sa.Column("first_seen_at", sa.DateTime),
            sa.Column("deleted_at", sa.DateTime),
            sa.Column("delete_reason", sa.String),
            sa.Column("carry_category", sa.String),
            sa.Column("carry_category_group", sa.String),
            sa.Column("carry_category_source", sa.String),
            sa.Column("carried_to", sa.String),
            sa.Column("carried_from", sa.String),
            sa.Index("ix_wallet_txn_account_amount", "wallet_account_id", "amount_cents"),
            schema=schema,
        ),
        sa.Table(
            "wallet_claims", metadata,
            sa.Column("original_id", sa.String, primary_key=True),
            sa.Column("wallet_txn_id", sa.String, nullable=False, unique=True),
            sa.Column("account_id", sa.String, nullable=False),
            sa.Column("amount", sa.Numeric(19, 4)),
            sa.Column("amount_cents", sa.Integer, nullable=False),
            sa.Column("date", sa.Date, nullable=False),
            sa.Column("merchant", sa.String),
            sa.Column("source", sa.String),
            sa.Column("category", sa.String),
            sa.Column("category_group", sa.String),
            sa.Column("category_source", sa.String),
            sa.Column("claimed_at", sa.DateTime),
            sa.Index("ix_wallet_claim_account_amount", "account_id", "amount_cents"),
            schema=schema,
        ),
        sa.Table(
            "wallet_events", metadata,
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("type", sa.String, nullable=False),
            sa.Column("received_at", sa.DateTime, nullable=False),
            schema=schema,
        ),
    ]


def _schemas(conn) -> list[str]:
    """Tenant schemas that have the accounts table the new tables refer to."""
    return [r[0] for r in conn.execute(sa.text(
        "SELECT table_schema FROM information_schema.tables WHERE table_name = 'accounts' AND table_schema LIKE 'tenant_%'"
    )).fetchall()]


def upgrade() -> None:
    conn = op.get_bind()
    meta = sa.MetaData()
    sa.Table("tenants", meta, sa.Column("id", sa.Integer, primary_key=True), schema="public")
    _wallet_feeds(meta).create(conn, checkfirst=True)
    for schema in _schemas(conn):
        tmeta = sa.MetaData()
        sa.Table("accounts", tmeta, sa.Column("id", sa.String, primary_key=True), schema=schema)
        for table in _tenant_tables(tmeta, schema):
            table.create(conn, checkfirst=True)
    conn.execute(sa.text("SET search_path TO public"))


def downgrade() -> None:
    conn = op.get_bind()
    for schema in _schemas(conn):
        tmeta = sa.MetaData()
        sa.Table("accounts", tmeta, sa.Column("id", sa.String, primary_key=True), schema=schema)
        tables = {t.name: t for t in _tenant_tables(tmeta, schema)}
        for name in TENANT_TABLES:
            tables[name].drop(conn, checkfirst=True)
    meta = sa.MetaData()
    sa.Table("tenants", meta, sa.Column("id", sa.Integer, primary_key=True), schema="public")
    _wallet_feeds(meta).drop(conn, checkfirst=True)
    conn.execute(sa.text("SET search_path TO public"))
