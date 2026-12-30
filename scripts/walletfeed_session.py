#!/usr/bin/env python3
"""A full simulated WalletFeed session against a running Tallied over HTTP (local database only).

Gives Claudius Banks an Apple Card that SimpleFIN has been syncing (four 45-day windows of rows), then
plays what WalletFeed on an iPhone would send: Send Test, two years of history in pages of 100 with live
events arriving in between, pending charges posting (some with a tip), declines, a reissued charge,
balances (newer then older), and Apple Cash appearing. Then checks over the API that every month's
credit-card spending grew by exactly the Apple Card truth set: nothing missing and nothing counted twice.

    cd backend
    PYTHONPATH=. uv run python ../scripts/walletfeed_session.py prepare   # local DB rows + baseline
    PYTHONPATH=. uv run python ../scripts/walletfeed_session.py connect   # or the Settings tab made the key
    PYTHONPATH=. uv run python ../scripts/walletfeed_session.py send      # test, history, live events
    PYTHONPATH=. uv run python ../scripts/walletfeed_session.py verify    # exit 1 on any difference

State (the events and the Authorization value) is kept in $TMPDIR/walletfeed_session.json. Refuses a
database that is not on localhost. All data is invented.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import date
from decimal import Decimal
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from tests.walletfeed_samples import APPLE_CASH_ID, Phone, body, headers, interleave, scenario, spending_by_month

BASE = os.environ.get("TALLIED_BASE", "http://localhost:8000")
EMAIL = os.environ.get("TALLIED_EMAIL", "claudius@tallied.dev")
PASSWORD = os.environ.get("TALLIED_PASSWORD", "demo123")
SCHEMA = os.environ.get("TALLIED_SCHEMA", "tenant_claudius")
STATE = Path(os.environ.get("TMPDIR") or tempfile.gettempdir()) / "walletfeed_session.json"
SEED = 2026
CARD = "simplefin-ACT-APPLE"
SINCE = "2000-01-01"


def _json_default(v):
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    raise TypeError(type(v))


def load() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(state: dict) -> None:
    STATE.write_text(json.dumps(state, default=_json_default))


class Browser:
    """The owner's signed-in browser (cookie session)."""

    def __init__(self):
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        self.call("POST", "/api/v1/auth/login", {"email": EMAIL, "password": PASSWORD})

    def call(self, method: str, path: str, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(BASE + path, data=data, method=method, headers={"Content-Type": "application/json"})
        with self.opener.open(req, timeout=60) as r:
            return json.loads(r.read() or b"null")


def monthly_card_totals(browser: Browser) -> dict[str, float]:
    rows = browser.call("GET", f"/api/v1/spending/monthly-trend?account_types=credit_card&from_date={SINCE}")
    return {r["month"]: round(-r["total"], 2) for r in rows}


def prepare() -> None:
    from app.config import settings
    from app.models.account import Account
    from app.models.simplefin_link import SimpleFinAccountConfig, SimpleFinLink
    from app.models.transaction import Transaction
    from app.services.crypto import encrypt_secret
    from app.services.tenant_service import tenant_session

    if urlparse(settings.database_url).hostname not in ("localhost", "127.0.0.1"):
        sys.exit("refusing: this writes test rows and needs a local database")
    browser = Browser()
    baseline = monthly_card_totals(browser)  # Claudius' other cards, before the Apple Card exists
    sc = scenario(SEED, prefix="simplefin-TRN-APPLE")
    with tenant_session(SCHEMA) as db:
        if db.get(Account, CARD) is not None:
            sys.exit("already prepared: run `make seed-test` first for a clean session")
        db.add(Account(id=CARD, name="Apple Card", institution="Apple Card", account_type="credit_card",
                       display_group="Credit Cards", include_in_nw=True, is_active=True))
        link = db.query(SimpleFinLink).first()
        if link is None:
            link = SimpleFinLink(access_url=encrypt_secret("https://claudius:demo@bridge.example.invalid/simplefin"))
            db.add(link)
            db.flush()
        db.add(SimpleFinAccountConfig(simplefin_link_id=link.id, simplefin_account_id="ACT-APPLE", account_name="Apple Card",
                                      institution="Apple Card", account_type="credit_card", sync_balances=True,
                                      sync_transactions=True, local_account_id=CARD))
        for r in sc.simplefin:
            db.add(Transaction(id=r["id"], account_id=CARD, date=r["date"], amount=Decimal(str(r["amount"])),
                               merchant=r["merchant"], source="simplefin", is_recurring=False))
        db.commit()
    with_simplefin = monthly_card_totals(browser)
    save({"baseline": baseline, "with_simplefin": with_simplefin, "simplefin_rows": len(sc.simplefin),
          "truth_count": len(sc.truth)})
    print(f"prepared: Apple Card with {len(sc.simplefin)} SimpleFIN rows; truth set {len(sc.truth)} transactions")


def connect() -> None:
    browser = Browser()
    status = browser.call("GET", "/api/v1/wallet-feed/status")
    res = browser.call("POST", "/api/v1/wallet-feed/key" if status["connected"] else "/api/v1/wallet-feed/connect")
    state = load()
    state["authorization"] = res["authorization"]
    state["url"] = res["url"]
    save(state)
    print(f"connected: webhook URL {res['url']}")


def post(state: dict, event: dict) -> int:
    req = urllib.request.Request(state["url"], data=body(event), method="POST",
                                 headers=headers(event, state["authorization"]))
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def send() -> None:
    state = load()
    sc = scenario(SEED, prefix="simplefin-TRN-APPLE")
    phone = Phone(seed=SEED + 1)
    tests = [phone.test_event(k) for k in ("transaction.created", "transaction.updated", "balance.updated")]
    events = interleave(sc, SEED, any_order=False)
    extra = [
        phone.account("account.added", APPLE_CASH_ID),
        phone.created(phone.txn(amount=-25, when=phone.clock, merchant="Alex", category=None, mcc=None, ftype="transfer",
                                account_id=APPLE_CASH_ID)),
        phone.balance(-1243.18, as_of=phone.clock),
        phone.balance(-1100.00, as_of=phone.clock.replace(hour=0)),  # older as_of, arrives later: ignored
    ]
    codes: dict[int, int] = {}
    for ev in tests + events + extra:
        code = post(state, ev)
        codes[code] = codes.get(code, 0) + 1
        if code != 200:
            print(f"  {ev['type']} {ev['id']}: HTTP {code}")
    repeat = post(state, events[0])  # WalletFeed resends an event after an error: skipped
    print(f"sent {len(tests)} test, {len(sc.history)} history pages, {len(sc.live)} live, {len(extra)} other events: "
          f"{codes}; a repeat answered {repeat}")
    state["sent"] = codes
    save(state)


def verify() -> int:
    state = load()
    sc = scenario(SEED, prefix="simplefin-TRN-APPLE")
    browser = Browser()
    after = monthly_card_totals(browser)
    truth = spending_by_month(sc.truth)
    months = sorted(set(after) | set(state["baseline"]) | set(truth))
    bad = []
    print(f"{'month':8} {'other cards':>12} {'+ SimpleFIN':>12} {'Apple truth':>12} {'after':>12}  diff")
    for m in months:
        base, sf = state["baseline"].get(m, 0.0), state["with_simplefin"].get(m, 0.0)
        want, got = round(base + truth.get(m, 0.0), 2), after.get(m, 0.0)
        diff = round(got - want, 2)
        if abs(diff) > 0.005:
            bad.append(m)
        print(f"{m:8} {base:12.2f} {sf:12.2f} {truth.get(m, 0.0):12.2f} {got:12.2f}  {diff:+.2f}")
    status = browser.call("GET", "/api/v1/wallet-feed/status")
    card = next(a for a in status["accounts"] if a["name"] == "Apple Card")
    cash = next(a for a in status["accounts"] if a["name"] == "Apple Cash")
    print(f"status: test {status['last_test_at']}, last {status['last_event_at']}, purchases {status['purchases']}, "
          f"{status['oldest']}..{status['newest']}, history done {status['history']['done']} "
          f"({status['history']['pages']} pages), matched {status['matched']} of {state['simplefin_rows']}, "
          f"leftovers {card['leftovers']}, Apple Card {card['handling']} {card['local_account_id']}, "
          f"SimpleFIN off for {card['simplefin_switched_off']}, Apple Cash {cash['handling']}")
    snap = browser.call("GET", "/api/v1/snapshot")
    apple = next((a for layer in snap["layers"] for a in layer["accounts"] if a["id"] == CARD), None)
    print(f"net worth reads Apple Card at {apple and apple['balance']} on {apple and apple['balance_date']} (expected -1243.18)")
    ok = (not bad and status["history"]["done"] and status["matched"] == state["simplefin_rows"]
          and card["leftovers"]["count"] == 0 and cash["handling"] == "undecided"
          and apple is not None and abs(apple["balance"] + 1243.18) < 0.005)
    print("OK: every month matches the truth set" if ok else f"MISMATCH in {bad or 'status'}")
    return 0 if ok else 1


if __name__ == "__main__":
    step = sys.argv[1] if len(sys.argv) > 1 else ""
    if step == "prepare":
        prepare()
    elif step == "connect":
        connect()
    elif step == "send":
        send()
    elif step == "verify":
        sys.exit(verify())
    else:
        sys.exit(__doc__)
