"""Security regressions: API key permissions, suspended users, legacy mount, webhook URLs, SQL runner guards."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi import HTTPException
import jwt
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from app import dependencies
from app.config import settings
from app.models.api_key import ApiKey
from app.models.tenant import Tenant, TenantMembership
from app.models.user import User
from app.services.sql_runner import QueryRejected, validate_sql


def _request(method: str, headers: dict | None = None) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": method, "path": "/api/v1/accounts/", "headers": raw_headers,
             "query_string": b"", "client": ("127.0.0.1", 1234)}
    return Request(scope)


@pytest.fixture
def platform_rows(db_session):
    """A user, tenant and membership in the SQLite session; dependencies read through the same connection."""
    user = User(email="keyuser@test.dev", password_hash="", display_name="Key User", auth_provider="local",
                is_admin=False, is_active=True, status="active")
    tenant = Tenant(slug="tenant_keyuser", display_name="Key", schema_name="tenant_keyuser1", is_active=True)
    db_session.add_all([user, tenant])
    db_session.flush()
    db_session.add(TenantMembership(user_id=user.id, tenant_id=tenant.id, role="owner", is_default=True))
    db_session.commit()
    factory = sessionmaker(bind=db_session.get_bind())
    with patch.object(dependencies, "SessionLocal", factory):
        yield user, tenant, db_session


def _make_key(db, user, tenant, permissions):
    raw = ApiKey.generate_key()
    db.add(ApiKey(user_id=user.id, tenant_id=tenant.id, name=permissions, key_prefix=raw[:12],
                  key_hash=ApiKey.hash_key(raw), permissions=permissions))
    db.commit()
    return raw


def test_read_only_api_key_cannot_use_mutating_methods(platform_rows):
    user, tenant, db = platform_rows
    raw = _make_key(db, user, tenant, "read")
    ctx = dependencies.get_tenant_context(_request("GET", {"X-API-Key": raw}))
    assert ctx.auth_method == "api_key" and ctx.permissions == "read"
    assert ctx.tenant_schema == tenant.schema_name
    with pytest.raises(HTTPException) as exc:
        dependencies.get_tenant_context(_request("POST", {"X-API-Key": raw}))
    assert exc.value.status_code == 403


def test_write_api_key_can_mutate_but_is_not_admin(platform_rows):
    user, tenant, db = platform_rows
    raw = _make_key(db, user, tenant, "write")
    ctx = dependencies.get_tenant_context(_request("DELETE", {"X-API-Key": raw}))
    assert ctx.permissions == "write"
    with pytest.raises(HTTPException) as exc:
        dependencies.require_admin(ctx)
    assert exc.value.status_code == 403
    assert dependencies.require_permission("write")(ctx) is ctx
    with pytest.raises(HTTPException):
        dependencies.require_permission("admin")(ctx)


def test_suspended_user_api_key_is_rejected(platform_rows):
    user, tenant, db = platform_rows
    raw = _make_key(db, user, tenant, "admin")
    user.status = "suspended"
    db.commit()
    with pytest.raises(HTTPException) as exc:
        dependencies.get_tenant_context(_request("GET", {"X-API-Key": raw}))
    assert exc.value.status_code == 401


def test_refresh_rejects_suspended_user(client, db_session):
    user = User(email="suspended@test.dev", password_hash="", display_name="S", auth_provider="local",
                is_active=True, status="suspended")
    db_session.add(user)
    db_session.commit()
    refresh = jwt.encode(
        {"sub": str(user.id), "type": "refresh", "exp": datetime.now(timezone.utc) + timedelta(days=1)},
        settings.secret_key, algorithm="HS256",
    )
    client.cookies.set("tallied_refresh", refresh)
    res = client.post("/api/v1/auth/refresh")
    assert res.status_code == 401


def test_legacy_api_mount_is_gone(client):
    legacy_base = "/api"  # the un-versioned mount removed in SEC-8
    assert client.get(legacy_base + "/health").status_code == 404
    assert client.get(legacy_base + "/snapshot").status_code == 404
    assert client.get("/api/v1/health").status_code == 200


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/hook",
    "http://localhost:8000/hook",
    "http://10.0.0.5/hook",
    "http://192.168.1.10/hook",
    "http://169.254.169.254/latest/meta-data",
    "ftp://example.com/hook",
    "not a url",
])
def test_webhook_rejects_private_or_invalid_urls(client, url):
    res = client.post("/api/v1/webhooks/", json={"url": url, "events": ["import.completed"]})
    assert res.status_code == 400, res.text


def test_webhook_accepts_public_ip_url(client):
    res = client.post("/api/v1/webhooks/", json={"url": "https://8.8.8.8/hook", "events": ["import.completed"]})
    assert res.status_code == 201, res.text


@pytest.mark.parametrize("sql", [
    "DELETE FROM accounts",
    "SELECT * FROM public.users",
    'SELECT * FROM "public"."users"',
    'SELECT * FROM "tenant_abc".accounts',
    "SELECT * FROM pg_catalog.pg_authid",
    "SELECT 1; DROP TABLE accounts",
    "SET ROLE postgres",
    "SELECT set_config('search_path', 'public', false); SELECT 1",
    "COPY (SELECT 1) TO PROGRAM 'id'",
    "SELECT set_config('role', 'none', true)",
    'SELECT "set_config"(\'statement_timeout\', \'0\', true)',
    "SELECT query_to_xml('select 1', true, false, '')",
    "SELECT ts_stat('select 1')",
    'SELECT * FROM U&"\\0061ccounts"',
    "SELECT query_to_xml_and_xmlschema('select 1', true, false, '')",
    "SELECT dblink_exec('dbname=x', 'select 1')",
    "SELECT ts_rewrite('a & b'::tsquery, 'select 1')",
])
def test_sql_runner_rejects_dangerous_text(sql):
    with pytest.raises(QueryRejected):
        validate_sql(sql, 100)


@pytest.mark.parametrize("sql", [
    "SELECT status, count(*) AS receipts_status FROM email_receipts GROUP BY status",
    "SELECT count(*) AS accounts_stats FROM accounts",
    "SELECT * FROM transactions WHERE description ILIKE '%reset config%'",
    "SELECT 'U&' AS label",
])
def test_sql_runner_allows_ordinary_selects_near_blocked_names(sql):
    assert validate_sql(sql, 100).startswith(sql)


def test_sql_runner_adds_limit_and_caps_it():
    assert validate_sql("select * from accounts", 50).endswith("LIMIT 50")
    assert validate_sql("select * from accounts", 100000).endswith("LIMIT 1000")
    assert validate_sql("select * from accounts limit 5", 100).endswith("limit 5")


def test_sql_runner_runs_select_on_sqlite(client, seeded_db):
    res = client.post("/api/v1/admin/query", json={"sql": "SELECT count(*) AS n FROM accounts", "limit": 10})
    assert res.status_code == 200, res.text
    assert res.json()["rows"][0]["n"] == 2


@pytest.mark.parametrize("tail", ["LIMIT 5000", "-- limit"])
def test_sql_runner_row_cap_holds_whatever_the_query_says(client, seeded_db, tail):
    from app.services.sql_runner import MAX_ROWS

    sql = ("WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 5000) "
           f"SELECT n FROM c {tail}")
    res = client.post("/api/v1/admin/query", json={"sql": sql, "limit": 10})
    assert res.status_code == 200, res.text
    assert res.json()["row_count"] == MAX_ROWS
    assert res.json()["query"] == sql  # the page shows the query as written


def test_sql_runner_explain_is_not_wrapped():
    from app.services.sql_runner import capped_sql

    assert capped_sql("EXPLAIN SELECT 1") == "EXPLAIN SELECT 1"
    assert capped_sql("select 1 -- x").endswith("\n) AS runner_result LIMIT 1000")


def test_sql_runner_explain_plan_is_measured_and_otherwise_unchanged():
    from app.services import sql_runner

    plan = [("Aggregate  (cost=1.04..1.05 rows=1 width=8)",), ("  ->  Seq Scan on accounts",)]
    with patch.object(sql_runner, "_fetch", return_value=(["QUERY PLAN"], plan)) as fetch:
        res = sql_runner._execute_sized(None, "EXPLAIN SELECT count(*) FROM accounts LIMIT 10", "shown")
    assert fetch.call_args.args[1] == "EXPLAIN SELECT count(*) FROM accounts LIMIT 10"  # runs as written
    assert res == {"columns": ["QUERY PLAN"], "rows": [{"QUERY PLAN": p[0]} for p in plan],
                   "row_count": 2, "query": "shown"}

    big = [("x" * (sql_runner.MAX_RESULT_BYTES // 2),), ("x" * (sql_runner.MAX_RESULT_BYTES // 2 + 1),)]
    with patch.object(sql_runner, "_fetch", return_value=(["QUERY PLAN"], big)):
        with pytest.raises(sql_runner.QueryRejected, match="too large"):
            sql_runner._execute_sized(None, "EXPLAIN (VERBOSE) SELECT 1", "shown")


def test_sql_runner_plan_bytes_counts_text_and_json_plans():
    from app.services.sql_runner import plan_bytes

    assert plan_bytes([("abc",), ("é",), (None,)]) == 5
    assert plan_bytes([([{"Plan": {"Node Type": "Result"}}],)]) == len('[{"Plan": {"Node Type": "Result"}}]')


def test_sql_runner_sized_query_wraps_the_capped_one():
    from app.services.sql_runner import MAX_RESULT_BYTES, capped_sql, sized_sql

    sql = sized_sql("select 1 -- x")
    assert f"MATERIALIZED (\n{capped_sql('select 1 -- x')}\n)" in sql
    assert sql.endswith(f"ON s.n <= {MAX_RESULT_BYTES}")


def test_login_is_rate_limited_per_ip(client):
    from app.middleware.rate_limit import login_limiter

    login_limiter._requests.clear()
    with patch.object(login_limiter, "requests_per_hour", 2):
        codes = [
            client.post("/api/v1/auth/login", json={"email": "nobody@test.dev", "password": "x"}).status_code
            for _ in range(3)
        ]
    login_limiter._requests.clear()
    assert codes[:2] == [401, 401]
    assert codes[2] == 429


def _cookie_request(user, tenant):
    token = jwt.encode(
        {"sub": str(user.id), "email": user.email, "tenant_id": tenant.id, "tenant_schema": tenant.schema_name,
         "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        settings.secret_key, algorithm="HS256",
    )
    return _request("GET", {"Cookie": f"tallied_token={token}"})


def test_cookie_session_is_rechecked_against_the_user_and_membership(platform_rows):
    user, tenant, db = platform_rows
    assert dependencies.get_tenant_context(_cookie_request(user, tenant)).user_id == user.id

    user.is_active = False
    db.commit()
    with pytest.raises(HTTPException) as exc:
        dependencies.get_tenant_context(_cookie_request(user, tenant))
    assert exc.value.status_code == 401

    user.is_active = True
    db.query(TenantMembership).filter_by(user_id=user.id).delete()
    db.commit()
    with pytest.raises(HTTPException) as exc:
        dependencies.get_tenant_context(_cookie_request(user, tenant))
    assert exc.value.status_code == 403


def test_api_key_stops_working_when_membership_is_removed(platform_rows):
    user, tenant, db = platform_rows
    raw = _make_key(db, user, tenant, "read")
    db.query(TenantMembership).filter_by(user_id=user.id).delete()
    db.commit()
    with pytest.raises(HTTPException) as exc:
        dependencies.get_tenant_context(_request("GET", {"X-API-Key": raw}))
    assert exc.value.status_code == 401


@pytest.mark.parametrize("caller,requested,allowed", [
    ("write", "admin", False),
    ("read", "write", False),
    ("write", "write", True),
    ("write", "read", True),
    ("admin", "admin", True),
])
def test_api_key_cannot_mint_a_stronger_key(db_session, caller, requested, allowed):
    from app.services.api_key_service import ApiKeyError, create_api_key

    ctx = dependencies.TenantContext(user_id=1, email="c@test.dev", tenant_id=1, tenant_schema="tenant_x",
                                     auth_method="api_key", permissions=caller)
    if allowed:
        key, raw = create_api_key(db_session, ctx, "k", requested)
        assert key.permissions == requested and ApiKey.hash_key(raw) == key.key_hash
    else:
        with pytest.raises(ApiKeyError) as exc:
            create_api_key(db_session, ctx, "k", requested)
        assert exc.value.status == 403


def _google_callback(client, userinfo=None, error=None, cookies=None):
    """Call the callback as production would (same origin, not dev mode) with a faked Google exchange."""
    async def fake_token(_request):
        if error:
            raise error
        return {"userinfo": userinfo}

    from app.api import auth

    if cookies:
        client.cookies.update(cookies)
    with patch.object(settings, "google_client_id", "test-client"), \
            patch.object(settings, "dev_mode", False), \
            patch.object(auth.oauth, "google", create=True) as google:
        google.authorize_access_token = fake_token
        return client.get("/api/v1/auth/google/callback", follow_redirects=False)


@pytest.mark.parametrize("is_active,status", [(False, "active"), (True, "suspended")])
def test_google_sign_in_refuses_disabled_or_suspended_users(client, db_session, is_active, status):
    user = User(email=f"{status}{is_active}@test.dev", password_hash="", display_name="D", auth_provider="google",
                is_active=is_active, status=status)
    db_session.add(user)
    db_session.commit()
    res = _google_callback(client, {"email": user.email, "email_verified": True, "name": "D"})
    assert res.status_code == 302
    assert res.headers["location"] == "/login?error=disabled"
    assert "tallied_token" not in res.cookies


def test_google_sign_in_requires_a_verified_email(client, db_session):
    res = _google_callback(client, {"email": "unverified@test.dev", "email_verified": False})
    assert res.status_code == 302
    assert res.headers["location"] == "/login?error=unverified"
    assert "tallied_token" not in res.cookies
    assert db_session.query(User).filter_by(email="unverified@test.dev").first() is None


def test_failed_google_callback_returns_to_the_login_page(client):
    """A failed exchange (here a state mismatch, as when iOS delivers the callback twice) is a redirect, not JSON."""
    from authlib.integrations.base_client.errors import MismatchingStateError

    res = _google_callback(client, error=MismatchingStateError())
    assert res.status_code == 302
    assert res.headers["location"] == "/login?error=google"
    assert "tallied_token" not in res.cookies


def test_repeated_google_callback_with_a_session_goes_to_the_app(client):
    """The second copy of a callback fails Google's checks; if it already carries a session, open the app."""
    from authlib.integrations.base_client.errors import OAuthError

    token = jwt.encode({"sub": "1", "type": "access", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
                       settings.secret_key, algorithm="HS256")
    res = _google_callback(client, error=OAuthError(error="invalid_grant"), cookies={"tallied_token": token})
    assert res.status_code == 302
    assert res.headers["location"] == "/"

    expired = jwt.encode({"sub": "1", "type": "access", "exp": datetime.now(timezone.utc) - timedelta(hours=1)},
                         settings.secret_key, algorithm="HS256")
    res = _google_callback(client, error=OAuthError(error="invalid_grant"), cookies={"tallied_token": expired})
    assert res.headers["location"] == "/login?error=google"


@pytest.mark.parametrize("claim_url", [
    "https://127.0.0.1/claim",
    "https://tallied-db:5432/claim",
    "https://10.0.0.5/claim",
    "https://169.254.169.254/latest/meta-data",
    "https://localhost/claim",
])
def test_simplefin_setup_token_cannot_point_at_internal_hosts(claim_url):
    import base64

    from app.services.providers.base import ProviderError
    from app.services.providers.simplefin import SimpleFinProvider

    with pytest.raises(ProviderError) as exc:
        SimpleFinProvider.decode_setup_token(base64.b64encode(claim_url.encode()).decode())
    assert exc.value.status_code == 400


def test_simplefin_setup_token_accepts_a_public_claim_url():
    import base64

    from app.services.providers.simplefin import SimpleFinProvider

    url = "https://8.8.8.8/simplefin/claim/abc"
    assert SimpleFinProvider.decode_setup_token(base64.b64encode(url.encode()).decode()) == url


def test_sql_runner_without_createrole_is_unavailable_not_a_crash():
    """If the app role cannot create the per-tenant runner role, only the SQL runner fails, with a clear error."""
    from sqlalchemy.exc import ProgrammingError

    from app.services import sql_runner

    class _Conn:
        def execution_options(self, **_):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, *_a, **_k):
            raise ProgrammingError("CREATE ROLE", {}, Exception("permission denied to create role"))

    with patch.object(sql_runner, "engine") as engine, patch.object(sql_runner, "_legacy_checked", True):
        engine.connect.return_value = _Conn()
        with pytest.raises(sql_runner.RunnerUnavailable, match="CREATEROLE"):
            sql_runner.ensure_runner_role("tenant_nocreate1")
    assert "tenant_nocreate1" not in sql_runner._granted_schemas


def test_sql_runner_passwords_differ_per_tenant_and_follow_the_secret():
    """Runner login passwords are derived, not stored: stable for a role, distinct between roles, and changed by
    FINANCE_SQL_RUNNER_SECRET (#193)."""
    from app.config import settings
    from app.services import sql_runner

    sql_runner.runner_password.cache_clear()
    try:
        a = sql_runner.runner_password("tallied_sql_runner_tenant_a")
        assert a == sql_runner.runner_password("tallied_sql_runner_tenant_a")
        assert a != sql_runner.runner_password("tallied_sql_runner_tenant_b")
        assert len(a) >= 40
        with patch.object(settings, "sql_runner_secret", "another-secret"):
            sql_runner.runner_password.cache_clear()
            assert sql_runner.runner_password("tallied_sql_runner_tenant_a") != a
    finally:
        sql_runner.runner_password.cache_clear()
