"""sync job link alerts
Revision ID: 0010linkalerts
Revises: 0009fwdverify
Create Date: 2026-12-30

A bank link that needs a new sign-in is logged as BANK LINK DOWN / RESTORED after scheduled syncs
(services/bank_link_health.py). Each sync job keeps the lines logged after it, so a scheduler
restart does not log them again and the weekly recap knows which weeks a bank was missing from.
Runs on an empty database.
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.sql_identifiers import identifier_sql

revision: str = "0010linkalerts"
down_revision: str | None = "0009fwdverify"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _schemas(conn) -> list[str]:
    return [r[0] for r in conn.execute(sa.text(
        "SELECT table_schema FROM information_schema.tables WHERE table_name = 'sync_jobs' AND table_schema LIKE 'tenant_%'"
    )).fetchall()]


def upgrade() -> None:
    conn = op.get_bind()
    for schema in _schemas(conn):
        conn.execute(identifier_sql("ALTER TABLE {schema}.sync_jobs ADD COLUMN IF NOT EXISTS link_alerts JSON", schema=schema))
    conn.execute(sa.text("SET search_path TO public"))


def downgrade() -> None:
    conn = op.get_bind()
    for schema in _schemas(conn):
        conn.execute(identifier_sql("ALTER TABLE {schema}.sync_jobs DROP COLUMN IF EXISTS link_alerts", schema=schema))
    conn.execute(sa.text("SET search_path TO public"))
