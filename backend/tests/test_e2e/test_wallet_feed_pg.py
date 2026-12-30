"""FEED-WALLET-001/003 on PostgreSQL: the token finds its own tenant schema, history lands there over
existing SimpleFIN rows without double counting, and another household's token cannot write into it.

Real app, real get_db / tenant_session (search_path per tenant), real advisory lock. Invented data.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.wallet_feed import WalletClaim
from app.services.tenant_service import tenant_session
from tests.walletfeed_samples import Phone, body, headers

pytestmark = pytest.mark.e2e

CARD = "simplefin-ACT-APPLE"


def _phone_client():
    from app.main import app

    return TestClient(app)  # no cookie: the iPhone only has the Authorization value


def test_history_lands_in_the_tokens_own_schema_and_matches_simplefin_rows(client, client2, e2e_setup, second_tenant_setup):
    from app.api import wallet_feed as wallet_feed_api

    wallet_feed_api.feed_limiter._requests.clear()
    schema, schema2 = e2e_setup["tenant_schema"], second_tenant_setup["tenant_schema"]
    auth = client.post("/api/v1/wallet-feed/connect").json()["authorization"]
    auth2 = client2.post("/api/v1/wallet-feed/connect").json()["authorization"]
    assert auth != auth2

    p = Phone(seed=11, clock=datetime.now(timezone.utc) - timedelta(minutes=30))
    now = datetime.now(timezone.utc)
    txns = [p.purchase(now - timedelta(days=d, hours=3)) for d in range(1, 400, 2)]
    with tenant_session(schema) as db:
        db.add(Account(id=CARD, name="Apple Card", institution="Apple Card", account_type="credit_card",
                       display_group="Credit Cards", include_in_nw=True, is_active=True))
        for n, t in enumerate(txns[:30]):  # SimpleFIN had the last two months
            when = datetime.fromisoformat(t["transacted_at"].replace("Z", "+00:00")).astimezone().date() + timedelta(days=1)
            db.add(Transaction(id=f"simplefin-TRN-pg{n}", account_id=CARD, date=when, amount=Decimal(str(t["amount"])),
                               merchant=t["merchant_name"].upper(), source="simplefin"))
        db.commit()

    phone = _phone_client()
    test = p.test_event("transaction.created")
    assert phone.post("/api/v1/wallet-feed/events", content=body(test), headers=headers(test, auth)).status_code == 200
    for ev in p.history(txns):
        r = phone.post("/api/v1/wallet-feed/events", content=body(ev), headers=headers(ev, auth))
        assert r.status_code == 200, r.text
    other = p.created(p.purchase(now - timedelta(days=1)))
    assert phone.post("/api/v1/wallet-feed/events", content=body(other), headers=headers(other, auth2)).status_code == 200

    with tenant_session(schema) as db:
        rows = db.execute(select(Transaction).where(Transaction.account_id == CARD)).scalars().all()
        assert {r.id for r in rows} == {"walletfeed-" + t["id"] for t in txns}
        assert len(db.execute(select(WalletClaim)).scalars().all()) == 30
        assert db.get(Transaction, "walletfeed-" + other["data"]["id"]) is None  # the other household's event
    with tenant_session(schema2) as db:
        assert db.get(Transaction, "walletfeed-" + other["data"]["id"]) is not None
        assert db.execute(select(Transaction).where(Transaction.id.like("walletfeed-%"))).scalars().all().__len__() == 1

    status = client.get("/api/v1/wallet-feed/status").json()
    assert status["history"]["done"] and status["purchases"] == len(txns) and status["matched"] == 30
    assert status["last_test_at"] and status["accounts"][0]["leftovers"]["count"] == 0
    assert client.delete("/api/v1/wallet-feed").json()["connected"] is False
    assert phone.post("/api/v1/wallet-feed/events", content=body(other), headers=headers(other, auth)).status_code == 401
    client2.delete("/api/v1/wallet-feed")
