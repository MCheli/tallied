"""transaction pending flag
Revision ID: 0012pending
Revises: 0011walletfeed
Create Date: 2026-12-30

A provider row stored while pending keeps that flag, so a pending row the provider stops sending can be
marked as never posted under that id (services/released_holds.py) instead of counting forever. Rows
stored before this migration count as posted (false): only rows seen pending from now on are judged.
Runs on an empty database.
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.sql_identifiers import identifier_sql

revision: str = "0012pending"
down_revision: str | None = "0011walletfeed"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _schemas(conn) -> list[str]:
    return [r[0] for r in conn.execute(sa.text(
        "SELECT table_schema FROM information_schema.tables WHERE table_name = 'transactions' AND table_schema LIKE 'tenant_%'"
    )).fetchall()]


def upgrade() -> None:
    conn = op.get_bind()
    for schema in _schemas(conn):
        conn.execute(identifier_sql(
            "ALTER TABLE {schema}.transactions ADD COLUMN IF NOT EXISTS pending BOOLEAN DEFAULT false", schema=schema))
    conn.execute(sa.text("SET search_path TO public"))


def downgrade() -> None:
    conn = op.get_bind()
    for schema in _schemas(conn):
        conn.execute(identifier_sql("ALTER TABLE {schema}.transactions DROP COLUMN IF EXISTS pending", schema=schema))
    conn.execute(sa.text("SET search_path TO public"))
