"""transaction bank date
Revision ID: 0014bankdate
Revises: 0013creditmark
Create Date: 2026-12-31

The owner can count a synced transaction on another day than the bank's (a refund beside the purchase it
repays). transactions.bank_date keeps the bank's own date for such a row so syncs keep matching it while its
date stays where the owner put it. Null for every existing row. Runs on an empty database.
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.sql_identifiers import identifier_sql

revision: str = "0014bankdate"
down_revision: str | None = "0013creditmark"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _schemas(conn) -> list[str]:
    return [r[0] for r in conn.execute(sa.text(
        "SELECT table_schema FROM information_schema.tables WHERE table_name = 'transactions' AND table_schema LIKE 'tenant_%'"
    )).fetchall()]


def upgrade() -> None:
    conn = op.get_bind()
    for schema in _schemas(conn):
        conn.execute(identifier_sql("ALTER TABLE {schema}.transactions ADD COLUMN IF NOT EXISTS bank_date DATE", schema=schema))
    conn.execute(sa.text("SET search_path TO public"))


def downgrade() -> None:
    conn = op.get_bind()
    for schema in _schemas(conn):
        conn.execute(identifier_sql("ALTER TABLE {schema}.transactions DROP COLUMN IF EXISTS bank_date", schema=schema))
    conn.execute(sa.text("SET search_path TO public"))
