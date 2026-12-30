"""WalletFeed sample events, built from the documented contract (https://walletfeed.app/docs/webhooks/,
format version 2), for the unit tests, the e2e tests and scripts/walletfeed_session.py.

Everything here is invented (Claudius Banks' Apple Card); nothing comes from a real Wallet.

- `Phone` is one iPhone's WalletFeed destination: it makes envelopes (evt_ + 32 hex, version 2, UTC
  timestamps with milliseconds, livemode), transactions with every documented field, history pages of at
  most 100 newest first, balances with booked/available/credit, account events, the Send Test samples,
  and Standard Webhooks signature headers.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import random
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

APPLE_CARD_ID = "4F1E2D3C-5B6A-4798-8A9B-0C1D2E3F4A5B"
APPLE_CASH_ID = "9A2B7C4D-1E3F-4A5B-8C7D-6E5F4A3B2C1D"
SAVINGS_ID = "7C3B2A19-0F8E-4D7C-9B6A-5F4E3D2C1B0A"
SAMPLE_ACCOUNT_ID = "00000000-0000-0000-0000-000000000001"
SAMPLE_TXN_ID = "00000000-0000-0000-0000-000000000000"

ACCOUNTS = {
    APPLE_CARD_ID: ("Apple Card", "liability"),
    APPLE_CASH_ID: ("Apple Cash", "asset"),
    SAVINGS_ID: ("Savings", "asset"),
}

# (merchant, WalletFeed category, MCC, typical amount)
MERCHANTS = [
    ("Blue Bottle Coffee", "dining", "5814", 6.75),
    ("Trader Joe's", "groceries", "5411", 74.0),
    ("Shell", "fuel", "5541", 48.0),
    ("Uber", "transport", "4121", 23.0),
    ("Target", "shopping", "5310", 61.0),
    ("Apple Services", "subscriptions", "5818", 2.99),
    ("Delta", "travel", "3058", 214.6),
    ("AMC Theatres", "entertainment", "7832", 31.0),
    ("CVS Pharmacy", "health", "5912", 18.0),
    ("Nike", "shopping", "5661", 120.0),
]


def iso(dt: datetime, ms: bool = False) -> str:
    dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    if ms:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def wallet_uuid(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4)).upper()


@dataclass
class Phone:
    seed: int = 0
    clock: datetime = field(default_factory=lambda: datetime.now(timezone.utc) - timedelta(minutes=5))

    def __post_init__(self):
        self.rng = random.Random(self.seed)

    # ── envelopes ────────────────────────────────────────────────────────

    def tick(self, seconds: float = 1.0) -> datetime:
        self.clock += timedelta(seconds=seconds)
        return self.clock

    def event_id(self) -> str:
        return "evt_" + f"{self.rng.getrandbits(128):032x}"

    def envelope(self, etype: str, data: dict, *, livemode: bool = True, at: datetime | None = None) -> dict:
        return {"id": self.event_id(), "type": etype, "version": 2,
                "timestamp": iso(at or self.tick(), ms=True), "livemode": livemode, "data": data}

    # ── transactions ─────────────────────────────────────────────────────

    def txn(self, *, amount: float, when: datetime, merchant: str = "Blue Bottle Coffee", category: str | None = "dining",
            mcc: str | None = "5814", status: str = "posted", ftype: str = "pointOfSale", tid: str | None = None,
            account_id: str = APPLE_CARD_ID, description: str | None = None) -> dict:
        name, kind = ACCOUNTS.get(account_id, ("Sample Card", "liability"))
        posted = status == "posted"
        return {
            "id": tid or wallet_uuid(self.rng),
            "account_id": account_id,
            "account_name": name,
            "account_type": kind,
            "amount": round(amount, 2) if amount != int(amount) else int(amount),
            "direction": "debit" if amount < 0 else "credit",
            "currency": "USD",
            "status": status,
            "wallet_status": "booked" if posted else "pending",
            "type": ftype,
            "description": description or merchant,
            "original_description": (description or merchant).upper() + " SPRINGFIELD MA",
            "merchant_name": merchant,
            "merchant_category_code": mcc,
            "category": category,
            "transacted_at": iso(when),
            "posted_at": iso(when + timedelta(days=1)) if posted else None,
            "foreign_amount": None,
            "foreign_currency": None,
            "exchange_rate": None,
        }

    def purchase(self, when: datetime, **kw) -> dict:
        m, cat, mcc, base = self.rng.choice(MERCHANTS)
        amount = kw.pop("amount", None)
        if amount is None:
            amount = -round(max(1.0, self.rng.gauss(base, base * 0.25)), 2)
        return self.txn(amount=amount, when=when, merchant=m, category=cat, mcc=mcc, **kw)

    def created(self, t: dict, **kw) -> dict:
        return self.envelope("transaction.created", t, **kw)

    def updated(self, t: dict, **kw) -> dict:
        return self.envelope("transaction.updated", t, **kw)

    def deleted(self, tid: str, reason: str = "rejected", account_id: str = APPLE_CARD_ID, **kw) -> dict:
        return self.envelope("transaction.deleted", {"id": tid, "account_id": account_id, "reason": reason}, **kw)

    def backfilled(self, txns: list[dict], *, run: str, has_more: bool, source: str = "history", **kw) -> dict:
        return self.envelope("transaction.backfilled", {"source": source, "run": run, "account_id": None,
                                                        "has_more": has_more, "transactions": txns}, **kw)

    def history(self, txns: list[dict], page: int = 100, source: str = "history") -> list[dict]:
        """Initial History / Send History: newest first, pages of at most `page`, last page has_more false
        (an empty last page when the count divides evenly, as the contract allows)."""
        ordered = sorted(txns, key=lambda t: t["transacted_at"], reverse=True)
        run = wallet_uuid(self.rng)
        pages = [ordered[i:i + page] for i in range(0, len(ordered), page)]
        if not pages or len(pages[-1]) == page:
            pages.append([])
        return [self.backfilled(p, run=run, has_more=i < len(pages) - 1, source=source) for i, p in enumerate(pages)]

    # ── balances and accounts ────────────────────────────────────────────

    def balance(self, booked: float | None, *, as_of: datetime, account_id: str = APPLE_CARD_ID,
                limit: float = 8000, trigger: str = "change", **kw) -> dict:
        name, kind = ACCOUNTS.get(account_id, ("Sample Card", "liability"))
        credit = None
        if kind == "liability":
            credit = {"limit": limit, "available_credit": round(limit + (booked or 0), 2), "minimum_payment": 35,
                      "payment_due_date": (as_of + timedelta(days=20)).date().isoformat(), "overdue_amount": None}
        return self.envelope("balance.updated", {
            "account_id": account_id, "account_name": name, "account_type": kind, "currency": "USD",
            "booked": None if booked is None else {"amount": booked, "direction": "debit" if booked < 0 else "credit",
                                                   "as_of": iso(as_of)},
            "available": {"amount": round(limit + (booked or 0), 2), "direction": "credit", "as_of": iso(as_of)},
            "credit": credit, "trigger": trigger,
            "snapshot": {"id": wallet_uuid(self.rng), "index": 1, "count": 1} if trigger == "snapshot" else None,
        }, **kw)

    def account(self, etype: str = "account.added", account_id: str = APPLE_CARD_ID, **kw) -> dict:
        name, kind = ACCOUNTS[account_id]
        return self.envelope(etype, {
            "id": account_id, "name": name, "description": name, "institution_name": "Apple", "account_type": kind,
            "currency": "USD", "opening_date": "2023-04-02" if kind == "liability" else None,
            "credit": {"limit": 8000, "available_credit": None, "minimum_payment": 35,
                       "payment_due_date": "2026-12-31", "overdue_amount": None} if kind == "liability" else None,
            "trigger": "change", "snapshot": None,
        }, **kw)

    def account_removed(self, account_id: str, reason: str = "wallet") -> dict:
        return self.envelope("account.removed", {"id": account_id, "name": None, "reason": reason})

    # ── Send Test ────────────────────────────────────────────────────────

    def test_event(self, kind: str = "transaction.created") -> dict:
        """WalletFeed's Send Test: sample data, livemode false, a new id each time."""
        now = self.tick()
        if kind.startswith("transaction"):
            t = self.txn(amount=-4.2, when=now, merchant="WalletFeed test transaction", category="other", mcc=None,
                         status="pending" if kind == "transaction.created" else "posted", tid=SAMPLE_TXN_ID,
                         account_id=SAMPLE_ACCOUNT_ID)
            t["account_name"] = "Sample Card"
            if kind == "transaction.backfilled":
                return self.backfilled([t], run=wallet_uuid(self.rng), has_more=False, livemode=False)
            if kind == "transaction.deleted":
                return self.envelope(kind, {"id": SAMPLE_TXN_ID, "account_id": SAMPLE_ACCOUNT_ID, "reason": "removed"},
                                     livemode=False)
            return self.envelope(kind, t, livemode=False)
        if kind == "balance.updated":
            ev = self.balance(-42, as_of=now, account_id=SAMPLE_ACCOUNT_ID, limit=1000, trigger="snapshot", livemode=False)
            ev["data"]["account_name"] = "Sample Card"
            ev["data"]["available"]["amount"] = 953.8
            ev["data"]["credit"]["available_credit"] = 953.8
            return ev
        raise ValueError(kind)


def body(event: dict) -> bytes:
    return json.dumps(event, separators=(",", ":")).encode()


def headers(event: dict, authorization: str | None, *, secret: str | None = None, ts: int | None = None) -> dict:
    """What WalletFeed sends with an event: Standard Webhooks headers, WalletFeed-Event, User-Agent,
    and Authorization exactly as typed."""
    raw = body(event)
    stamp = str(ts if ts is not None else int(datetime.now(timezone.utc).timestamp()))
    h = {"Content-Type": "application/json", "User-Agent": "WalletFeed-Webhooks/2", "WalletFeed-Event": event["type"],
         "webhook-id": event["id"], "webhook-timestamp": stamp}
    key = base64.b64decode((secret or "whsec_" + base64.b64encode(b"unsigned-sample-key").decode()).removeprefix("whsec_"))
    sig = base64.b64encode(hmac.new(key, f"{event['id']}.{stamp}.".encode() + raw, hashlib.sha256).digest()).decode()
    h["webhook-signature"] = f"v1,{sig}"
    if authorization is not None:
        h["Authorization"] = authorization
    return h


def new_signing_secret(rng: random.Random | None = None) -> str:
    rng = rng or random.Random(7)
    return "whsec_" + base64.b64encode(bytes(rng.getrandbits(8) for _ in range(24))).decode()


@dataclass
class Scenario:
    """A truth set of Apple Card transactions, the events that deliver it, and the SimpleFIN rows that
    already exist for some date ranges (dated when they posted, 0-3 days after the purchase)."""
    truth: dict[str, dict]
    history: list[dict]
    live: list[dict]
    simplefin: list[dict]  # {id, date, amount, merchant}


def day_of(t: dict):
    """The purchase day in this process's time zone (what Tallied stores)."""
    return datetime.fromisoformat(t["transacted_at"].replace("Z", "+00:00")).astimezone().date()


def scenario(seed: int, days: int = 730, windows=((700, 655), (420, 375), (200, 155), (60, 15)),
             prefix: str = "simplefin-TRN") -> Scenario:
    rng = random.Random(seed)
    p = Phone(seed=seed, clock=datetime.now(timezone.utc) - timedelta(hours=6))

    def at(days_ago: float, hour: int = 15) -> datetime:
        d = datetime.now(timezone.utc) - timedelta(days=days_ago)
        return d.replace(hour=hour, minute=2, second=11, microsecond=0)

    truth: dict[str, dict] = {}
    for d in range(days, 20, -1):
        for _ in range(rng.choice((0, 0, 1, 1, 2))):
            t = p.purchase(at(d, hour=rng.randint(0, 23)))
            if rng.random() < 0.08:  # two equal charges on one day
                twin = p.txn(amount=t["amount"], when=at(d, hour=rng.randint(0, 23)), merchant=t["merchant_name"],
                             category=t["category"], mcc=t["merchant_category_code"])
                truth[twin["id"]] = twin
            truth[t["id"]] = t
        if d % 30 == 0:
            refund = p.txn(amount=round(rng.uniform(10, 60), 2), when=at(d), merchant="Target", category="shopping",
                           mcc="5310", ftype="refund")
            payment = p.txn(amount=round(rng.uniform(300, 900), 2), when=at(d - 1), merchant="Payment",
                            category=None, mcc=None, ftype="transfer")
            truth[refund["id"]] = refund
            truth[payment["id"]] = payment
    history = p.history(list(truth.values()))
    # Live: the last 20 days, created pending then posted (some with a tip), some declined, one reissued.
    live: list[dict] = []
    for d in range(19, 0, -1):
        t = p.purchase(at(d), status="pending")
        live.append(p.created(t))
        final = {**t, "status": "posted", "wallet_status": "booked", "posted_at": iso(at(d) + timedelta(days=1))}
        if rng.random() < 0.3:
            final["amount"] = round(t["amount"] - rng.choice((1, 2.5, 4)), 2)
        if rng.random() < 0.15:
            live.append(p.deleted(t["id"], "rejected"))
            continue
        live.append(p.updated(final))
        truth[t["id"]] = final
        if d == 7:
            new = {**final, "id": wallet_uuid(rng)}
            live += [p.deleted(t["id"], "removed"), p.created(new)]
            del truth[t["id"]]
            truth[new["id"]] = new
    simplefin = []
    now = datetime.now(timezone.utc)
    for n, t in enumerate(sorted(truth.values(), key=lambda t: t["transacted_at"])):
        when = datetime.fromisoformat(t["transacted_at"].replace("Z", "+00:00"))
        if any(lo >= (now - when).days >= hi for lo, hi in windows):
            posted = when + timedelta(days=rng.randint(0, 3))
            simplefin.append({"id": f"{prefix}-{seed}-{n}", "date": posted.astimezone().date(), "amount": t["amount"],
                              "merchant": (t["merchant_name"] or "").upper() + " #" + str(rng.randint(100, 999))})
    return Scenario(truth=truth, history=history, live=live, simplefin=simplefin)


def interleave(sc: Scenario, seed: int, any_order: bool) -> list[dict]:
    """The order the events arrive in: history newest first with live events in between, or any order."""
    rng = random.Random(seed * 7919)
    if any_order:
        events = sc.history + sc.live
        rng.shuffle(events)
        return events
    live = list(sc.live)
    rng.shuffle(live)
    out, i = [], 0
    for ev in sc.history:
        out.append(ev)
        while i < len(live) and rng.random() < 0.3:
            out.append(live[i])
            i += 1
    return out + live[i:]


def spending_by_month(truth: dict[str, dict]) -> dict[str, float]:
    """What Tallied must count per month for the truth set: purchases net of refunds, card payments left out."""
    out: dict[str, float] = {}
    for t in truth.values():
        if t["type"] == "transfer":
            continue
        k = day_of(t).strftime("%Y-%m")
        out[k] = round(out.get(k, 0.0) - t["amount"], 2)
    return out
