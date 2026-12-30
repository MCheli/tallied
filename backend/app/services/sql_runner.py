"""Read-only SQL runner for the Database page.

Isolation is enforced by Postgres, not by parsing:

- the query runs on its own connection, logged in as `tallied_sql_runner_<schema>`,
  a LOGIN role of its own for each tenant with no superuser rights, no membership
  in any other role, no privileges on `public` and SELECT on that tenant's schema
  only. The application role's connection is never used, so there is no role to
  RESET back to: platform tables, other tenants, pg_authid, pg_read_file and
  friends are refused by the server however the query names them;
- `search_path` is set to the tenant schema alone for the transaction (and as the
  role's default);
- the transaction is READ ONLY and has a statement timeout (both also role defaults);
- the query runs as a subquery under the runner's own LIMIT (MAX_ROWS), whatever LIMIT it carries,
  and its rows are only sent while they add up to at most MAX_RESULT_BYTES. EXPLAIN cannot be a
  subquery, so its plan is measured once fetched and refused above the same limit;
- queries may not call functions that change settings or run SQL passed as a string,
  nor use Unicode-escaped identifiers (defence in depth).

A tenant's role is created (or, for a role made before 2026-12-04, given LOGIN) and
granted SELECT on its schema the first time that tenant runs a query in a process.
Its password is derived from FINANCE_SQL_RUNNER_SECRET (falling back to
FINANCE_SECRET_KEY) with PBKDF2, so nothing is stored and the app sets the same password
again on every first use, which also follows a changed secret. The application role
needs CREATEROLE for this, as it does for the tld_* credential roles. pg_hba must only
admit these roles from the Docker network (docs/DEPLOYING.md). The single shared
`tallied_sql_runner` role used before 2026-10-31 is dropped the first time this code runs.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import json
import logging
import re
import threading

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import settings
from app.database import engine
from app.sql_identifiers import identifier_sql

logger = logging.getLogger("tallied.sql_runner")

LEGACY_SHARED_ROLE = "tallied_sql_runner"
RUNNER_ROLE_PREFIX = "tallied_sql_runner_"
SCHEMA_NAME_RE = re.compile(r"^tenant_[a-z0-9_]{1,40}$")
STATEMENT_TIMEOUT_MS = 5000
MAX_ROWS = 1000
MAX_RESULT_BYTES = 20_000_000  # the rows as text, measured in the database before they are sent
RUNNER_CONNECTION_LIMIT = 3
RUNNER_PASSWORD_KDF_ROUNDS = 100_000  # cached per role, so paid once per process

ALLOWED_FIRST_WORDS = ("SELECT", "WITH", "EXPLAIN")
DANGEROUS_WORDS = ("DROP", "DELETE", "INSERT", "UPDATE", "ALTER", "CREATE", "TRUNCATE", "GRANT", "REVOKE", "COPY")
# Defence in depth; the role and search_path are what actually isolate the query.
QUALIFIED_SCHEMA_RE = re.compile(r'"?\b(public|pg_catalog|pg_\w+|information_schema|tenant_\w*)"?\s*\.', re.IGNORECASE)
SET_RE = re.compile(r"\b(SET|RESET)\s+(LOCAL\s+|SESSION\s+)?(ROLE|search_path|statement_timeout|transaction)\b", re.IGNORECASE)
# Settings changes and SQL run from a string (query_to_xml* and friends could call set_config again).
# Whole names only, so identifiers like receipts_status or an alias accounts_stats still run.
BLOCKED_FUNCTION_RE = re.compile(
    r'\b(set_config|query_to_xml\w*|ts_stat|ts_rewrite|dblink\w*)\b|\bU&\s*"', re.IGNORECASE
)

_granted_schemas: set[str] = set()
_runner_engines: dict[str, Engine] = {}
_legacy_checked = False
_lock = threading.Lock()


class QueryRejected(ValueError):
    """The query was refused before reaching the database."""


class RunnerUnavailable(RuntimeError):
    """The runner role could not be set up or reached, e.g. the application role lacks CREATEROLE."""


def validate_sql(sql: str, limit: int) -> str:
    """Return the SQL to run (with a LIMIT added) or raise QueryRejected."""
    sql = sql.strip().rstrip(";").strip()
    if not sql:
        raise QueryRejected("Empty query")
    first_word = sql.split()[0].upper()
    if first_word not in ALLOWED_FIRST_WORDS:
        raise QueryRejected(f"Only SELECT queries are allowed. Got: {first_word}")
    if ";" in sql:
        raise QueryRejected("One statement at a time")
    padded = f" {sql.upper()} "
    for word in DANGEROUS_WORDS:
        if f" {word} " in padded:
            raise QueryRejected(f"Dangerous keyword detected: {word}")
    if QUALIFIED_SCHEMA_RE.search(sql):
        raise QueryRejected("Schema-qualified table names are not allowed")
    if SET_RE.search(sql):
        raise QueryRejected("Session settings cannot be changed")
    if BLOCKED_FUNCTION_RE.search(sql):
        raise QueryRejected("That function is not available in the SQL runner")
    limit = max(1, min(int(limit), MAX_ROWS))
    if not re.search(r"\bLIMIT\b", sql, re.IGNORECASE):
        sql = f"{sql} LIMIT {limit}"
    return sql


def runner_role(schema: str) -> str:
    """The runner role for one tenant schema. The schema name is validated because it becomes an identifier."""
    if not SCHEMA_NAME_RE.match(schema):
        raise QueryRejected("Invalid tenant schema")
    return f"{RUNNER_ROLE_PREFIX}{schema}"


@functools.cache
def runner_password(role: str) -> str:
    """The role's login password, derived from the runner secret and the role name; never stored."""
    secret = settings.sql_runner_secret or settings.secret_key
    digest = hashlib.pbkdf2_hmac("sha256", secret.encode(), f"tallied-sql-runner:{role}".encode(),
                                 RUNNER_PASSWORD_KDF_ROUNDS)
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def ensure_runner_role(schema: str) -> str:
    """Create the tenant's runner login role if missing, set its password and grant it SELECT on `schema`
    (once per process)."""
    role = runner_role(schema)
    with _lock:
        if schema in _granted_schemas:
            return role
        try:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                _retire_legacy_shared_role(conn)
                _ensure_role(conn, role, schema)
                for template in (
                    "GRANT USAGE ON SCHEMA {schema} TO {role}",
                    "GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {role}",
                    "GRANT SELECT ON ALL SEQUENCES IN SCHEMA {schema} TO {role}",
                    "ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} GRANT SELECT ON TABLES TO {role}",
                ):
                    conn.execute(identifier_sql(template, schema=schema, role=role))
        except SQLAlchemyError as e:
            # Only the SQL runner is affected; not cached, so it is retried once the role is fixed.
            logger.error("Could not set up %s (the database role needs CREATEROLE): %s",
                         role, getattr(e, "orig", None) or type(e).__name__)
            raise RunnerUnavailable(
                "The SQL runner is unavailable: the database role cannot create its query role "
                "(it needs CREATEROLE). See docs/DEPLOYING.md."
            ) from None
        _granted_schemas.add(schema)
    return role


def _ensure_role(conn: Connection, role: str, schema: str) -> None:
    exists = conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).scalar()
    if not exists:
        # A new role holds no grants of its own; what PUBLIC may do in `public` is locked down by
        # scripts/setup_postgres_roles.py (no table grants to PUBLIC).
        conn.execute(identifier_sql("CREATE ROLE {role} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT",
                                    role=role))
        logger.info("Created %s role", role)
    # Every first use in a process: LOGIN with the derived password (roles made before 2026-12-04 were
    # NOLOGIN and used through SET ROLE) and the role's own defaults, in case a query ever ran without ours.
    # Only attributes a CREATEROLE non-superuser may name: on PostgreSQL 16 even NOSUPERUSER, NOCREATEDB,
    # NOREPLICATION or NOBYPASSRLS in ALTER ROLE need that privilege. CREATE ROLE above set them, and an app
    # role without them cannot grant them back.
    conn.execute(
        identifier_sql("ALTER ROLE {role} LOGIN NOCREATEROLE NOINHERIT CONNECTION LIMIT {limit} PASSWORD :pw",
                       role=role, limit=RUNNER_CONNECTION_LIMIT),
        {"pw": runner_password(role)},
    )
    conn.execute(identifier_sql("ALTER ROLE {role} SET search_path TO {schema}", role=role, schema=schema))
    conn.execute(identifier_sql("ALTER ROLE {role} SET default_transaction_read_only TO on", role=role))
    conn.execute(identifier_sql("ALTER ROLE {role} SET statement_timeout TO {ms}", role=role,
                                ms=STATEMENT_TIMEOUT_MS))
    # The role must belong to nothing: before 2026-12-04 the app role was granted membership the other
    # way round (app -> runner), which is harmless, but nothing may make the runner a member of anything.
    memberships = conn.execute(
        text("SELECT r.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid "
             "JOIN pg_roles u ON u.oid = m.member WHERE u.rolname = :r"),
        {"r": role},
    ).scalars().all()
    for parent in memberships:
        conn.execute(identifier_sql("REVOKE {parent} FROM {role}", parent=parent, role=role))
        logger.warning("Revoked %s's membership in %s", role, parent)


def _runner_engine(role: str) -> Engine:
    """An engine that logs in as `role` on the application's database. No pool: the page is used rarely and
    an idle connection per tenant would only count against the role's connection limit."""
    with _lock:
        eng = _runner_engines.get(role)
        if eng is None:
            url = engine.url.set(username=role, password=runner_password(role))  # same host and database
            eng = create_engine(url, poolclass=NullPool)
            _runner_engines[role] = eng
        return eng


def _retire_legacy_shared_role(conn: Connection) -> None:
    """Drop the pre-2026-10-31 shared runner role, which could read every tenant it had been granted."""
    global _legacy_checked
    if _legacy_checked:
        return
    _legacy_checked = True
    if not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": LEGACY_SHARED_ROLE}).scalar():
        return
    try:
        # DROP OWNED revokes its grants in this database
        conn.execute(identifier_sql("DROP OWNED BY {role}", role=LEGACY_SHARED_ROLE))
        conn.execute(identifier_sql("DROP ROLE {role}", role=LEGACY_SHARED_ROLE))
        logger.info("Dropped the shared %s role", LEGACY_SHARED_ROLE)
    except SQLAlchemyError:
        # Unused from now on, but it still holds SELECT on tenant schemas: say how to remove it by hand.
        logger.warning("Could not drop the shared %s role; as a superuser run: DROP OWNED BY %s; DROP ROLE %s;",
                       LEGACY_SHARED_ROLE, LEGACY_SHARED_ROLE, LEGACY_SHARED_ROLE, exc_info=True)


def capped_sql(sql: str) -> str:
    """`sql` as a subquery under the runner's own LIMIT, so the database returns at most MAX_ROWS rows
    whatever the query's own LIMIT says. The newlines keep a trailing `--` comment from swallowing the
    wrapper. EXPLAIN is not a query expression and returns a plan, so it runs as written."""
    if sql.split(None, 1)[0].upper() == "EXPLAIN":
        return sql
    return f"SELECT * FROM (\n{sql}\n) AS runner_result LIMIT {MAX_ROWS}"


def sized_sql(sql: str) -> str:
    """PostgreSQL only: `capped_sql(sql)` run once (MATERIALIZED), with the size of its rows as text in a
    leading column and the rows themselves joined on only while that size is within MAX_RESULT_BYTES. The
    database, not the web process, holds a result that is too large. Always returns at least one row:
    the size, then NULLs when there are no rows to show. `r.*` is the whole row whatever its columns are
    called (a bare `r` would be the query's own column of that name, if it has one)."""
    return (
        "WITH runner_rows AS MATERIALIZED (\n"
        f"{capped_sql(sql)}\n"
        "), runner_size AS (\n"
        "SELECT coalesce(sum(octet_length((r.*)::text)), 0) AS n FROM runner_rows AS r\n"
        ")\n"
        "SELECT s.n AS runner_result_bytes, rr.* FROM runner_size AS s "
        f"LEFT JOIN runner_rows AS rr ON s.n <= {MAX_RESULT_BYTES}"
    )


def _fetch(conn: Connection, sql: str) -> tuple[list[str], list]:
    """The one place the runner hands SQL to the database: column names and at most MAX_ROWS rows."""
    result = conn.execute(text(sql))
    columns = list(result.keys())
    rows = result.fetchmany(MAX_ROWS)
    result.close()
    return columns, rows


def _execute(conn: Connection, sql: str, shown: str) -> dict:
    """Run `sql` (already capped) and report `shown`, the query as the page sent it."""
    columns, fetched = _fetch(conn, sql)
    rows = [dict(zip(columns, row)) for row in fetched]
    return {"columns": columns, "rows": rows, "row_count": len(rows), "query": shown}


def _reject_if_too_large(size: int, advice: str) -> None:
    if size > MAX_RESULT_BYTES:
        raise QueryRejected(
            f"Result too large ({size / 1_000_000:.1f} MB; the limit is {MAX_RESULT_BYTES // 1_000_000} MB). "
            + advice
        )


def plan_bytes(rows: list) -> int:
    """The size of an EXPLAIN result as text: plan lines (TEXT, YAML, XML) are strings; FORMAT JSON
    arrives already parsed, so it is measured as JSON again."""
    return sum(
        len(v.encode()) if isinstance(v, str) else len(json.dumps(v, default=str).encode())
        for row in rows for v in row if v is not None
    )


def _execute_sized(conn: Connection, sql: str, shown: str) -> dict:
    """PostgreSQL: run `sql` under the row cap and the result size cap. Raises QueryRejected when the
    result is larger than MAX_RESULT_BYTES. EXPLAIN returns a plan, not rows, and cannot be a subquery, so
    it runs as written and its plan is measured here: VERBOSE output lists repeat at every plan node and can
    reach tens of MB from a query of a few hundred KB within the statement timeout. The plan is in this
    process until it is measured, bounded by what the server can write before the timeout."""
    if sql.split(None, 1)[0].upper() == "EXPLAIN":
        columns, fetched = _fetch(conn, sql)
        _reject_if_too_large(plan_bytes(fetched), "Leave out VERBOSE or explain a smaller query.")
        rows = [dict(zip(columns, row)) for row in fetched]
        return {"columns": columns, "rows": rows, "row_count": len(rows), "query": shown}
    # The size is read by position: the query may have a column with the size column's name.
    columns, fetched = _fetch(conn, sized_sql(sql))
    columns = columns[1:]
    size = int(fetched[0][0] or 0) if fetched else 0
    _reject_if_too_large(size, "Select fewer rows or columns.")
    rows = [dict(zip(columns, row[1:])) for row in fetched] if size else []
    return {"columns": columns, "rows": rows, "row_count": len(rows), "query": shown}


def run_readonly_query(db: Session, schema: str, sql: str, limit: int = 100) -> dict:
    """Execute `sql` for `schema` as the tenant's runner role. Raises QueryRejected, RunnerUnavailable or
    sqlalchemy errors from the query itself."""
    sql = validate_sql(sql, limit)
    if db.get_bind().dialect.name != "postgresql":
        # SQLite unit tests: no roles to log in as; the validation above is what is under test.
        try:
            return _execute(db.connection(), capped_sql(sql), sql)
        finally:
            db.rollback()

    role = ensure_runner_role(schema)
    try:
        conn = _runner_engine(role).connect()
    except OperationalError as e:
        logger.error("SQL runner could not log in as %s (pg_hba or password): %s", role, type(e.orig).__name__)
        raise RunnerUnavailable("The SQL runner is unavailable: its query role could not connect. "
                                "See docs/DEPLOYING.md.") from None
    with conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(identifier_sql("SET LOCAL statement_timeout = {ms}", ms=STATEMENT_TIMEOUT_MS))
        conn.execute(identifier_sql("SET LOCAL search_path TO {schema}", schema=schema))
        try:
            return _execute_sized(conn, sql, sql)
        finally:
            conn.rollback()
