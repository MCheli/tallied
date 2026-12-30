"""SYNC-WARN-002: a dropped bank link is logged for the phone alert and shown in the weekly recap.

Each scenario drives the real scheduled path (sync_all_tenants → sync_tenant → _finalize_job →
report_bank_links) on SQLite, with only SimpleFIN's HTTP fetch and the clock replaced.
"""
import asyncio
import logging
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.models.account import Account
from app.models.simplefin_link import SimpleFinAccountConfig, SimpleFinLink
from app.models.sync_job import SyncJob
from app.services import bank_link_health, sync_scheduler
from app.services.providers.base import ProviderAccount, ProviderError, ProviderSnapshot, ProviderTransaction
from app.services.providers.simplefin import SimpleFinProvider
from app.services.recap_email import render
from app.services.weekly_recap import weekly_recap

SCHEMA = "tenant_test0001"
CARD_WARNING = "Connection to Example Card (Updated Monthly)  may need attention. Auth required"
# Ten days ago at 06:00 UTC, so the recap's own "today" (used by the API) sees the same history.
T0 = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=10)).replace(hour=6, minute=0, second=0, microsecond=0)
H = timedelta(hours=1)


class Bridge:
    """What SimpleFIN answers: the card, a checking account and a monthly mortgage."""

    def __init__(self):
        self.warnings: list[str] = []
        self.fail = False
        self.card_balance_date: date | None = None  # None: today's date (a live link)
        self.now = T0
        self._n = 0

    def snapshot(self) -> ProviderSnapshot:
        if self.fail:
            raise ProviderError("SimpleFIN returned HTTP 503")
        today = self.now.date()
        self._n += 1
        card_date = self.card_balance_date or today
        txns = [] if self.card_balance_date else [
            ProviderTransaction(id=f"C{self._n}", date=today, amount=Decimal("-12.34"), merchant="Coffee")]
        return ProviderSnapshot(warnings=list(self.warnings), accounts=[
            ProviderAccount(id="CARD", name="Everyday Card", institution="Example Card", kind="credit_card",
                            balance=Decimal("-500"), balance_date=card_date, transactions=txns),
            ProviderAccount(id="CHK", name="Checking", institution="Example Bank", kind="checking",
                            balance=Decimal("2000"), balance_date=today),
            ProviderAccount(id="MTG", name="Home Mortgage", institution="Example Mortgage", kind="mortgage",
                            balance=Decimal("-380000"), balance_date=T0.date() - timedelta(days=20)),
        ])


@pytest.fixture
def bridge(db_session):
    link = SimpleFinLink(access_url="https://user:pass@bridge.example.com/simplefin")
    db_session.add(link)
    db_session.flush()
    for ext, name, inst, kind, txns in (("CARD", "Everyday Card", "Example Card", "credit_card", True),
                                        ("CHK", "Checking", "Example Bank", "checking", False),
                                        ("MTG", "Home Mortgage", "Example Mortgage", "mortgage", False)):
        db_session.add(SimpleFinAccountConfig(simplefin_link_id=link.id, simplefin_account_id=ext, account_name=name,
                                              institution=inst, account_type=kind, sync_balances=True,
                                              sync_transactions=txns))
    db_session.commit()

    b = Bridge()

    @contextmanager
    def fake_tenant_session(schema):
        assert schema == SCHEMA
        yield db_session

    async def fake_fetch(self, credential):
        return b.snapshot()

    with patch.object(sync_scheduler, "tenant_session", fake_tenant_session), \
         patch.object(sync_scheduler, "_get_tenant_schemas", lambda: [SCHEMA]), \
         patch.object(sync_scheduler, "refresh_company_stock", lambda schema: None), \
         patch.object(sync_scheduler, "ALL_PROVIDERS", ["simplefin"]), \
         patch.object(SimpleFinProvider, "fetch", fake_fetch):
        yield b


def sync_at(bridge, caplog, at: datetime) -> list[logging.LogRecord]:
    """One scheduled sync finishing at `at`; returns the BANK LINK lines it logged."""
    bridge.now = at
    caplog.clear()
    with patch.object(sync_scheduler, "_utcnow", lambda: at), caplog.at_level(logging.INFO, logger="tallied.sync"):
        asyncio.run(sync_scheduler.sync_all_tenants())
    return [r for r in caplog.records if r.getMessage().startswith("BANK LINK")]


def lines(records) -> list[str]:
    return [r.getMessage() for r in records]


def test_first_report_after_two_warned_syncs_twelve_hours_apart(bridge, caplog, db_session):
    assert sync_at(bridge, caplog, T0) == []
    bridge.warnings = [CARD_WARNING]
    assert sync_at(bridge, caplog, T0 + 12 * H) == []  # one warning may be transient
    bridge.card_balance_date = (T0 + 12 * H).date()  # the card froze with it
    out = sync_at(bridge, caplog, T0 + 24 * H)
    since = (T0 + 12 * H).date().isoformat()
    assert lines(out) == [f"BANK LINK DOWN: Example Card since {since}: purchases after {since} are missing "
                          "until it is signed in again at SimpleFIN"]
    assert out[0].levelno == logging.WARNING
    assert "$" not in out[0].getMessage() and "CARD" not in out[0].getMessage()  # name and dates only
    note = db_session.query(SyncJob).order_by(SyncJob.id.desc()).first().link_alerts
    assert note[0]["key"] == "example card" and note[0]["event"] == "down"


def test_a_restart_does_not_repeat_the_line_and_it_repeats_weekly(bridge, caplog):
    bridge.warnings = [CARD_WARNING]
    sync_at(bridge, caplog, T0)
    assert len(sync_at(bridge, caplog, T0 + 12 * H)) == 1
    assert sync_at(bridge, caplog, T0 + 12 * H + timedelta(minutes=4)) == []  # scheduler restart
    assert sync_at(bridge, caplog, T0 + 12 * H + timedelta(minutes=9)) == []  # and again
    logged = [lines(sync_at(bridge, caplog, T0 + 12 * H * k)) for k in range(2, 17)]
    # Day 7 after the first line (k=15) is the next one; everything before stays quiet.
    assert [i for i, x in enumerate(logged, start=2) if x] == [15]
    assert logged[13][0].startswith("BANK LINK DOWN: Example Card since ")


def test_recovery_is_logged_once(bridge, caplog):
    bridge.warnings = [CARD_WARNING]
    sync_at(bridge, caplog, T0)
    sync_at(bridge, caplog, T0 + 12 * H)
    bridge.warnings = []
    out = sync_at(bridge, caplog, T0 + 24 * H)
    assert lines(out) == ["BANK LINK RESTORED: Example Card"] and out[0].levelno == logging.INFO
    assert sync_at(bridge, caplog, T0 + 36 * H) == []


def test_a_transient_warning_or_restart_syncs_minutes_apart_are_not_reported(bridge, caplog):
    bridge.warnings = [CARD_WARNING]
    assert sync_at(bridge, caplog, T0) == []
    assert sync_at(bridge, caplog, T0 + timedelta(minutes=5)) == []  # two warned syncs, minutes apart
    bridge.warnings = []
    assert sync_at(bridge, caplog, T0 + 12 * H) == []
    bridge.warnings = [CARD_WARNING]
    assert sync_at(bridge, caplog, T0 + 24 * H) == []  # a new run starts over


def test_failed_syncs_in_between_do_not_break_the_run(bridge, caplog):
    bridge.warnings = [CARD_WARNING]
    sync_at(bridge, caplog, T0)
    bridge.fail = True
    assert sync_at(bridge, caplog, T0 + 6 * H) == []
    bridge.fail = False
    assert lines(sync_at(bridge, caplog, T0 + 12 * H))[0].startswith(f"BANK LINK DOWN: Example Card since {T0.date()}")


def test_a_bank_switched_off_in_settings_never_nags(bridge, caplog, db_session):
    for cfg in db_session.query(SimpleFinAccountConfig).filter_by(simplefin_account_id="CARD"):
        cfg.sync_balances = cfg.sync_transactions = False
    db_session.commit()
    bridge.warnings = [CARD_WARNING]
    for k in range(6):
        assert sync_at(bridge, caplog, T0 + 12 * H * k) == []


def test_a_frozen_balance_date_while_syncs_succeed_is_reported(bridge, caplog):
    """The card's balance date froze with no warning at all; the mortgage updates monthly and is not flagged."""
    found = [lines(sync_at(bridge, caplog, T0))]  # live: one purchase on T0
    bridge.card_balance_date = T0.date()
    found += [lines(sync_at(bridge, caplog, T0 + 12 * H * k)) for k in range(1, 10)]
    first = next(i for i, x in enumerate(found) if x)
    assert (T0 + 12 * H * first).date() - T0.date() == timedelta(days=4)  # more than 3 days old
    assert found[first] == [f"BANK LINK DOWN: Example Card since {T0.date()}: purchases after {T0.date()} are missing "
                            "until it is signed in again at SimpleFIN"]
    assert all(not x for x in found[first + 1:])


def test_all_syncs_failing_for_two_days_is_reported_for_every_bank(bridge, caplog):
    sync_at(bridge, caplog, T0)
    bridge.fail = True
    out = [lines(sync_at(bridge, caplog, T0 + 12 * H * k)) for k in range(1, 7)]
    assert out[:5] == [[]] * 5  # failing since 12h; up to 60h that is not more than two days
    assert out[5][0].startswith(f"BANK LINK DOWN: every bank through SimpleFIN since {(T0 + 12 * H).date()}")
    bridge.fail = False
    assert lines(sync_at(bridge, caplog, T0 + 96 * H)) == ["BANK LINK RESTORED: every bank through SimpleFIN"]


def test_the_recap_says_the_total_is_too_low_in_json_page_and_email(bridge, caplog, client, db_session):
    bridge.warnings = [CARD_WARNING]
    sync_at(bridge, caplog, T0)
    sync_at(bridge, caplog, T0 + 12 * H)
    now = T0 + 13 * H
    r = weekly_recap(db_session, now.date(), T0.date(), now=now)
    assert r["spending_complete"] is False
    [p] = r["link_problems"]
    assert p["institution"] == "Example Card" and p["still_down"] and p["since"] == T0.date().isoformat()
    assert p["message"].startswith("Spending is too low: purchases from Example Card are missing since ")
    assert r["headline"].startswith("Spending is incomplete: Tallied counts $")
    assert "You spent" not in r["headline"] and "average" not in r["headline"]

    mail = render(r, "https://money.example.com")
    assert "spent at least" in mail["subject"]
    assert "A bank or card feed is down" in mail["html"] and "purchases from Example Card are missing since" in mail["html"]
    assert mail["html"].index("A bank or card feed is down") < mail["html"].index(r["headline"].split(":")[0])  # near the top
    text_lines = mail["text"].splitlines()
    assert text_lines[2] == "A BANK LINK IS DOWN" and text_lines[3] == p["message"]

    # The API (today, live) shows it too, for the week it happened in.
    body = client.get("/api/v1/recap/weekly", params={"week_start": T0.date().isoformat()}).json()
    assert body["spending_complete"] is False and body["link_problems"][0]["institution"] == "Example Card"
    email = client.get("/api/v1/recap/weekly/email", params={"week_start": T0.date().isoformat()}).json()
    assert "purchases from Example Card are missing since" in email["text"]

    # Recovered: an earlier week still warns (maybe), a week after the recovery does not.
    bridge.warnings = []
    sync_at(bridge, caplog, T0 + 24 * H)
    later = T0 + 9 * 24 * H
    past = weekly_recap(db_session, later.date(), T0.date(), now=later)
    assert past["link_problems"][0]["still_down"] is False and past["link_problems"][0]["message"].startswith("Spending may be too low")
    assert weekly_recap(db_session, later.date(), (T0 + 8 * 24 * H).date(), now=later)["link_problems"] == []


def test_a_healthy_week_keeps_the_ordinary_headline(bridge, caplog, db_session):
    sync_at(bridge, caplog, T0)
    sync_at(bridge, caplog, T0 + 12 * H)
    r = weekly_recap(db_session, (T0 + 13 * H).date(), T0.date(), now=T0 + 13 * H)
    assert r["link_problems"] == [] and r["spending_complete"] is True
    assert "incomplete" not in r["headline"]
    assert "A bank or card feed is down" not in render(r, "https://x")["html"]


def test_the_reconnect_note_is_not_a_warning_about_the_bank():
    assert not bank_link_health._names_bank([f"Example Card{bank_link_health.RECONNECTED_SUFFIX}"], "example card")
    assert bank_link_health._names_bank([CARD_WARNING], "example card")
