"""SimpleFIN Bridge provider.

SimpleFIN: a one-time setup token (base64 of a claim URL) is POSTed once to
obtain a permanent access URL with embedded basic-auth credentials. One
endpoint, GET {access_url}/accounts, returns every account with its balance
and recent transactions. The access URL is the credential and is stored
encrypted (services/crypto.py).
"""
from __future__ import annotations

import asyncio
import base64
import logging
import socket
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp.abc import AbstractResolver
from sqlalchemy.orm import Session

from app.models.simplefin_link import SimpleFinAccountConfig, SimpleFinLink
from app.services.crypto import decrypt_secret
from app.services.providers.base import (
    AccountSyncConfig,
    ProviderAccount,
    ProviderConnection,
    ProviderError,
    ProviderSnapshot,
    ProviderTransaction,
)

logger = logging.getLogger("tallied.providers.simplefin")

HISTORY_DAYS = 45
# The bridge answers HTTP 307 back to the same URL while it gathers the data and expects the client to ask that
# URL again ("Always follow HTTP redirects", beta-bridge.simplefin.org/info/developers). It took about three
# minutes in practice; each poll counts against its quota of about 24 requests a day.
POLL_INTERVAL_SECONDS = 15
POLL_MAX_SECONDS = 300
USER_AGENT = "Tallied/1.0"


def classify_kind(name: str, has_holdings: bool) -> str:
    """Best-effort account kind from a SimpleFIN account (it carries no type field).

    Used once, at connect time, to pre-fill the editable type on the account config.
    """
    if has_holdings:
        return "investment"
    n = (name or "").lower()
    if "401" in n or "ira" in n or "retirement" in n:
        return "retirement"
    if "mortgage" in n:
        return "mortgage"
    if "loan" in n:
        return "loan"
    if any(k in n for k in ("credit", "visa", "mastercard", "amex", "card")):
        return "credit_card"
    if "saving" in n or "money market" in n or "hysa" in n:
        return "savings"
    return "checking"


def _decimal(value) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def normalize(raw: dict) -> ProviderSnapshot:
    """Turn the /accounts payload into a ProviderSnapshot. Pure; unit-tested."""
    accounts: list[ProviderAccount] = []
    for acct in raw.get("accounts", []) or []:
        org = acct.get("org") or {}
        institution = org.get("name", "") if isinstance(org, dict) else ""
        balance_date = None
        if acct.get("balance-date"):
            try:
                balance_date = datetime.fromtimestamp(int(acct["balance-date"]), tz=timezone.utc).date()
            except (ValueError, TypeError, OSError):
                balance_date = None
        txns: list[ProviderTransaction] = []
        seen: set[str] = set()
        for t in acct.get("transactions", []) or []:
            tid = str(t.get("id", "") or "")
            posted = t.get("posted") or t.get("transacted_at")
            amount = _decimal(t.get("amount"))
            if not tid or tid in seen or not posted or amount is None:
                continue
            try:
                tdate = datetime.fromtimestamp(int(posted), tz=timezone.utc).date()
            except (ValueError, TypeError, OSError):
                continue
            seen.add(tid)
            txns.append(ProviderTransaction(
                id=tid,
                date=tdate,
                amount=amount,
                merchant=(t.get("payee") or t.get("description") or "").strip(),
                pending=bool(t.get("pending")),
            ))
        name = acct.get("name", "Unknown") or "Unknown"
        accounts.append(ProviderAccount(
            id=str(acct.get("id", "")),
            name=name,
            institution=institution,
            kind=classify_kind(name, bool(acct.get("holdings"))),
            balance=_decimal(acct.get("balance")),
            balance_date=balance_date,
            transactions=txns,
        ))
    warnings = [str(e) for e in (raw.get("errors") or [])]
    return ProviderSnapshot(accounts=accounts, warnings=warnings)


def _require_public_https(url: str, what: str) -> list:
    """Refuse a SimpleFIN URL that is not https to a public host (no localhost, LAN or Docker addresses).
    Returns the public addresses the host resolved to just now."""
    from app.services.webhook_service import resolve_public

    problem, addresses = resolve_public(url) if url.startswith("https://") else ("not https", [])
    if problem:
        raise ProviderError(f"The SimpleFIN {what} must be an https URL on a public host.", status_code=400)
    return addresses


class _PinnedResolver(AbstractResolver):
    """Hands aiohttp the addresses that were checked, so it never resolves the name again: a DNS answer
    that changes between the check and the connect (rebinding) cannot send the request to a private
    address. TLS still verifies the certificate against the original host name."""

    def __init__(self, host: str, addresses: list):
        self._host = host
        self._addresses = addresses

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict]:
        if host != self._host:
            raise OSError(f"SimpleFIN request went to an unchecked host {host!r}")
        return [
            {"hostname": host, "host": str(ip), "port": port,
             "family": socket.AF_INET6 if ip.version == 6 else socket.AF_INET,
             "proto": 0, "flags": socket.AI_NUMERICHOST}
            for ip in self._addresses
        ]

    async def close(self) -> None:
        return None


async def _pinned_session(url: str, what: str, timeout: aiohttp.ClientTimeout) -> aiohttp.ClientSession:
    """A ClientSession that may only connect to `url`'s host at the public addresses checked just now
    (the same check webhook delivery uses)."""
    addresses = await asyncio.to_thread(_require_public_https, url, what)
    connector = aiohttp.TCPConnector(resolver=_PinnedResolver(urlparse(url).hostname, addresses))
    return aiohttp.ClientSession(timeout=timeout, connector=connector)


class SimpleFinProvider:
    name = "simplefin"
    display_name = "SimpleFIN"

    # ── credential lifecycle ──────────────────────────────────────────────

    @staticmethod
    def decode_setup_token(setup_token: str) -> str:
        raw = setup_token.strip()
        try:
            claim_url = base64.b64decode(raw).decode().strip()
        except Exception:
            raise ProviderError("Setup token is not valid base64. Paste the entire token from SimpleFIN.", status_code=400)
        if not claim_url.startswith("https://"):
            raise ProviderError("Decoded setup token doesn't look like a claim URL.", status_code=400)
        _require_public_https(claim_url, "claim URL")
        return claim_url

    async def claim_setup_token(self, setup_token: str) -> str:
        """Exchange a single-use setup token for the permanent access URL."""
        claim_url = self.decode_setup_token(setup_token)
        timeout = aiohttp.ClientTimeout(total=30)
        async with await _pinned_session(claim_url, "claim URL", timeout) as s:
            # No redirects, and the body is never echoed: a crafted token must not turn this into a proxy
            # that fetches internal URLs and hands back what they say.
            async with s.post(claim_url, headers={"Content-Length": "0", "User-Agent": USER_AGENT},
                              allow_redirects=False) as r:
                body = (await r.text()).strip()
                if r.status != 200:
                    raise ProviderError(f"SimpleFIN rejected the setup token (HTTP {r.status}).", status_code=400)
                if not body.startswith("https://"):
                    raise ProviderError("SimpleFIN response wasn't an access URL; the token may already be used.", status_code=400)
                _require_public_https(body, "access URL")
                return body

    # ── data ──────────────────────────────────────────────────────────────

    @staticmethod
    def window(today: date) -> tuple[int, int]:
        """Start and end of the query, whole UTC days (end is midnight after today, exclusive), so every fetch on
        the same day asks the bridge the same question and a retry collects the answer it is preparing."""
        # HISTORY_DAYS whole days including today: the bridge warns when a query spans more than 45 days.
        start = datetime.combine(today - timedelta(days=HISTORY_DAYS - 1), time(), timezone.utc)
        end = datetime.combine(today + timedelta(days=1), time(), timezone.utc)
        return int(start.timestamp()), int(end.timestamp())

    async def fetch(self, credential: str) -> ProviderSnapshot:
        p = urlparse(credential)
        if not p.username or not p.password:
            raise ProviderError("Stored access URL is missing credentials. Reconnect SimpleFIN.", status_code=401)
        start, end = self.window(datetime.now(timezone.utc).date())
        url = f"{p.scheme}://{p.hostname}{p.path}/accounts?start-date={start}&end-date={end}&pending=1"
        auth = aiohttp.BasicAuth(p.username, p.password)
        timeout = aiohttp.ClientTimeout(total=120)
        waited = 0.0
        async with await _pinned_session(url, "access URL", timeout) as s:
            while True:
                async with s.get(url, auth=auth, headers={"User-Agent": USER_AGENT}, allow_redirects=False) as r:
                    if r.status in (401, 403):
                        raise ProviderError("SimpleFIN access URL was revoked. Re-claim a fresh setup token in Settings.", status_code=401)
                    if r.status >= 400:
                        raise ProviderError(f"SimpleFIN returned HTTP {r.status}", status_code=502)
                    if r.status == 200:
                        raw = await r.json()
                        break
                    # 307 with {"x-api-message": ["Response not ready yet."], "accounts": []} while the bridge
                    # gathers the data: ask the same URL again. Never follow anywhere else (the session is pinned
                    # to this host's checked addresses, and redirects stay off).
                    target = urljoin(url, r.headers.get("Location") or "")
                    same = urlparse(target)[:3] == urlparse(url)[:3]
                    retry_after = r.headers.get("Retry-After", "")
                    pause = float(retry_after) if retry_after.isdigit() else POLL_INTERVAL_SECONDS
                if r.status != 307 or not same or waited + pause > POLL_MAX_SECONDS:
                    raise ProviderError(f"SimpleFIN has not finished preparing the data (HTTP {r.status}); "
                                        "the next sync tries again", status_code=503)
                await asyncio.sleep(pause)
                waited += pause
        snapshot = normalize(raw)
        snapshot.window_start = datetime.fromtimestamp(start, tz=timezone.utc).date()
        return snapshot

    # ── stored connection ─────────────────────────────────────────────────

    def rebind(self, cfg: AccountSyncConfig, external_id: str) -> None:
        cfg.row.simplefin_account_id = external_id
        cfg.external_id = external_id

    def get_connection(self, db: Session) -> ProviderConnection | None:
        link = db.query(SimpleFinLink).first()
        if not link:
            return None
        configs = {
            c.simplefin_account_id: AccountSyncConfig(
                external_id=c.simplefin_account_id,
                account_name=c.account_name,
                institution=c.institution or "",
                account_type=c.account_type,
                sync_balances=bool(c.sync_balances),
                sync_transactions=bool(c.sync_transactions),
                local_account_id=c.local_account_id,
                row=c,
            )
            for c in db.query(SimpleFinAccountConfig).filter(SimpleFinAccountConfig.simplefin_link_id == link.id).all()
        }
        return ProviderConnection(credential=decrypt_secret(link.access_url), configs=configs, row=link)
