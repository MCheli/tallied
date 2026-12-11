"""forwarding address verification
Revision ID: 0009fwdverify
Revises: 0008syncwarn
Create Date: 2026-12-11

Forwarding addresses were first-come with no proof of ownership, so receipts routed by envelope
sender to whoever registered the address first. Registration now issues a one-time code (its HMAC
and expiry are stored) and an address routes only once an email from it carries the code
(verified_at). email_forwarding_addresses is a platform table in `public`, so this revision does
not iterate tenant schemas. Runs on an empty database (0001platform already creates the columns
from the model there, hence IF NOT EXISTS).

Rows registered before this revision: see CARRY_OVER_AS_VERIFIED.
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0009fwdverify"
down_revision: str | None = "0008syncwarn"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Rows that exist before this revision were registered by the household's own members, so they are
# carried over as verified (verified_at = created_at) and keep routing receipts. To require every
# existing address to prove ownership instead, set this to False: those rows then stay pending with
# no code, stop routing, and each member presses "Get a new code" on Settings → Email Receipts.
# (Once this revision has run somewhere, make that switch a new revision running
# `UPDATE public.email_forwarding_addresses SET verified_at = NULL WHERE verification_code_hash IS NULL`
# rather than editing this one.)
CARRY_OVER_AS_VERIFIED = True

TABLE = "public.email_forwarding_addresses"


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS verification_code_hash VARCHAR(64)"))
    conn.execute(sa.text(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS verification_expires_at TIMESTAMP WITHOUT TIME ZONE"))
    conn.execute(sa.text(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS verified_at TIMESTAMP WITHOUT TIME ZONE"))
    if CARRY_OVER_AS_VERIFIED:
        conn.execute(sa.text(
            f"UPDATE {TABLE} SET verified_at = COALESCE(created_at, (now() AT TIME ZONE 'utc')) "
            "WHERE verified_at IS NULL AND verification_code_hash IS NULL"
        ))


def downgrade() -> None:
    conn = op.get_bind()
    # Rows are kept: after a downgrade every row routes again, which is the pre-0009 behaviour.
    conn.execute(sa.text(f"ALTER TABLE {TABLE} DROP COLUMN IF EXISTS verified_at"))
    conn.execute(sa.text(f"ALTER TABLE {TABLE} DROP COLUMN IF EXISTS verification_expires_at"))
    conn.execute(sa.text(f"ALTER TABLE {TABLE} DROP COLUMN IF EXISTS verification_code_hash"))
