"""Service for managing Postgres roles for tenant direct access."""
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import engine
from app.models.db_credential import DbCredential
from app.sql_identifiers import identifier_sql

logger = logging.getLogger("tallied")

# Each tld_* role may hold this many connections at once (psql, DBeaver and Excel open one or two each).
CONNECTION_LIMIT = 5


def _parse_db_host_port() -> tuple[str, int, str]:
    """Extract public-facing host, port, database for user connection strings.

    Uses FINANCE_DB_PUBLIC_HOST / FINANCE_DB_PUBLIC_PORT when set (production),
    otherwise falls back to the values in FINANCE_DATABASE_URL (local dev).
    """
    from urllib.parse import urlparse
    parsed = urlparse(settings.database_url)
    host = settings.db_public_host or parsed.hostname or "localhost"
    port = settings.db_public_port or parsed.port or 5432
    database = (parsed.path or "/tallied").lstrip("/")
    return host, port, database


def create_db_credential(tenant_schema: str, access_level: str = "read", expires_at: datetime | None = None) -> dict:
    """Create a Postgres role with access to the tenant schema.

    With `expires_at`, the role carries VALID UNTIL, so Postgres itself refuses the password after that
    time even if nobody lists or revokes the credential.

    Returns: {username, password, host, port, database, schema, connection_string}
    """
    username = f"tld_{tenant_schema[:20]}_{secrets.token_hex(4)}"
    password = secrets.token_urlsafe(24)
    host, port, database = _parse_db_host_port()

    with engine.connect() as conn:
        # Create role with login, a connection cap and (when set) an expiry
        create = "CREATE ROLE {role} LOGIN PASSWORD :pw CONNECTION LIMIT {limit}"
        params = {"pw": password}
        if expires_at:
            create += " VALID UNTIL :until"
            params["until"] = expires_at.astimezone(timezone.utc).isoformat()
        conn.execute(identifier_sql(create, role=username, limit=CONNECTION_LIMIT), params)

        if access_level == "readwrite":
            table_grants = (
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {role}",
                "ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {role}",
            )
        else:
            table_grants = (
                "GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {role}",
                "ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} GRANT SELECT ON TABLES TO {role}",
            )
        for template in (
            # SECURITY: Lock down the role. Revoke default public schema access
            "REVOKE ALL ON SCHEMA public FROM {role}",
            "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role}",
            # Lock search_path to only the tenant schema (hides other schemas in \dn)
            "ALTER ROLE {role} SET search_path TO {schema}",
            # Grant access ONLY to the specific tenant schema
            "GRANT USAGE ON SCHEMA {schema} TO {role}",
            *table_grants,
        ):
            conn.execute(identifier_sql(template, role=username, schema=tenant_schema))
        conn.commit()

    connection_string = (
        f"postgresql://{username}:{password}@{host}:{port}/{database}"
        f"?options=-csearch_path%3D{tenant_schema}"
    )

    return {
        "username": username,
        "password": password,  # only returned on creation
        "host": host,
        "port": port,
        "database": database,
        "schema": tenant_schema,
        "connection_string": connection_string,
    }


class RevokeFailed(Exception):
    """The Postgres role could not be dropped; it still exists and can still log in."""


_PLAIN_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def _plain_identifier(name: str) -> str:
    if not _PLAIN_IDENTIFIER.fullmatch(name):
        raise ValueError(f"Not a plain Postgres identifier: {name!r}")
    return name


def revoke_db_credential(username: str, tenant_schema: str) -> None:
    """Drop a Postgres role, revoking all access. A role that is already gone counts as revoked.

    The role only ever holds the grants create_db_credential gave it in `tenant_schema` (it owns nothing),
    so those are revoked explicitly before DROP ROLE. REASSIGN/DROP OWNED would need membership in the
    role, which the app's CREATEROLE (non-superuser) login does not have.
    Raises on any failure, so callers only mark the credential inactive once the role is really gone.
    """
    # Identifiers cannot be bound parameters. Both come from the server (the stored tld_* name this module
    # generated, the tenant's schema_name), never from a request, and must be plain lowercase identifiers.
    schema, role = _plain_identifier(tenant_schema), _plain_identifier(username)
    with engine.connect() as conn:
        exists = conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :u"), {"u": role}).first()
        if exists is None:
            logger.info("Database credential %s: role already gone", role)
            return
        schema_exists = conn.execute(
            text("SELECT 1 FROM pg_namespace WHERE nspname = :s"), {"s": schema}).first()
        statements = []
        if schema_exists is not None:
            statements += [
                f'ALTER DEFAULT PRIVILEGES IN SCHEMA "{schema}" REVOKE ALL ON TABLES FROM "{role}"',
                f'REVOKE ALL ON ALL TABLES IN SCHEMA "{schema}" FROM "{role}"',
                f'REVOKE ALL ON SCHEMA "{schema}" FROM "{role}"',
            ]
        statements.append(f'DROP ROLE "{role}"')
        for sql in statements:  # Semgrep false positive: only the two identifiers validated above are interpolated.
            conn.execute(text(sql))  # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
        conn.commit()
    logger.info(f"Revoked database credential: {username}")


def _tenant_schema(db: Session, tenant_id: int) -> str:
    from app.models.tenant import Tenant

    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise ValueError(f"Tenant {tenant_id} not found")
    return tenant.schema_name


def as_utc(value: datetime) -> datetime:
    # expires_at is a naive column: Postgres hands back what was written, without its offset (UTC).
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def issue_credential(db: Session, *, user_id: int, tenant_id: int, tenant_schema: str,
                     name: str, access_level: str, expires_in_days: int) -> tuple[DbCredential, dict]:
    """Create the Postgres role and its platform row. Returns (row, connection details incl. password)."""
    expires_at = datetime.now(timezone.utc) + timedelta(days=expires_in_days) if expires_in_days > 0 else None
    result = create_db_credential(tenant_schema, access_level, expires_at)
    credential = DbCredential(
        user_id=user_id,
        tenant_id=tenant_id,
        pg_username=result["username"],
        access_level=access_level,
        name=name,
        expires_at=expires_at.replace(tzinfo=None) if expires_at else None,
    )
    db.add(credential)
    db.commit()
    db.refresh(credential)
    return credential, result


def list_and_expire(db: Session, *, user_id: int, tenant_id: int) -> list[DbCredential]:
    """The user's credentials for the tenant, newest first, dropping the roles of any that have expired."""
    creds = db.execute(
        select(DbCredential).where(
            DbCredential.user_id == user_id,
            DbCredential.tenant_id == tenant_id,
        ).order_by(DbCredential.created_at.desc())
    ).scalars().all()

    now = datetime.now(timezone.utc)
    for c in creds:
        if c.is_active and c.expires_at and as_utc(c.expires_at) <= now:
            try:
                revoke_db_credential(c.pg_username, _tenant_schema(db, c.tenant_id))
            except Exception as e:  # stays active, so the next listing tries again; VALID UNTIL already stops logins
                logger.error("Failed to drop expired database credential %s; left active to retry: %s",
                             c.pg_username, e)
                continue
            c.is_active = False
    db.commit()
    return list(creds)


class LeftoverDbRoles(NamedTuple):
    """tld_* roles that no active db_credentials row accounts for, split by whether they can log in."""

    can_login: list[str]
    disabled: list[str]  # NOLOGIN: kept on purpose (e.g. disabled rather than dropped), not a login risk


def find_leftover_db_roles() -> LeftoverDbRoles:
    """tld_* Postgres roles that no active db_credentials row accounts for, sorted, split on rolcanlogin.

    Read-only: nothing here drops or alters a role; an admin decides.
    Returns empty lists on a database without pg_roles (the SQLite unit tests).
    """
    if engine.dialect.name != "postgresql":
        return LeftoverDbRoles([], [])
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT r.rolname, r.rolcanlogin FROM pg_roles r "
            "WHERE left(r.rolname, 4) = 'tld_' "
            "AND NOT EXISTS (SELECT 1 FROM public.db_credentials c "
            "                WHERE c.pg_username = r.rolname AND c.is_active) "
            "ORDER BY r.rolname"
        )).all()
    return LeftoverDbRoles(
        can_login=[name for name, can_login in rows if can_login],
        disabled=[name for name, can_login in rows if not can_login],
    )


def warn_about_leftover_db_roles() -> LeftoverDbRoles:
    """Log one warning naming leftover tld_* roles that can still log in. Never raises.

    Leftover roles set NOLOGIN are only logged at info level: they are kept on purpose and cannot log in.
    """
    try:
        leftover = find_leftover_db_roles()
    except Exception:
        logger.exception("Could not check for leftover database credential roles")
        return LeftoverDbRoles([], [])
    if leftover.can_login:
        logger.warning(
            "%d database role(s) named tld_* have no active database credential and can still log in: %s. "
            "Set them NOLOGIN or drop them by hand once checked (DROP ROLE after revoking their grants).",
            len(leftover.can_login), ", ".join(leftover.can_login),
        )
    if leftover.disabled:
        logger.info(
            "%d database role(s) named tld_* have no active database credential and are disabled (NOLOGIN): %s.",
            len(leftover.disabled), ", ".join(leftover.disabled),
        )
    return leftover


def revoke_credential(db: Session, credential: DbCredential) -> None:
    """Drop the role, then mark the row inactive. A role already gone counts as dropped.

    If the drop fails the row stays active (the role can still log in) and RevokeFailed is raised.
    """
    try:
        revoke_db_credential(credential.pg_username, _tenant_schema(db, credential.tenant_id))
    except Exception as e:
        logger.error("Failed to drop Postgres role %s; credential left active: %s", credential.pg_username, e)
        raise RevokeFailed(f"Could not drop database role {credential.pg_username}; it is still active.") from e
    credential.is_active = False
    db.commit()
