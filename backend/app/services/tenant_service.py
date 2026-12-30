"""Tenant schema management — create tenant schemas and open sessions bound to them.

`tenant_session(schema)` is the one way to get a Session that stays on a tenant
schema across commits. A bare `SET search_path` is undone by the pool-checkout
listener in app.database as soon as the connection is recycled (which happens
after every commit), so every tenant-scoped code path (request dependency, email
webhook, scheduler, seed) must go through this helper.
"""
import logging
from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.database import Base, SessionLocal, engine
from app.sql_identifiers import identifier_sql

logger = logging.getLogger("tallied.tenant")

# Tables that live in the public schema (not per-tenant)
PLATFORM_TABLES = {
    "users",
    "tenants",
    "tenant_memberships",
    "api_keys",
    "api_usage_logs",
    "db_credentials",
    "webhook_subscriptions",
    "audit_logs",
    "alembic_version",
    "email_forwarding_addresses",
    "wallet_feeds",
}


def platform_tables():
    """SQLAlchemy Table objects for the public schema, in dependency order."""
    import app.models  # noqa: F401 — make sure every model is registered on Base.metadata

    return [t for t in Base.metadata.sorted_tables if t.name in PLATFORM_TABLES]


def tenant_tables():
    """SQLAlchemy Table objects that live in each tenant schema, in dependency order."""
    import app.models  # noqa: F401

    return [t for t in Base.metadata.sorted_tables if t.name not in PLATFORM_TABLES]


def create_tenant_schema(schema_name: str):
    """Create a new PostgreSQL schema and populate it with all financial tables."""
    with engine.connect() as conn:
        conn.execute(identifier_sql("CREATE SCHEMA IF NOT EXISTS {schema}", schema=schema_name))
        conn.execute(search_path_sql(schema_name, include_public=False))
        Base.metadata.create_all(bind=conn, tables=tenant_tables())
        conn.commit()


def drop_tenant_schema(schema_name: str):
    """Drop a tenant's schema and all its data. Use with caution."""
    with engine.connect() as conn:
        conn.execute(identifier_sql("DROP SCHEMA IF EXISTS {schema} CASCADE", schema=schema_name))
        conn.commit()


class TenantLimitReached(Exception):
    """The user already owns the most households a user may create (settings.max_owned_tenants_per_user)."""


def owned_tenant_count(db: Session, user_id: int) -> int:
    from sqlalchemy import func, select

    from app.models.tenant import TenantMembership

    return db.execute(select(func.count(TenantMembership.id)).where(
        TenantMembership.user_id == user_id, TenantMembership.role == "owner")).scalar_one()


def create_owned_tenant(db: Session, *, user_id: int, display_name: str):
    """Create a household (tenant row, schema, owner membership) for `user_id` and commit.

    Each household is a Postgres schema, so a user may own at most settings.max_owned_tenants_per_user
    (disabled or not: the schema still exists). Raises TenantLimitReached past that.
    """
    from app.config import settings
    from app.models.tenant import Tenant, TenantMembership

    limit = settings.max_owned_tenants_per_user
    if owned_tenant_count(db, user_id) >= limit:
        raise TenantLimitReached(
            f"You already own {limit} households, the most one account may create. "
            "An administrator can raise FINANCE_MAX_OWNED_TENANTS_PER_USER.")
    schema_name = Tenant.generate_schema_name()
    tenant = Tenant(slug=schema_name, display_name=display_name, schema_name=schema_name)
    db.add(tenant)
    db.flush()
    create_tenant_schema(schema_name)
    db.add(TenantMembership(user_id=user_id, tenant_id=tenant.id, role="owner", is_default=False))
    db.commit()
    return tenant


def validate_schema_name(schema: str) -> bool:
    from app.models.tenant import Tenant

    return Tenant.validate_schema_name(schema)


def search_path_sql(schema: str, *, include_public: bool = True):
    """`SET search_path TO "<schema>"[, public]` for a schema name that is a plain identifier."""
    template = "SET search_path TO {schema}, public" if include_public else "SET search_path TO {schema}"
    return identifier_sql(template, schema=schema)


def attach_tenant_search_path(db: Session, schema: str, *, include_public: bool = True):
    """Make an existing Session resolve `schema` on every transaction (survives commits).

    Returns the listener so the caller can `event.remove(db, "after_begin", listener)`.
    Prefer `tenant_session()`; this exists for scripts that already hold a session.
    """
    if not validate_schema_name(schema):
        raise ValueError(f"Invalid tenant schema name: {schema!r}")
    set_path = search_path_sql(schema, include_public=include_public)

    def _set_search_path(session, transaction, connection):
        connection.execute(set_path)

    event.listen(db, "after_begin", _set_search_path)
    db.connection().execute(set_path)
    return _set_search_path


@contextmanager
def tenant_session(schema: str, *, include_public: bool = True, read_only: bool = False) -> Generator[Session]:
    """Yield a Session whose search_path is the tenant schema on every transaction.

    `include_public=True` appends `public` so ORM queries that join platform
    tables from a tenant session keep working; pass False for anything that must
    not resolve platform tables (the SQL runner does its own SET LOCAL instead).

    The session is rolled back and closed on exit; callers commit explicitly.
    `read_only=True` makes every transaction READ ONLY in Postgres (the public demo).
    """
    if not validate_schema_name(schema):
        raise ValueError(f"Invalid tenant schema name: {schema!r}")

    set_path = search_path_sql(schema, include_public=include_public)

    read_only = read_only and SessionLocal.kw["bind"].dialect.name == "postgresql"

    def _set_search_path(session, transaction, connection):
        if read_only:
            connection.execute(text("SET TRANSACTION READ ONLY"))
        connection.execute(set_path)

    db = SessionLocal()
    event.listen(db, "after_begin", _set_search_path)
    try:
        # Force a connection + transaction so search_path is set immediately
        db.connection().execute(set_path)
        yield db
    finally:
        event.remove(db, "after_begin", _set_search_path)
        try:
            db.rollback()
        except Exception:  # pragma: no cover - connection already gone
            logger.debug("Rollback on tenant session close failed (connection already gone?)", exc_info=True)
        db.close()
