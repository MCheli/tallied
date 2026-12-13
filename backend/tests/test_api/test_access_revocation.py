"""Removing a user from a tenant, or deactivating a user or a tenant, revokes the access that outlives a login:
tld_* database roles, webhook subscriptions and email forwarding addresses (services/access_revocation.py)."""
from datetime import datetime
from unittest.mock import patch

import pytest

from app.dependencies import TenantContext, require_admin
from app.main import v1
from app.models.db_credential import DbCredential
from app.models.email_forwarding_address import EmailForwardingAddress
from app.models.tenant import Tenant, TenantMembership
from app.models.user import User
from app.models.webhook import WebhookSubscription
from app.services import db_credentials as dbc
from app.services.email_receipt_service import resolve_forwarding_email

ADMIN = TenantContext(user_id=900, email="claudius@tallied.dev", tenant_id=1, tenant_schema="public")


@pytest.fixture(autouse=True)
def as_admin():
    v1.dependency_overrides[require_admin] = lambda: ADMIN
    yield
    v1.dependency_overrides.pop(require_admin, None)


@pytest.fixture
def dropped():
    calls = []
    with patch.object(dbc, "revoke_db_credential", lambda user, schema: calls.append((user, schema))):
        yield calls


@pytest.fixture
def household(db_session):
    """Two tenants; user 11 is in both, user 12 only in tenant 101. Each user has a role, a webhook and a
    verified forwarding address in each of their tenants."""
    db_session.add_all([
        User(id=11, email="guest@tallied.dev", display_name="Guest"),
        User(id=12, email="claudius.banks@tallied.dev", display_name="Claudius"),
        Tenant(id=101, slug="t101", display_name="Banks", schema_name="tenant_banks"),
        Tenant(id=102, slug="t102", display_name="Other", schema_name="tenant_other"),
    ])
    db_session.flush()
    rows = []
    for user_id, tenant_id in ((11, 101), (11, 102), (12, 101)):
        tag = f"{user_id}_{tenant_id}"
        rows += [
            TenantMembership(user_id=user_id, tenant_id=tenant_id, role="viewer"),
            DbCredential(user_id=user_id, tenant_id=tenant_id, pg_username=f"tld_{tag}", name="psql",
                         access_level="read"),
            WebhookSubscription(user_id=user_id, tenant_id=tenant_id, url="https://8.8.8.8/hook",
                                events="import.completed", secret="whsec_x"),
            EmailForwardingAddress(user_id=user_id, tenant_id=tenant_id, email=f"u{tag}@example.com",
                                   verified_at=datetime(2026, 12, 1)),
        ]
    db_session.add_all(rows)
    db_session.commit()
    return db_session


def _active(db, model, user_id, tenant_id):
    row = db.query(model).filter_by(user_id=user_id, tenant_id=tenant_id).one()
    db.refresh(row)
    return row.is_active


def _routes(db, user_id, tenant_id):
    return resolve_forwarding_email(f"u{user_id}_{tenant_id}@example.com", db) is not None


def test_removing_a_member_revokes_their_access_in_that_tenant_only(client, household, dropped):
    res = client.delete("/api/v1/platform/users/11/tenants/101")
    assert res.status_code == 200, res.text
    assert res.json()["revoked"] == {"db_roles": ["tld_11_101"], "webhooks": 1, "forwarding_addresses": 1}
    assert dropped == [("tld_11_101", "tenant_banks")]
    db = household
    assert not _active(db, DbCredential, 11, 101)
    assert not _active(db, WebhookSubscription, 11, 101)
    assert not _routes(db, 11, 101)
    # Their other tenant and the other member are untouched.
    assert _active(db, DbCredential, 11, 102) and _active(db, WebhookSubscription, 11, 102) and _routes(db, 11, 102)
    assert _active(db, DbCredential, 12, 101) and _active(db, WebhookSubscription, 12, 101) and _routes(db, 12, 101)
    assert db.query(TenantMembership).filter_by(user_id=11, tenant_id=101).first() is None


def test_deactivating_a_user_revokes_their_access_everywhere(client, household, dropped):
    res = client.put("/api/v1/platform/users/11", json={"is_active": False})
    assert res.status_code == 200, res.text
    assert sorted(res.json()["revoked"]["db_roles"]) == ["tld_11_101", "tld_11_102"]
    assert sorted(dropped) == [("tld_11_101", "tenant_banks"), ("tld_11_102", "tenant_other")]
    db = household
    for tenant_id in (101, 102):
        assert not _active(db, DbCredential, 11, tenant_id)
        assert not _active(db, WebhookSubscription, 11, tenant_id)
        assert not _routes(db, 11, tenant_id)
    assert _active(db, DbCredential, 12, 101) and _routes(db, 12, 101)


def test_deactivating_a_tenant_revokes_everyones_access_to_it(client, household, dropped):
    res = client.put("/api/v1/platform/tenants/101", json={"is_active": False})
    assert res.status_code == 200, res.text
    assert sorted(dropped) == [("tld_11_101", "tenant_banks"), ("tld_12_101", "tenant_banks")]
    assert res.json()["revoked"]["webhooks"] == 2 and res.json()["revoked"]["forwarding_addresses"] == 2
    db = household
    for user_id in (11, 12):
        assert not _active(db, DbCredential, user_id, 101)
        assert not _active(db, WebhookSubscription, user_id, 101)
        assert not _routes(db, user_id, 101)
    assert _active(db, DbCredential, 11, 102) and _routes(db, 11, 102)


def test_other_changes_revoke_nothing(client, household, dropped):
    assert client.put("/api/v1/platform/users/11", json={"is_admin": True}).json()["revoked"] is None
    assert client.put("/api/v1/platform/tenants/101", json={"display_name": "Renamed"}).json()["revoked"] is None
    assert client.put("/api/v1/platform/users/11", json={"is_active": True}).json()["revoked"] is None
    assert dropped == []
    assert _active(household, DbCredential, 11, 101) and _routes(household, 11, 101)


def test_a_role_that_cannot_be_dropped_stops_the_removal(client, household):
    with patch.object(dbc, "revoke_db_credential", side_effect=RuntimeError("pg down")):
        res = client.delete("/api/v1/platform/users/11/tenants/101")
    assert res.status_code == 502
    assert "tld_11_101" in res.json()["detail"] and "Nothing else was changed" in res.json()["detail"]
    db = household
    db.expire_all()
    assert db.query(TenantMembership).filter_by(user_id=11, tenant_id=101).first() is not None
    assert _active(db, DbCredential, 11, 101)
    assert _active(db, WebhookSubscription, 11, 101) and _routes(db, 11, 101)


def test_a_revoked_forwarding_address_can_be_registered_again(client, household, dropped):
    """Revocation clears the verification, so the address no longer blocks a fresh (re-verified) registration."""
    from app.services.email_forwarding_service import register_address

    client.delete("/api/v1/platform/users/11/tenants/101")
    addr, code = register_address(household, 12, 101, "u11_101@example.com")
    assert addr.user_id == 12 and code and addr.verified_at is None
