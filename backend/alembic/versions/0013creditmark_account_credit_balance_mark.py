"""account credit balance mark
Revision ID: 0013creditmark
Revises: 0012pending
Create Date: 2026-12-31

Some card feeds send a balance the bank owes the owner (a credit) with the same sign as a debt. The owner can
mark the figure as a credit; the sync then stores it as positive while the feed keeps sending that figure
(services/card_credit.py). Runs on an empty database.
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.sql_identifiers import identifier_sql

revision: str = "0013creditmark"
down_revision: str | None = "0012pending"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _schemas(conn) -> list[str]:
    return [r[0] for r in conn.execute(sa.text(
        "SELECT table_schema FROM information_schema.tables WHERE table_name = 'accounts' AND table_schema LIKE 'tenant_%'"
    )).fetchall()]


def upgrade() -> None:
    conn = op.get_bind()
    for schema in _schemas(conn):
        conn.execute(identifier_sql(
            "ALTER TABLE {schema}.accounts ADD COLUMN IF NOT EXISTS credit_balance_mark NUMERIC(19, 4)", schema=schema))
    conn.execute(sa.text("SET search_path TO public"))


def downgrade() -> None:
    conn = op.get_bind()
    for schema in _schemas(conn):
        conn.execute(identifier_sql("ALTER TABLE {schema}.accounts DROP COLUMN IF EXISTS credit_balance_mark", schema=schema))
    conn.execute(sa.text("SET search_path TO public"))
