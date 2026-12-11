"""Security hardening, December 2026 (review #233): viewers are read-only, import upload cap, DB-credential
revoke only on a real drop, SimpleFIN pins the checked address, disabled users cannot switch tenant,
per-user household limit, Content-Security-Policy."""
import asyncio
import io
import socket
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import jwt
import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from app import dependencies
from app.config import settings
from app.dependencies import get_tenant_context
from app.main import CONTENT_SECURITY_POLICY, app, v1
from app.models.api_key import ApiKey
from app.models.db_credential import DbCredential
from app.models.tenant import Tenant, TenantMembership
from app.models.user import User
from app.services import db_credentials as dbc
from app.services import tenant_service
from app.services.providers import simplefin as sf
from app.services.uploads import UploadTooLarge, read_capped
from tests.test_api.test_security import _request

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def _member(db, role="viewer", status="active", is_active=True, email="viewer@test.dev"):
    user = User(email=email, password_hash="", display_name="V", auth_provider="local",
                is_admin=False, is_active=is_active, status=status)
    tenant = Tenant(slug=f"t_{email[:6]}", display_name="Household", schema_name=f"tenant_{email[:6]}x1", is_active=True)
    db.add_all([user, tenant])
    db.flush()
    db.add(TenantMembership(user_id=user.id, tenant_id=tenant.id, role=role, is_default=True))
    db.commit()
    return user, tenant


def _token(user, tenant):
    return jwt.encode(
        {"sub": str(user.id), "email": user.email, "tenant_id": tenant.id, "tenant_schema": tenant.schema_name,
         "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        settings.secret_key, algorithm="HS256",
    )


@pytest.fixture
def real_context(db_session):
    """Use the real get_tenant_context (cookie or API key) instead of the suite's fixed owner context.
    get_tenant_db stays on the SQLite session but, as in production, depends on the context first."""
    from fastapi import Depends

    from app.dependencies import get_tenant_db
    from app.middleware.rate_limit import rate_limiter

    def tenant_db(_ctx=Depends(get_tenant_context)):
        return db_session

    for a in (app, v1):
        a.dependency_overrides.pop(get_tenant_context, None)
        a.dependency_overrides[get_tenant_db] = tenant_db
    rate_limiter._requests.clear()
    yield
    rate_limiter._requests.clear()


# ── 2) Viewer role is read-only ──────────────────────────────────────────────

def _uses_tenant_context(dependant) -> bool:
    return any(d.call is get_tenant_context or _uses_tenant_context(d) for d in dependant.dependencies)


def _api_routes(routes):
    """Every APIRoute, looking inside included routers (FastAPI 0.16x keeps them as _IncludedRouter wrappers;
    the routers' own routes carry the router prefix, and v1 includes them with none of its own)."""
    for r in routes:
        if isinstance(r, APIRoute):
            yield r
        elif getattr(r, "original_router", None) is not None:
            yield from _api_routes(r.original_router.routes)


def _tenant_write_routes():
    out = []
    for r in _api_routes(v1.routes):
        if _uses_tenant_context(r.dependant):
            for m in sorted(r.methods & UNSAFE):
                out.append((m, r.path, getattr(r.endpoint, "viewer_allowed", False)))
    return out


def test_every_write_route_is_either_guarded_or_explicitly_viewer_allowed():
    routes = _tenant_write_routes()
    assert len(routes) > 50  # the sweep below really sees the app's routes
    allowed = sorted(p for _m, p, ok in routes if ok)
    assert allowed == sorted([
        "/plans/{plan_id}/what-if", "/plans/{plan_id}/sprint", "/admin/query", "/tenants/",
        "/platform/users/{user_id}/approve", "/platform/users/{user_id}", "/platform/tenants/{tenant_id}",
        "/platform/users/{user_id}/tenants/{tenant_id}", "/platform/users/{user_id}/tenants/{tenant_id}",
    ]), allowed


def test_viewer_cookie_session_is_refused_on_every_tenant_write_route(client, db_session, real_context):
    user, tenant = _member(db_session)
    client.cookies.set("tallied_token", _token(user, tenant))
    refused, leaked = 0, []
    for method, path, ok in _tenant_write_routes():
        if ok:
            continue
        url = "/api/v1" + path.replace("{", "").replace("}", "")  # any value: the guard runs before the handler
        res = client.request(method, url, json={})
        if res.status_code == 403 and res.json()["detail"] == dependencies.VIEWER_READ_ONLY:
            refused += 1
        else:
            leaked.append((method, path, res.status_code))
    assert not leaked and refused > 50


def test_viewer_can_read_and_use_read_only_posts(client, db_session, real_context):
    user, tenant = _member(db_session)
    client.cookies.set("tallied_token", _token(user, tenant))
    assert client.get("/api/v1/accounts/").status_code == 200
    assert client.post("/api/v1/plans/999/what-if", json={}).status_code == 404  # reached the handler
    # Last: on SQLite the runner ends the test's transaction, taking the viewer's rows with it.
    assert client.post("/api/v1/admin/query", json={"sql": "SELECT 1 AS n"}).status_code == 200


def test_owner_cookie_session_can_still_write(client, db_session, real_context):
    user, tenant = _member(db_session, role="owner", email="owner@test.dev")
    client.cookies.set("tallied_token", _token(user, tenant))
    res = client.post("/api/v1/accounts/", json={"id": "acct-own", "name": "Checking", "institution": "Bank",
                                                 "account_type": "cash", "display_group": "Cash"})
    assert res.status_code == 201, res.text


def test_viewer_api_key_is_capped_at_read(db_session):
    user, tenant = _member(db_session)
    raw = ApiKey.generate_key()
    db_session.add(ApiKey(user_id=user.id, tenant_id=tenant.id, name="k", key_prefix=raw[:12],
                          key_hash=ApiKey.hash_key(raw), permissions="admin"))
    db_session.commit()
    ctx = dependencies.get_tenant_context(_request("GET", {"X-API-Key": raw}))
    assert ctx.role == "viewer" and ctx.permissions == "read"
    with pytest.raises(HTTPException) as exc:
        dependencies.get_tenant_context(_request("DELETE", {"X-API-Key": raw}))
    assert exc.value.status_code == 403


# ── 3) Import upload cap ─────────────────────────────────────────────────────

class _CountingStream(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.read_bytes = 0

    def read(self, n=-1):
        chunk = super().read(n)
        self.read_bytes += len(chunk)
        return chunk


def test_read_capped_stops_at_the_first_chunk_past_the_cap():
    stream = _CountingStream(b"x" * (10 * 1024 * 1024))
    with pytest.raises(UploadTooLarge):
        read_capped(stream, 2 * 1024 * 1024)
    assert stream.read_bytes <= 3 * 1024 * 1024  # never read the whole 10 MB
    assert read_capped(io.BytesIO(b"abc"), 3) == b"abc"


def test_import_upload_over_the_cap_is_413_and_starts_no_session(client, db_session):
    from app.models.import_session import ImportSession

    with patch("app.api.import_unified.ai_available", return_value=True), \
         patch.object(settings, "max_import_upload_mb", 1), \
         patch("app.api.import_unified.extract", side_effect=AssertionError("must not reach the AI")):
        res = client.post("/api/v1/import/upload", data={"context": "general"},
                          files={"file": ("big.csv", b"a," * (600 * 1024), "text/csv")})
    assert res.status_code == 413 and "1 MB" in res.json()["detail"]
    assert db_session.query(ImportSession).count() == 0


def test_default_upload_cap_is_20_mb():
    assert settings.max_import_upload_mb == 20


# ── 4) DB credentials: inactive only after a real drop ───────────────────────

class _FakeConn:
    def __init__(self, role_exists=True, fail_on=None):
        self.role_exists, self.fail_on, self.statements = role_exists, fail_on, []

    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.statements.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("role has dependent objects")

        class _R:
            def first(_self):
                return (1,) if self.role_exists else None
        return _R()

    def commit(self):
        pass


def test_revoke_revokes_the_schema_grants_then_drops_the_role():
    """No REASSIGN/DROP OWNED: those need membership in the role, which the app's CREATEROLE login lacks."""
    fake = _FakeConn()
    with patch.object(dbc, "engine", fake):
        dbc.revoke_db_credential("tld_x", "tenant_abc")
    assert not any("OWNED" in s for s in fake.statements)
    assert 'REVOKE ALL ON ALL TABLES IN SCHEMA "tenant_abc" FROM "tld_x"' in fake.statements
    assert 'ALTER DEFAULT PRIVILEGES IN SCHEMA "tenant_abc" REVOKE ALL ON TABLES FROM "tld_x"' in fake.statements
    assert fake.statements[-1] == 'DROP ROLE "tld_x"'


def test_revoke_of_a_role_already_gone_succeeds_without_dropping():
    fake = _FakeConn(role_exists=False)
    with patch.object(dbc, "engine", fake):
        dbc.revoke_db_credential("tld_gone", "tenant_abc")
    assert not any("DROP" in s or "REVOKE" in s for s in fake.statements)


def test_revoke_refuses_an_odd_schema_name():
    with pytest.raises(ValueError):
        dbc.revoke_db_credential("tld_x", 'tenant"; DROP TABLE users; --')


def _cred(db, name="c", expires_at=None):
    if db.get(Tenant, 1) is None:
        db.add(Tenant(id=1, slug="t_one", display_name="One", schema_name="tenant_one", is_active=True))
        db.flush()
    c = DbCredential(user_id=1, tenant_id=1, pg_username=f"tld_{name}", name=name, access_level="read",
                     expires_at=expires_at)
    db.add(c)
    db.commit()
    return c


def test_failed_drop_keeps_the_credential_active_and_reports_it(client, db_session):
    c = _cred(db_session)
    with patch.object(dbc, "engine", _FakeConn(fail_on="DROP ROLE")):
        res = client.delete(f"/api/v1/db-credentials/{c.id}")
    assert res.status_code == 502 and "still active" in res.json()["detail"]
    db_session.refresh(c)
    assert c.is_active is True


def test_successful_drop_marks_the_credential_inactive(client, db_session):
    c = _cred(db_session, "ok")
    with patch.object(dbc, "engine", _FakeConn()):
        res = client.delete(f"/api/v1/db-credentials/{c.id}")
    assert res.status_code == 200
    db_session.refresh(c)
    assert c.is_active is False


def test_expired_credential_whose_drop_fails_stays_active_for_the_next_try(client, db_session):
    past = (datetime.now(timezone.utc) - timedelta(days=1)).replace(tzinfo=None)
    c = _cred(db_session, "old", expires_at=past)
    with patch.object(dbc, "revoke_db_credential", side_effect=RuntimeError("boom")):
        res = client.get("/api/v1/db-credentials/")
    assert res.status_code == 200
    db_session.refresh(c)
    assert c.is_active is True


# ── 5) SimpleFIN connects only to the address it checked ─────────────────────

def _addrinfo(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return lambda host, port, **kw: [(family, socket.SOCK_STREAM, 6, "", (ip, port))]


def test_simplefin_session_is_pinned_to_the_checked_address():
    from app.services import webhook_service as ws

    async def run():
        with patch.object(ws.socket, "getaddrinfo", _addrinfo("93.184.216.34")):
            s = await sf._pinned_session("https://bridge.example.com/simplefin/accounts", "access URL",
                                         sf.aiohttp.ClientTimeout(total=5))
        try:
            resolver = s.connector._resolver
            # DNS now says something private: the session never asks again.
            with patch.object(socket, "getaddrinfo", side_effect=AssertionError("re-resolved the host")):
                hosts = await resolver.resolve("bridge.example.com", 443)
            assert [h["host"] for h in hosts] == ["93.184.216.34"] and hosts[0]["port"] == 443
            with pytest.raises(OSError):
                await resolver.resolve("other.example.com", 443)
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("ip", ["10.0.0.5", "127.0.0.1", "169.254.169.254", "100.64.0.1"])
def test_simplefin_refuses_a_host_resolving_to_a_private_address(ip):
    from app.services import webhook_service as ws

    async def run():
        with patch.object(ws.socket, "getaddrinfo", _addrinfo(ip)):
            await sf.SimpleFinProvider().fetch("https://user:pw@bridge.example.com/simplefin")

    with pytest.raises(sf.ProviderError) as exc:
        asyncio.run(run())
    assert exc.value.status_code == 400


# ── 6) Disabled users cannot switch tenant ───────────────────────────────────

@pytest.mark.parametrize("is_active,status,code", [
    (False, "active", 401), (True, "suspended", 401), (True, "disabled", 401), (True, "pending_approval", 403),
])
def test_select_tenant_refuses_users_who_are_not_active(client, db_session, is_active, status, code):
    user, tenant = _member(db_session, role="owner", status=status, is_active=is_active, email=f"{status}{is_active}@t.dev")
    client.cookies.set("tallied_token", _token(user, tenant))
    res = client.post("/api/v1/auth/select-tenant", json={"tenant_id": tenant.id})
    assert res.status_code == code, res.text
    assert "tallied_token=" not in res.headers.get("set-cookie", "")


def test_select_tenant_still_works_for_an_active_member(client, db_session):
    user, tenant = _member(db_session, role="owner", email="active@t.dev")
    client.cookies.set("tallied_token", _token(user, tenant))
    res = client.post("/api/v1/auth/select-tenant", json={"tenant_id": tenant.id})
    assert res.status_code == 200 and res.json()["user"]["current_tenant"]["id"] == tenant.id


def test_me_treats_a_disabled_users_token_as_signed_out(client, db_session):
    user, tenant = _member(db_session, role="owner", is_active=False, email="gone@t.dev")
    client.cookies.set("tallied_token", _token(user, tenant))
    assert client.get("/api/v1/auth/me").json() == {"user": None, "authenticated": False}


# ── 7) Household limit per user ──────────────────────────────────────────────

def test_tenant_creation_stops_at_the_per_user_limit(client, db_session):
    with patch.object(tenant_service, "create_tenant_schema") as make_schema, \
         patch.object(settings, "max_owned_tenants_per_user", 2):
        codes = [client.post("/api/v1/tenants/", json={"display_name": f"H{i}"}).status_code for i in range(3)]
        last = client.post("/api/v1/tenants/", json={"display_name": "H9"})
    assert codes == [200, 200, 409]
    assert "2 households" in last.json()["detail"]
    assert make_schema.call_count == 2  # no schema made for a refused request
    assert tenant_service.owned_tenant_count(db_session, 1) == 2


def test_viewer_memberships_do_not_count_towards_the_limit(db_session):
    user, _tenant = _member(db_session, role="viewer", email="v2@t.dev")
    assert tenant_service.owned_tenant_count(db_session, user.id) == 0


# ── 8) Content-Security-Policy ───────────────────────────────────────────────

def test_every_response_carries_the_strict_csp(client):
    for url in ("/api/v1/health", "/api/v1/auth/config"):
        csp = client.get(url).headers["Content-Security-Policy"]
        assert csp == CONTENT_SECURITY_POLICY
    directives = dict(d.split(" ", 1) for d in CONTENT_SECURITY_POLICY.split("; "))
    # No inline script, no eval; the only outside script is the beacon Cloudflare's edge injects.
    assert directives["script-src"] == "'self' https://static.cloudflareinsights.com"
    assert directives["object-src"] == "'none'" and directives["frame-ancestors"] == "'self'"
    assert directives["default-src"] == "'self'"
    assert directives["connect-src"] == "'self' https://cloudflareinsights.com"


def test_scalar_page_gets_its_own_policy_for_the_pinned_cdn_bundle(client):
    res = client.get("/api/v1/scalar")
    csp = res.headers["Content-Security-Policy"]
    assert "script-src 'self' 'unsafe-eval' https://cdn.jsdelivr.net https://static.cloudflareinsights.com" in csp
    assert "unsafe-eval" not in CONTENT_SECURITY_POLICY  # eval stays confined to the docs page
    assert 'src="https://cdn.jsdelivr.net/npm/@scalar/api-reference@' in res.text and "integrity=" in res.text
