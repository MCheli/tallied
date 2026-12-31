"""Which banks behind the SimpleFIN connection have a dead or silent link (SYNC-WARN-002).

A bank link can drop while every sync still "succeeds": SimpleFIN keeps answering, adds a warning
("Connection to <bank> may need attention. Auth required") and keeps sending the last balance it
had. For months nobody noticed, and the bank's purchases were missing from every spending total.

Three signals, worked out from what is already stored (sync_jobs, balance_snapshots, transactions):

  (a) warning      the provider's warning names the bank in completed syncs at least
                   WARNED_MIN_HOURS apart (two in a row, about 12 hours apart). A single warning is
                   often transient; a scheduler restart runs extra syncs minutes apart, so it is
                   elapsed time, not a count, that confirms it. Failed syncs in between are ignored.
  (b) frozen       an account's newest balance date from the provider is more than
                   STALE_BALANCE_DAYS old although syncs kept succeeding after it.
  (c) all failed   every sync of the provider has failed for more than ALL_FAILED_DAYS.

Only accounts with balances or transactions switched on in Settings count, so a bank that has been
switched off never nags. "Since" comes from the sync history: the first job of the unbroken run of
warned syncs, the frozen balance date, or the first failed sync. Times are the jobs' finished_at
(written by the app in UTC; started_at is the database's clock).

After each scheduled sync, `record_after_scheduled_sync` decides which lines the scheduler logs
(BANK LINK DOWN when a link is first reported down and again every REPEAT_DAYS while it stays down,
BANK LINK RESTORED when it recovers) and keeps what it logged on that sync_jobs row
(`link_alerts`), so a scheduler restart does not repeat a line and the weekly recap can tell
which weeks a bank was missing from.

WalletFeed (Apple Card pushed from the iPhone, services/wallet_feed.py) has no sync job, so the scheduler
checks it on the same schedule (`record_wallet_feed_check`, notes on a sync_jobs row with provider
"walletfeed" written only when there is something to note). An account WalletFeed feeds is down when

  (d) silent       no event of any kind came for WALLET_SILENT_DAYS days (counted from the connection
                   when nothing has arrived yet, so a new feed never warns on its first day), or
  (e) unseen       a payment to that card left another household account (category Credit Card
                   Payment, merchant naming every significant word of the card's name) and no credit
                   of that amount appeared on the card within PAYMENT_CREDIT_DAYS days: money left for
                   the card, but the feed did not see it.

The remedy is the same in both cases (open WalletFeed on the iPhone), and the lines say so.

A card that moved from SimpleFIN to WalletFeed keeps its old SimpleFIN outage in the record, but the recap
leaves that outage out for the weeks WalletFeed's history has filled in: nothing is missing from them.

The lines carry the bank's name and dates only: no amounts, account numbers or credentials.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.balance import BalanceSnapshot
from app.models.simplefin_link import SimpleFinAccountConfig
from app.models.sync_job import SyncJob
from app.models.transaction import Transaction, bank_day, bank_day_column

PROVIDER = "simplefin"
PROVIDER_LABEL = "SimpleFIN"
ALL_BANKS_KEY = "*"

WARNED_MIN_HOURS = 10
STALE_BALANCE_DAYS = 3
ALL_FAILED_DAYS = 2
REPEAT_DAYS = 7
HISTORY_JOBS = 2000  # about 2.5 years of twice-daily syncs

# Account types whose balance moves every few days; a mortgage or loan the bank updates monthly
# would otherwise look frozen. Accounts that sync transactions always count.
DAILY_BALANCE_TYPES = ("cash", "credit_card")

WALLET_PROVIDER = "walletfeed"
WALLET_KEY_PREFIX = "walletfeed:"
WALLET_SILENT_DAYS = 14
PAYMENT_CREDIT_DAYS = 5
PAYMENT_EARLY_DAYS = 2  # a card can show the payment a day or two before the bank account does
PAYMENT_LOOKBACK_DAYS = 45
CARD_PAYMENT_CATEGORIES = ("Credit Card Payment", "Credit Card Payments")
NAME_STOPWORDS = frozenset({"the", "my", "and", "of", "account", "acct"})
WALLET_REMEDY = "open WalletFeed on the iPhone"

DOWN_PREFIX = "BANK LINK DOWN:"
RESTORED_PREFIX = "BANK LINK RESTORED:"

# The scheduler adds these notes to a job's warnings itself; they are not the provider's warnings.
RECONNECTED_SUFFIX = " was reconnected; its history was kept."
CREDIT_MARK_DROPPED_SUFFIX = "; the mark that it is a credit was removed."  # services/card_credit.py
SCHEDULER_NOTE_SUFFIXES = (RECONNECTED_SUFFIX, CREDIT_MARK_DROPPED_SUFFIX)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _day(d: date) -> str:
    return f"{d:%b} {d.day}, {d.year}"


@dataclass
class DownLink:
    key: str
    institution: str
    since: date
    syncs_transactions: bool
    last_transaction: date | None = None
    reasons: list[str] = field(default_factory=list)
    provider: str = PROVIDER

    def log_line(self) -> str:
        if self.provider == WALLET_PROVIDER:
            missing = (f"purchases after {self.last_transaction.isoformat()} may be missing" if self.last_transaction
                       else "its purchases may be missing")
            return (f"{DOWN_PREFIX} {self.institution} since {self.since.isoformat()}: {missing} "
                    f"because WalletFeed stopped sending; {WALLET_REMEDY}")
        if self.syncs_transactions and self.last_transaction:
            missing = f"purchases after {self.last_transaction.isoformat()} are missing"
        elif self.syncs_transactions:
            missing = "its purchases are missing"
        else:
            missing = "its balances are out of date"
        return (f"{DOWN_PREFIX} {self.institution} since {self.since.isoformat()}: "
                f"{missing} until it is signed in again at {PROVIDER_LABEL}")


@dataclass
class _Bank:
    institution: str
    configs: list[SimpleFinAccountConfig]

    @property
    def syncs_transactions(self) -> bool:
        return any(c.sync_transactions for c in self.configs)


def _banks(db: Session) -> dict[str, _Bank]:
    """The banks with at least one account whose balances or transactions are switched on."""
    banks: dict[str, _Bank] = {}
    rows = db.query(SimpleFinAccountConfig).filter(
        or_(SimpleFinAccountConfig.sync_balances.is_(True), SimpleFinAccountConfig.sync_transactions.is_(True))
    ).all()
    for cfg in rows:
        name = (cfg.institution or "").strip() or cfg.account_name
        banks.setdefault(_norm(name), _Bank(institution=re.sub(r"\s+", " ", name.strip()), configs=[])).configs.append(cfg)
    return banks


def _names_bank(warnings: list | None, key: str) -> bool:
    return any(key in _norm(str(w)) for w in (warnings or []) if not str(w).endswith(SCHEDULER_NOTE_SUFFIXES))


def _last_transaction(db: Session, configs: list[SimpleFinAccountConfig]) -> date | None:
    ids = [c.local_account_id for c in configs if c.sync_transactions and c.local_account_id]
    if not ids:
        return None
    return db.query(func.max(bank_day_column())).filter(Transaction.account_id.in_(ids)).scalar()


def _warned_since(jobs: list[SyncJob], key: str) -> date | None:
    """(a): the start of the unbroken run of completed syncs warning about this bank, once confirmed."""
    run = []
    for j in jobs:  # newest first
        if j.status != "succeeded":
            continue
        if not _names_bank(j.warnings, key):
            break
        run.append(j)
    if len(run) >= 2 and run[0].finished_at - run[-1].finished_at >= timedelta(hours=WARNED_MIN_HOURS):
        return run[-1].finished_at.date()
    return None


def _frozen_since(db: Session, jobs: list[SyncJob], bank: _Bank, now: datetime) -> date | None:
    """(b): the oldest frozen balance date among the bank's accounts, if syncs kept succeeding after it."""
    frozen = []
    for cfg in bank.configs:
        if not cfg.sync_balances or not cfg.local_account_id:
            continue
        if not cfg.sync_transactions:
            account_type = db.query(Account.account_type).filter(Account.id == cfg.local_account_id).scalar()
            if account_type not in DAILY_BALANCE_TYPES:
                continue
        newest = db.query(func.max(BalanceSnapshot.snapshot_date)).filter(
            BalanceSnapshot.account_id == cfg.local_account_id, BalanceSnapshot.source == PROVIDER).scalar()
        if newest is None or (now.date() - newest).days <= STALE_BALANCE_DAYS:
            continue
        stale_from = newest + timedelta(days=STALE_BALANCE_DAYS)
        if any(j.status == "succeeded" and j.finished_at.date() > stale_from for j in jobs):
            frozen.append(newest)
    return min(frozen) if frozen else None


def _all_failed_since(jobs: list[SyncJob], now: datetime) -> date | None:
    """(c): every sync since the first of an unbroken run of failures, if that run is older than ALL_FAILED_DAYS."""
    first_failed = None
    for j in jobs:  # newest first
        if j.status != "failed":
            break
        first_failed = j
    if first_failed is None:
        return None
    failing_since = first_failed.finished_at
    return failing_since.date() if now - failing_since > timedelta(days=ALL_FAILED_DAYS) else None


def _completed_jobs(db: Session, now: datetime) -> list[SyncJob]:
    return (
        db.query(SyncJob)
        .filter(SyncJob.provider == PROVIDER, SyncJob.status.in_(("succeeded", "failed")),
                SyncJob.finished_at.isnot(None), SyncJob.finished_at <= now)
        .order_by(SyncJob.finished_at.desc())
        .limit(HISTORY_JOBS)
        .all()
    )


def down_links(db: Session, now: datetime | None = None) -> list[DownLink]:
    """The configured banks whose link is down right now, with the date each went down."""
    now = now or _utcnow()
    banks = _banks(db)
    if not banks:
        return []
    jobs = _completed_jobs(db, now)
    out: list[DownLink] = []
    for key, bank in banks.items():
        found = {"warning": _warned_since(jobs, key), "frozen balance": _frozen_since(db, jobs, bank, now)}
        found = {reason: since for reason, since in found.items() if since}
        if found:
            out.append(DownLink(key=key, institution=bank.institution, since=min(found.values()),
                                syncs_transactions=bank.syncs_transactions,
                                last_transaction=_last_transaction(db, bank.configs), reasons=sorted(found)))
    if (since := _all_failed_since(jobs, now)) is not None:
        every = [c for b in banks.values() for c in b.configs]
        out.append(DownLink(key=ALL_BANKS_KEY, institution=f"every bank through {PROVIDER_LABEL}", since=since,
                            syncs_transactions=any(b.syncs_transactions for b in banks.values()),
                            last_transaction=_last_transaction(db, every), reasons=["all syncs failed"]))
    return sorted(out, key=lambda d: (d.since, d.institution))


# ── What the scheduler logs, and the record of it ────────────────────────────

@dataclass
class LinkEvent:
    level: int
    line: str


def _notes(db: Session, before: datetime | None = None, providers: tuple[str, ...] = (PROVIDER,)) -> list[tuple[datetime, dict]]:
    """Every link_alerts note, oldest first, with the finish time of the job that carries it."""
    q = db.query(SyncJob.finished_at, SyncJob.link_alerts).filter(
        SyncJob.provider.in_(providers), SyncJob.link_alerts.isnot(None), SyncJob.finished_at.isnot(None))
    if before is not None:
        q = q.filter(SyncJob.finished_at <= before)
    out = []
    for at, notes in q.order_by(SyncJob.finished_at, SyncJob.id).all():
        out += [(at, n) for n in (notes or []) if isinstance(n, dict) and n.get("key")]
    return out


def record_after_scheduled_sync(db: Session, job_id: int, now: datetime | None = None) -> list[LinkEvent]:
    """Work out the lines to log after the scheduled sync `job_id` and keep them on its row.

    DOWN when a link is first reported down (or comes back down after recovering) and again once
    REPEAT_DAYS have passed since the last DOWN line; RESTORED when a link reported down is no longer
    down. A bank switched off in Settings while down is closed silently. Commits.
    """
    job = db.get(SyncJob, job_id)
    if job is None or job.finished_at is None:
        return []
    now = now or job.finished_at
    down = {d.key: d for d in down_links(db, now)}
    configured = set(_banks(db)) | {ALL_BANKS_KEY}
    events, notes = _decide(db, down, configured, now, PROVIDER)
    if notes:
        job.link_alerts = (job.link_alerts or []) + notes
        db.commit()
    return events


def _decide(db: Session, down: dict[str, DownLink], configured: set[str], now: datetime,
            provider: str) -> tuple[list[LinkEvent], list[dict]]:
    last: dict[str, tuple[datetime, dict]] = {}
    for at, note in _notes(db, before=now, providers=(provider,)):
        last[note["key"]] = (at, note)

    events: list[LinkEvent] = []
    notes: list[dict] = []
    for key, d in down.items():
        prev = last.get(key)
        if prev and prev[1].get("event") == "down" and now - prev[0] < timedelta(days=REPEAT_DAYS):
            continue
        events.append(LinkEvent(logging.WARNING, d.log_line()))
        notes.append({"key": key, "event": "down", "institution": d.institution, "since": d.since.isoformat(),
                      "last_transaction": d.last_transaction.isoformat() if d.last_transaction else None,
                      "syncs_transactions": d.syncs_transactions})
    for key, (_at, note) in last.items():
        if note.get("event") != "down" or key in down:
            continue
        if key in configured:
            events.append(LinkEvent(logging.INFO, f"{RESTORED_PREFIX} {note.get('institution') or key}"))
            notes.append({"key": key, "event": "restored", "institution": note.get("institution")})
        else:
            notes.append({"key": key, "event": "switched off", "institution": note.get("institution")})
    return events, notes


# ── WalletFeed: a feed that stopped sending ──────────────────────────────────

def _significant_words(name: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if len(w) > 1 and w not in NAME_STOPWORDS]


def names_card(merchant: str | None, card_name: str) -> bool:
    """Whether a payment's merchant names the card: every significant word of its name appears in it
    ("APPLECARD GSBANK PAYMENT" names "Apple Card")."""
    words = _significant_words(card_name)
    compact = re.sub(r"[^a-z0-9]+", "", (merchant or "").lower())
    return bool(words) and all(w in compact for w in words)


def _unseen_payment_since(db: Session, account_id: str, card_name: str, connected: date, today: date) -> date | None:
    """(e): the date of the oldest payment to this card from another account with no matching credit on the card."""
    start = max(connected, today - timedelta(days=PAYMENT_LOOKBACK_DAYS))
    payments = [p for p in db.query(Transaction).filter(
        Transaction.account_id != account_id, Transaction.category.in_(CARD_PAYMENT_CATEGORIES),
        Transaction.amount < 0, bank_day_column() >= start,
        bank_day_column() < today - timedelta(days=PAYMENT_CREDIT_DAYS)).order_by(bank_day_column(), Transaction.id).all()
        if names_card(p.merchant, card_name)]
    if not payments:
        return None
    credits = db.query(Transaction).filter(
        Transaction.account_id == account_id, Transaction.amount > 0,
        bank_day_column() >= start - timedelta(days=PAYMENT_EARLY_DAYS)).order_by(bank_day_column(), Transaction.id).all()
    used: set[str] = set()
    for p in payments:
        match = next((c for c in credits if c.id not in used and c.amount == -p.amount
                      and -PAYMENT_EARLY_DAYS <= (bank_day(c) - bank_day(p)).days <= PAYMENT_CREDIT_DAYS), None)
        if match is None:
            return bank_day(p)
        used.add(match.id)
    return None


def wallet_down_links(db: Session, now: datetime | None = None) -> list[DownLink]:
    """The accounts a live WalletFeed connection feeds whose feed has stopped, with the date it stopped."""
    from app.services import wallet_feed

    now = now or _utcnow()
    state = wallet_feed.active_state(db)
    if state is None:
        return []
    last_heard = state.last_event_at or state.connected_at
    out = []
    for wa in wallet_feed.fed_accounts(db):
        found = {}
        if now - last_heard > timedelta(days=WALLET_SILENT_DAYS):
            found["no events"] = last_heard.date()
        if (since := _unseen_payment_since(db, wa.local_account_id, wa.name, state.connected_at.date(), now.date())):
            found["payment not seen"] = since
        if found:
            last = db.query(func.max(Transaction.date)).filter(
                Transaction.account_id == wa.local_account_id, Transaction.source == WALLET_PROVIDER).scalar()
            out.append(DownLink(key=WALLET_KEY_PREFIX + wa.local_account_id, institution=wa.name,
                                since=min(found.values()), syncs_transactions=True, last_transaction=last,
                                reasons=sorted(found), provider=WALLET_PROVIDER))
    return sorted(out, key=lambda d: (d.since, d.institution))


def record_wallet_feed_check(db: Session, now: datetime | None = None) -> list[LinkEvent]:
    """The scheduled check of the WalletFeed connection: same once / weekly / restored rules as a bank link.
    What it logs is kept on a sync_jobs row (provider walletfeed) written only when there is a note. Commits."""
    from app.services import wallet_feed

    now = now or _utcnow()
    down = {d.key: d for d in wallet_down_links(db, now)}
    configured = ({WALLET_KEY_PREFIX + wa.local_account_id for wa in wallet_feed.fed_accounts(db)}
                  if wallet_feed.active_state(db) is not None else set())
    events, notes = _decide(db, down, configured, now, WALLET_PROVIDER)
    if notes:
        db.add(SyncJob(provider=WALLET_PROVIDER, status="succeeded", trigger="scheduled", started_at=now,
                       finished_at=now, link_alerts=notes))
        db.commit()
    return events


# ── The weekly recap's warning ────────────────────────────────────────────────

def _filled_by_wallet_feed(db: Session) -> dict[str, tuple[date, date | None]]:
    """SimpleFIN banks (by key) whose accounts all moved to WalletFeed, with the days its data covers:
    the first day of the delivered history, and the last day (None while the feed is connected).

    Only once a history send has finished; until then the old outage is still a gap. A bank with another
    account that stays on SimpleFIN is not in here. A WalletFeed gap is reported by its own checks.
    """
    from app.models.wallet_feed import WalletFeedState, WalletTransaction
    from app.services import wallet_feed

    states = db.query(WalletFeedState).order_by(WalletFeedState.id).all()
    if not any(st.history_done for st in states):
        return {}
    connected = any(st.disconnected_at is None for st in states)
    heard = [st.last_event_at for st in states if st.last_event_at]
    until = None if connected or not heard else max(heard).date()
    configs = db.query(SimpleFinAccountConfig).all()
    out: dict[str, tuple[date, date | None]] = {}
    for wa in wallet_feed.fed_accounts(db):
        first = db.query(func.min(WalletTransaction.date)).filter(
            WalletTransaction.wallet_account_id == wa.id, WalletTransaction.deleted_at.is_(None)).scalar()
        if first is None:
            continue
        moved = {(e.get("account_name"), e.get("institution") or "") for e in (wa.simplefin_taken_over or [])}
        for name, institution in moved:
            key = _norm(institution.strip() or name or "")
            same_bank = [c for c in configs if _norm((c.institution or "").strip() or c.account_name) == key]
            if key and all((c.account_name, c.institution or "") in moved for c in same_bank):
                out[key] = (first, until)
    return out


def problems_in_week(db: Session, start: date, end: date, now: datetime | None = None) -> list[dict]:
    """Bank links that were down at some point from `start` to `end` (inclusive) or still are.

    From the DOWN/RESTORED record plus the links down right now (which may not have been logged yet).
    """
    now = now or _utcnow()
    episodes: dict[str, list[dict]] = {}
    for at, note in _notes(db, before=now, providers=(PROVIDER, WALLET_PROVIDER)):
        runs = episodes.setdefault(note["key"], [])
        open_run = runs[-1] if runs and runs[-1]["until"] is None else None
        if note.get("event") == "down":
            if open_run is None:
                runs.append({"institution": note.get("institution") or note["key"], "since": date.fromisoformat(note["since"]),
                             "until": None, "last_transaction": note.get("last_transaction"),
                             "syncs_transactions": bool(note.get("syncs_transactions"))})
            else:
                open_run["last_transaction"] = note.get("last_transaction") or open_run["last_transaction"]
        elif open_run is not None:
            open_run["until"] = at.date()
    for d in down_links(db, now) + wallet_down_links(db, now):
        runs = episodes.setdefault(d.key, [])
        current = {"institution": d.institution, "since": d.since, "until": None,
                   "last_transaction": d.last_transaction.isoformat() if d.last_transaction else None,
                   "syncs_transactions": d.syncs_transactions}
        if runs and runs[-1]["until"] is None:
            runs[-1].update({k: v for k, v in current.items() if k != "since"})
        else:
            runs.append(current)

    filled = _filled_by_wallet_feed(db)
    out = []
    for key, runs in episodes.items():
        for run in runs:
            if run["since"] > end or (run["until"] is not None and run["until"] < start):
                continue
            if key in filled:
                first, last = filled[key]
                if first <= max(run["since"], start) and (last is None or min(run["until"] or end, end) <= last):
                    continue  # WalletFeed has since delivered these days' purchases
            out.append(_problem(run, wallet=key.startswith(WALLET_KEY_PREFIX)))
    return sorted(out, key=lambda p: (p["since"], p["institution"]))


def _problem(run: dict, wallet: bool = False) -> dict:
    name, since, until = run["institution"], run["since"], run["until"]
    if wallet:
        if until is None:
            message = (f"Spending may be too low: purchases from {name} may be missing since {_day(since)}, "
                       f"because WalletFeed on the iPhone stopped sending them. Open WalletFeed on the iPhone.")
        else:
            message = (f"Spending may be too low: the feed from {name} was down from {_day(since)} to {_day(until)}, "
                       f"so its purchases from those days may be missing.")
    elif run["syncs_transactions"]:
        if until is None:
            message = (f"Spending is too low: purchases from {name} are missing since {_day(since)}, "
                       f"because its bank link needs a new sign-in at {PROVIDER_LABEL}.")
        else:
            message = (f"Spending may be too low: the link to {name} was down from {_day(since)} to {_day(until)}, "
                       f"so its purchases from those days may be missing.")
    elif until is None:
        message = f"Balances from {name} are out of date since {_day(since)}; its bank link needs a new sign-in at {PROVIDER_LABEL}."
    else:
        message = f"Balances from {name} were out of date from {_day(since)} to {_day(until)}."
    return {
        "institution": name,
        "since": since.isoformat(),
        "restored_on": until.isoformat() if until else None,
        "still_down": until is None,
        "last_transaction": run["last_transaction"],
        "affects_spending": run["syncs_transactions"],
        "kind": "card feed" if wallet else "bank link",
        "message": message,
    }
