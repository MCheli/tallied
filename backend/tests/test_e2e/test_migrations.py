"""The Alembic chain builds an empty database (NFR-MIG-001).

Creates a scratch database next to the e2e one, runs `alembic upgrade head`
against it, checks every platform table exists and a tenant schema can be
created, then drops the scratch database.
"""
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from tests.test_e2e.conftest import PG_URL

pytestmark = pytest.mark.e2e

BACKEND_DIR = __import__("pathlib").Path(__file__).resolve().parents[2]


def _with_database(url: str, dbname: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{dbname}", parts.query, parts.fragment))


@pytest.fixture
def scratch_database():
    name = f"tallied_migtest_{uuid.uuid4().hex[:8]}"
    admin = create_engine(PG_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield _with_database(PG_URL, name)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_alembic_upgrade_head_builds_an_empty_database(scratch_database, monkeypatch):
    from app.config import settings
    from app.services.tenant_service import PLATFORM_TABLES

    monkeypatch.setattr(settings, "database_url", scratch_database)
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(cfg, "head")

    engine = create_engine(scratch_database)
    try:
        with engine.connect() as conn:
            public = {r[0] for r in conn.execute(text(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            ))}
            assert PLATFORM_TABLES <= public, f"missing platform tables: {PLATFORM_TABLES - public}"
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            assert version

            # A tenant schema can be built the way the app does it
            from app.services.tenant_service import tenant_tables
            from app.database import Base
            conn.execute(text('CREATE SCHEMA "tenant_migtest01"'))
            conn.execute(text('SET search_path TO "tenant_migtest01"'))
            Base.metadata.create_all(bind=conn, tables=tenant_tables())
            conn.commit()
            n = conn.execute(text(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'tenant_migtest01'"
            )).scalar()
            assert n >= 20
    finally:
        engine.dispose()


def test_0009_carries_existing_forwarding_addresses_over_as_verified_and_downgrades(scratch_database, monkeypatch):
    """0009fwdverify adds the verification columns; rows registered before it keep routing (verified_at set)."""
    from app.config import settings

    monkeypatch.setattr(settings, "database_url", scratch_database)
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(cfg, "0008syncwarn")

    engine = create_engine(scratch_database)
    cols = ("verification_code_hash", "verification_expires_at", "verified_at")

    def columns(conn):
        return {r[0] for r in conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'email_forwarding_addresses'"))}

    try:
        with engine.begin() as conn:
            # 0001platform builds tables from today's model; put the table back in its pre-0009 shape
            for c in cols:
                conn.execute(text(f"ALTER TABLE email_forwarding_addresses DROP COLUMN {c}"))
            conn.execute(text("INSERT INTO users (email, password_hash, display_name, auth_provider, is_admin, is_active, status) "
                              "VALUES ('claudius@tallied.dev', '', 'Claudius', 'local', false, true, 'active')"))
            conn.execute(text("INSERT INTO tenants (slug, display_name, schema_name, is_active) "
                              "VALUES ('claudius', 'Banks', 'tenant_claudius', true)"))
            conn.execute(text("INSERT INTO email_forwarding_addresses (user_id, tenant_id, email, is_active, created_at) "
                              "SELECT u.id, t.id, 'claudius@example.test', true, '2026-01-02 03:04:05' FROM users u, tenants t"))

        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            assert set(cols) <= columns(conn)
            verified_at, code = conn.execute(text(
                "SELECT verified_at, verification_code_hash FROM email_forwarding_addresses")).one()
            assert str(verified_at) == "2026-01-02 03:04:05" and code is None

        command.downgrade(cfg, "0008syncwarn")
        with engine.connect() as conn:
            assert not set(cols) & columns(conn)
            assert conn.execute(text("SELECT count(*) FROM email_forwarding_addresses")).scalar() == 1
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_0012_adds_the_pending_flag_to_every_tenant_and_downgrades(scratch_database, monkeypatch):
    """0012pending adds transactions.pending in each tenant schema; rows stored before it count as posted."""
    from app.config import settings
    from app.database import Base
    from app.services.tenant_service import tenant_tables

    monkeypatch.setattr(settings, "database_url", scratch_database)
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(cfg, "0011walletfeed")

    engine = create_engine(scratch_database)

    def has_pending(conn, schema):
        return conn.execute(text(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = :s "
            "AND table_name = 'transactions' AND column_name = 'pending'"), {"s": schema}).scalar() == 1

    try:
        with engine.begin() as conn:
            for schema in ("tenant_migtest01", "tenant_migtest02"):
                conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                conn.execute(text(f'SET search_path TO "{schema}"'))
                Base.metadata.create_all(bind=conn, tables=tenant_tables())
                conn.execute(text("ALTER TABLE transactions DROP COLUMN pending"))  # the pre-0012 shape
                conn.execute(text("INSERT INTO transactions (id, date, amount, merchant, is_recurring) "
                                  "VALUES ('simplefin-T1', '2026-11-02', -12.50, 'Corner Bakery', false)"))
            conn.execute(text("SET search_path TO public"))

        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            for schema in ("tenant_migtest01", "tenant_migtest02"):
                assert has_pending(conn, schema)
                assert conn.execute(text(f'SELECT pending FROM "{schema}".transactions')).scalar() is False

        command.downgrade(cfg, "0011walletfeed")
        with engine.connect() as conn:
            assert not has_pending(conn, "tenant_migtest01")
            assert conn.execute(text('SELECT count(*) FROM "tenant_migtest01".transactions')).scalar() == 1
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_0013_adds_the_credit_mark_to_every_tenant_and_downgrades(scratch_database, monkeypatch):
    """0013creditmark adds accounts.credit_balance_mark in each tenant schema, empty for existing accounts."""
    from app.config import settings
    from app.database import Base
    from app.services.tenant_service import tenant_tables

    monkeypatch.setattr(settings, "database_url", scratch_database)
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(cfg, "0012pending")
    engine = create_engine(scratch_database)

    def has_mark(conn, schema):
        return conn.execute(text(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = :s "
            "AND table_name = 'accounts' AND column_name = 'credit_balance_mark'"), {"s": schema}).scalar() == 1

    try:
        with engine.begin() as conn:
            for schema in ("tenant_migtest01", "tenant_migtest02"):
                conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                conn.execute(text(f'SET search_path TO "{schema}"'))
                Base.metadata.create_all(bind=conn, tables=tenant_tables())
                conn.execute(text("ALTER TABLE accounts DROP COLUMN credit_balance_mark"))  # the pre-0013 shape
                conn.execute(text("INSERT INTO accounts (id, name, account_type, display_group, include_in_nw, is_active) "
                                  "VALUES ('visa', 'Rewards Visa', 'credit_card', 'Credit Cards', true, true)"))
            conn.execute(text("SET search_path TO public"))
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            for schema in ("tenant_migtest01", "tenant_migtest02"):
                assert has_mark(conn, schema)
                assert conn.execute(text(f'SELECT credit_balance_mark FROM "{schema}".accounts')).scalar() is None
        command.downgrade(cfg, "0012pending")
        with engine.connect() as conn:
            assert not has_mark(conn, "tenant_migtest01")
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_0014_adds_the_bank_date_to_every_tenant_and_downgrades(scratch_database, monkeypatch):
    """0014bankdate adds transactions.bank_date (empty) in each tenant schema."""
    from app.config import settings
    from app.database import Base
    from app.services.tenant_service import tenant_tables

    monkeypatch.setattr(settings, "database_url", scratch_database)
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(cfg, "0013creditmark")
    engine = create_engine(scratch_database)

    def has(conn, schema):
        return conn.execute(text("SELECT count(*) FROM information_schema.columns WHERE table_schema = :s "
                                 "AND table_name = 'transactions' AND column_name = 'bank_date'"), {"s": schema}).scalar() == 1

    try:
        with engine.begin() as conn:
            for schema in ("tenant_migtest01", "tenant_migtest02"):
                conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                conn.execute(text(f'SET search_path TO "{schema}"'))
                Base.metadata.create_all(bind=conn, tables=tenant_tables())
                conn.execute(text("ALTER TABLE transactions DROP COLUMN bank_date"))   # the pre-0014 shape
                conn.execute(text("INSERT INTO transactions (id, date, amount, merchant, is_recurring) "
                                  "VALUES ('simplefin-T1', '2026-11-02', 40.00, 'Check Deposit', false)"))
            conn.execute(text("SET search_path TO public"))
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            for schema in ("tenant_migtest01", "tenant_migtest02"):
                assert has(conn, schema)
                assert conn.execute(text(f'SELECT bank_date FROM "{schema}".transactions')).scalar() is None
        command.downgrade(cfg, "0013creditmark")
        with engine.connect() as conn:
            assert not has(conn, "tenant_migtest01")
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()
