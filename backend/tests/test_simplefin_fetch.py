"""SYNC-POLL-001: SimpleFIN's 307 'Response not ready yet' is collected by asking the same URL again."""
import asyncio
from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest

from app.services.providers import simplefin
from app.services.providers.base import ProviderError

CRED = "https://user:pass@bridge.example.com/simplefin"
NOT_READY = {"x-api-message": ["Response not ready yet."], "accounts": [], "errors": []}
READY = {"errors": [], "accounts": [{"id": "ACT-1", "name": "Everyday Checking", "org": {"name": "Springfield Savings"},
                                     "balance": "1234.56", "balance-date": 1767139200, "transactions": []}]}


class _Response:
    def __init__(self, status, payload, headers):
        self.status, self._payload, self.headers = status, payload, headers

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Bridge:
    """A fake bridge: answers the given (status, payload, headers) in turn and records every URL asked."""

    def __init__(self, answers):
        self.answers, self.urls, self.redirects = list(answers), [], []

    def get(self, url, **kw):
        self.urls.append(url)
        self.redirects.append(kw.get("allow_redirects"))
        status, payload, headers = self.answers.pop(0)
        return _Response(status, payload, {k: v.replace("{url}", url) for k, v in headers.items()})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _fetch(bridge, sleeps):
    async def fake_session(url, what, timeout):
        return bridge

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    with patch.object(simplefin, "_pinned_session", fake_session), patch.object(simplefin.asyncio, "sleep", fake_sleep):
        return asyncio.run(simplefin.SimpleFinProvider().fetch(CRED))


def test_not_ready_is_collected_by_asking_the_same_url_again():
    bridge = _Bridge([(307, NOT_READY, {"Location": "{url}"}), (307, NOT_READY, {"Location": "{url}"}), (200, READY, {})])
    sleeps = []
    snap = _fetch(bridge, sleeps)
    assert [a.name for a in snap.accounts] == ["Everyday Checking"]
    assert len(set(bridge.urls)) == 1 and len(bridge.urls) == 3        # one question, asked three times
    assert bridge.redirects == [False, False, False] and sleeps == [simplefin.POLL_INTERVAL_SECONDS] * 2


def test_retry_after_is_honoured_and_a_relative_location_counts_as_the_same_url():
    bridge = _Bridge([(307, NOT_READY, {"Location": "/simplefin/accounts?x=1", "Retry-After": "4"}), (200, READY, {})])
    sleeps = []
    _fetch(bridge, sleeps)                       # same host and path: asked again, the query is ours
    assert sleeps == [4.0] and len(set(bridge.urls)) == 1


@pytest.mark.parametrize("headers", [{"Location": "https://elsewhere.example.org/accounts"},
                                     {"Location": "http://bridge.example.com/simplefin/accounts"}])
def test_a_redirect_anywhere_else_is_never_followed(headers):
    bridge = _Bridge([(307, NOT_READY, headers)])
    with pytest.raises(ProviderError, match="not finished preparing"):
        _fetch(bridge, [])
    assert len(bridge.urls) == 1


def test_never_ready_fails_with_the_clear_message_after_the_bounded_wait():
    answers = [(307, NOT_READY, {"Location": "{url}"})] * 50
    bridge = _Bridge(answers)
    sleeps = []
    with pytest.raises(ProviderError, match="not finished preparing the data .HTTP 307.; the next sync tries again"):
        _fetch(bridge, sleeps)
    assert sum(sleeps) <= simplefin.POLL_MAX_SECONDS
    assert len(bridge.urls) == simplefin.POLL_MAX_SECONDS // simplefin.POLL_INTERVAL_SECONDS + 1


def test_the_window_is_whole_days_so_a_retry_the_same_day_is_the_same_query():
    start, end = simplefin.SimpleFinProvider.window(date(2026, 12, 31))
    assert datetime.fromtimestamp(start, timezone.utc) == datetime(2026, 11, 17, tzinfo=timezone.utc)
    assert datetime.fromtimestamp(end, timezone.utc) == datetime(2027, 1, 1, tzinfo=timezone.utc)   # exclusive: today is in
    assert (end - start) // 86400 == simplefin.HISTORY_DAYS   # never more than the bridge's recommended 45 days
