"""Forwarding addresses prove ownership before they route receipts (#233).

Registering issues a one-time code; an email from that address carrying the code verifies it; only verified
rows resolve a receipt's tenant.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.api import email_import
from app.models.email_forwarding_address import EmailForwardingAddress
from app.models.tenant import Tenant
from app.services import email_forwarding_service as svc
from app.services.email_receipt_service import resolve_forwarding_email

SECRET = "s3cret"


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def tenant(db_session):
    t = db_session.get(Tenant, 1)
    if t is None:
        t = Tenant(id=1, slug="t_one", display_name="One", schema_name="tenant_one", is_active=True)
        db_session.add(t)
        db_session.commit()
    return t


@pytest.fixture
def inbound(client, db_session, monkeypatch):
    """POST to the worker webhook with SessionLocal bound to the test database; no receipt is parsed."""
    monkeypatch.setattr(email_import.settings, "email_webhook_secret", SECRET)
    factory = sessionmaker(bind=db_session.get_bind())

    def send(forwarded_by: str, subject: str):
        with patch.object(email_import, "SessionLocal", factory), \
             patch.object(email_import, "process_receipt", lambda *a, **k: None):
            return client.post("/api/v1/email-import/inbound", headers={"X-Email-Webhook-Secret": SECRET},
                               json={"from_email": forwarded_by, "forwarded_by": forwarded_by, "to": "receipts@x",
                                     "subject": subject, "text": "body"})
    return send


def _row(db_session, email):
    db_session.expire_all()
    return db_session.query(EmailForwardingAddress).filter_by(email=email).one()


def test_registering_returns_a_one_time_code_and_stores_only_its_hash(client, db_session, tenant):
    res = client.post("/api/v1/email-forwarding", json={"email": " Me@Home.Test "})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["email"] == "me@home.test" and body["status"] == "pending" and body["verified_at"] is None
    code = body["verification_code"]
    assert svc.find_codes(f"Verify {code}") == [code]
    row = _row(db_session, "me@home.test")
    assert row.verification_code_hash and code not in row.verification_code_hash
    assert timedelta(days=6) < row.verification_expires_at - _now() <= svc.CODE_TTL
    # The list never shows the code again, only the status
    listed = client.get("/api/v1/email-forwarding").json()
    assert listed[0]["status"] == "pending" and "verification_code" not in listed[0]


def test_unverified_address_does_not_route_receipts(client, db_session, tenant, inbound):
    client.post("/api/v1/email-forwarding", json={"email": "me@home.test"})
    assert resolve_forwarding_email("me@home.test", db_session) is None
    res = inbound("me@home.test", "Your order")
    assert res.status_code == 422


def test_email_from_the_address_with_its_code_verifies_it(client, db_session, tenant, inbound):
    code = client.post("/api/v1/email-forwarding", json={"email": "me@home.test"}).json()["verification_code"]
    res = inbound("ME@home.test", f"Fwd: verify {code.lower()}")
    assert res.status_code == 202 and res.json() == {"status": "verified"}
    row = _row(db_session, "me@home.test")
    assert row.verified_at is not None and row.verification_code_hash is None and row.verification_expires_at is None
    assert resolve_forwarding_email("me@home.test", db_session).id == row.id
    assert client.get("/api/v1/email-forwarding").json()[0]["status"] == "verified"
    # Single use: there is no code left, so a later email with it is just a receipt attempt
    assert svc.verify_from_inbound(db_session, "me@home.test", code) is None


def test_wrong_code_does_not_verify(client, db_session, tenant, inbound):
    client.post("/api/v1/email-forwarding", json={"email": "me@home.test"})
    res = inbound("me@home.test", "TALLIED-ABCD-EFGH")
    assert res.status_code == 422
    assert _row(db_session, "me@home.test").verified_at is None


def test_expired_code_does_not_verify(client, db_session, tenant, inbound):
    code = client.post("/api/v1/email-forwarding", json={"email": "me@home.test"}).json()["verification_code"]
    row = _row(db_session, "me@home.test")
    row.verification_expires_at = _now() - timedelta(minutes=1)
    db_session.commit()
    res = inbound("me@home.test", code)
    assert res.status_code == 422
    assert _row(db_session, "me@home.test").verified_at is None


def test_another_sender_cannot_verify_someone_elses_address(client, db_session, tenant, inbound):
    code = client.post("/api/v1/email-forwarding", json={"email": "me@home.test"}).json()["verification_code"]
    other_code = client.post("/api/v1/email-forwarding", json={"email": "other@else.test"}).json()["verification_code"]
    # The code travels, but the sender is not the address it was issued for
    assert inbound("other@else.test", code).status_code == 422
    assert inbound("stranger@else.test", code).status_code == 422
    assert inbound("me@home.test", other_code).status_code == 422
    assert _row(db_session, "me@home.test").verified_at is None
    assert _row(db_session, "other@else.test").verified_at is None


def test_carried_over_verified_rows_still_route(db_session, tenant, inbound):
    """Rows the 0009 migration carried over have verified_at set and no code; they keep routing."""
    db_session.add(EmailForwardingAddress(user_id=1, tenant_id=1, email="old@home.test", is_active=True,
                                          verified_at=_now() - timedelta(days=90)))
    db_session.commit()
    assert resolve_forwarding_email("old@home.test", db_session) is not None


def test_new_code_replaces_the_old_one_and_verified_rows_get_none(client, db_session, tenant, inbound):
    first = client.post("/api/v1/email-forwarding", json={"email": "me@home.test"}).json()
    res = client.post(f"/api/v1/email-forwarding/{first['id']}/code")
    assert res.status_code == 200
    second = res.json()["verification_code"]
    assert second != first["verification_code"]
    assert inbound("me@home.test", first["verification_code"]).status_code == 422
    assert inbound("me@home.test", second).json() == {"status": "verified"}
    assert client.post(f"/api/v1/email-forwarding/{first['id']}/code").status_code == 409
    assert client.post("/api/v1/email-forwarding/99999/code").status_code == 404


def test_pending_rows_do_not_block_and_verified_rows_do(client, db_session, tenant):
    # Someone else's unverified claim grants nothing, so it never blocks the real owner
    db_session.add(EmailForwardingAddress(user_id=2, tenant_id=1, email="me@home.test", is_active=True,
                                          verification_code_hash="x" * 64,
                                          verification_expires_at=_now() + timedelta(days=3)))
    db_session.commit()
    res = client.post("/api/v1/email-forwarding", json={"email": "me@home.test"})
    assert res.status_code == 200
    assert _row(db_session, "me@home.test").user_id == 1
    # Re-registering one's own pending address issues a new code
    again = client.post("/api/v1/email-forwarding", json={"email": "me@home.test"})
    assert again.status_code == 200 and again.json()["verification_code"] != res.json()["verification_code"]
    # A verified address is taken
    row = _row(db_session, "me@home.test")
    row.user_id, row.verified_at, row.verification_code_hash = 2, _now(), None
    db_session.commit()
    assert client.post("/api/v1/email-forwarding", json={"email": "me@home.test"}).status_code == 409
