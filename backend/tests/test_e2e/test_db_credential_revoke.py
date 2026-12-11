"""Database credentials against real PostgreSQL: revoking drops the tld_* role, and a viewer cannot write."""
import pytest
from sqlalchemy import text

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
