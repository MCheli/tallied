"""Database credentials against real PostgreSQL: revoking drops the tld_* role, and a viewer cannot write."""
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from app.services.db_credentials import find_leftover_db_roles

pytestmark = pytest.mark.e2e


def _role_exists(pg_engine, name):
    with pg_engine.connect() as conn:
        return conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :n"), {"n": name}).first() is not None


def test_revoke_drops_the_role_and_only_then_marks_the_credential_inactive(client, pg_engine, seed_test_data):
    res = client.post("/api/v1/db-credentials/", json={"name": "e2e", "access_level": "readwrite"})
    assert res.status_code == 201, res.text
    cred = res.json()
    assert _role_exists(pg_engine, cred["pg_username"])

    res = client.delete(f"/api/v1/db-credentials/{cred['id']}")
    assert res.status_code == 200, res.text
    assert not _role_exists(pg_engine, cred["pg_username"])
    listed = {c["id"]: c["is_active"] for c in client.get("/api/v1/db-credentials/").json()}
    assert listed[cred["id"]] is False


def test_viewer_membership_is_read_only(client, pg_engine, e2e_setup, seed_test_data):
    with pg_engine.begin() as conn:
        conn.execute(text("UPDATE tenant_memberships SET role = 'viewer' WHERE user_id = :u AND tenant_id = :t"),
                     {"u": e2e_setup["user_id"], "t": e2e_setup["tenant_id"]})
    try:
        assert client.get("/api/v1/accounts/").status_code == 200
        res = client.post("/api/v1/accounts/", json={"id": "e2e-viewer", "name": "X", "institution": "B",
                                                     "account_type": "cash", "display_group": "Cash"})
        assert res.status_code == 403 and "read-only" in res.json()["detail"]
        assert client.post("/api/v1/admin/query", json={"sql": "SELECT 1 AS n"}).status_code == 200
    finally:
        with pg_engine.begin() as conn:
            conn.execute(text("UPDATE tenant_memberships SET role = 'owner' WHERE user_id = :u AND tenant_id = :t"),
                         {"u": e2e_setup["user_id"], "t": e2e_setup["tenant_id"]})


def _valid_until(pg_engine, name):
    with pg_engine.connect() as conn:
        return conn.execute(text("SELECT rolvaliduntil FROM pg_roles WHERE rolname = :n"), {"n": name}).scalar_one()


def test_issued_role_carries_valid_until_its_expiry(client, pg_engine, seed_test_data):
    """Postgres itself enforces the expiry: pg_roles.rolvaliduntil equals the credential's expires_at."""
    res = client.post("/api/v1/db-credentials/", json={"name": "e2e-expiry", "expires_in_days": 30})
    assert res.status_code == 201, res.text
    cred = res.json()
    try:
        until = _valid_until(pg_engine, cred["pg_username"])
        expires_at = datetime.fromisoformat(cred["expires_at"])
        assert until is not None and abs((until - expires_at).total_seconds()) < 1
        assert until > datetime.now(timezone.utc)
    finally:
        assert client.delete(f"/api/v1/db-credentials/{cred['id']}").status_code == 200


def test_issued_role_without_expiry_has_no_valid_until(client, pg_engine, seed_test_data):
    res = client.post("/api/v1/db-credentials/", json={"name": "e2e-forever", "expires_in_days": 0})
    assert res.status_code == 201, res.text
    cred = res.json()
    try:
        assert _valid_until(pg_engine, cred["pg_username"]) is None
    finally:
        assert client.delete(f"/api/v1/db-credentials/{cred['id']}").status_code == 200


def test_a_tld_role_without_an_active_credential_is_reported_and_left_alone(client, pg_engine, seed_test_data):
    """LOGIN leftover -> reported as able to log in; NOLOGIN leftover -> only counted as disabled."""
    res = client.post("/api/v1/db-credentials/", json={"name": "e2e-backed"})
    assert res.status_code == 201, res.text
    backed = res.json()
    login_orphan = "tld_e2e_leftover_login"
    nologin_orphan = "tld_e2e_leftover_nologin"
    with pg_engine.begin() as conn:
        for role in (login_orphan, nologin_orphan):
            conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
        conn.execute(text(f'CREATE ROLE "{login_orphan}" LOGIN'))
        conn.execute(text(f'CREATE ROLE "{nologin_orphan}" NOLOGIN'))
    try:
        leftover = find_leftover_db_roles()
        assert login_orphan in leftover.can_login
        assert login_orphan not in leftover.disabled
        assert nologin_orphan in leftover.disabled
        assert nologin_orphan not in leftover.can_login
        assert backed["pg_username"] not in leftover.can_login + leftover.disabled
        assert _role_exists(pg_engine, login_orphan)  # read-only: nothing dropped
        assert _role_exists(pg_engine, nologin_orphan)
    finally:
        with pg_engine.begin() as conn:
            for role in (login_orphan, nologin_orphan):
                conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
        assert client.delete(f"/api/v1/db-credentials/{backed['id']}").status_code == 200
