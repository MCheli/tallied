"""WalletFeed (Apple Card from the iPhone) routes: the inbound webhook and the Settings tab.

`POST /wallet-feed/events` is called by the WalletFeed app on the owner's iPhone, not by a browser. It
carries no cookie: the tenant comes from the bearer token in `Authorization` (only its hash is stored),
and never from the URL. Answers:
  200  applied, a repeat, a test (livemode false) or an event type Tallied does not use
  400  not a version-2 WalletFeed event
  401  missing, wrong or revoked token, or a bad signature when a signing secret is set
  413  body over FINANCE_WALLET_FEED_MAX_BODY_KB
  429  over the per-connection rate limit (WalletFeed retries; history honours Retry-After)
  503  the data could not be saved (WalletFeed retries)
Never 410, which would switch the destination off for good. Nothing about the token is logged.
The logic is in services/wallet_feed.py.
"""
import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.demo import client_ip
from app.dependencies import TenantContext, get_tenant_context, get_tenant_db, require_permission
from app.middleware.rate_limit import RateLimiter, invalid_api_key_limiter
from app.models.tenant import Tenant
from app.services import wallet_feed
from app.services.tenant_service import tenant_session

logger = logging.getLogger("tallied.walletfeed")

router = APIRouter(prefix="/wallet-feed", tags=["wallet-feed"])

EVENTS_PATH = "/api/v1/wallet-feed/events"
feed_limiter = RateLimiter(requests_per_hour=settings.wallet_feed_rate_limit_per_hour)


def _answer(status: int, detail: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


async def _read_body(request: Request, limit: int) -> bytes | None:
    """The raw body, or None when it is larger than `limit` bytes."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/events", include_in_schema=True)
async def receive_event(request: Request, public_db: Session = Depends(get_db)):
    """One WalletFeed event (format version 2). Authenticated by `Authorization: Bearer <token>`."""
    ip = client_ip(request)
    feed = wallet_feed.resolve_feed(public_db, request.headers.get("authorization"))
    if feed is None:
        try:
            invalid_api_key_limiter.check(f"walletfeed:{ip}")
        except HTTPException:
            return _answer(429, "Too many failed attempts.", {"Retry-After": "600"})
        logger.warning("WalletFeed event refused: missing, wrong or revoked token (from %s)", ip)
        return _answer(401, "Authorization is missing or not valid. Copy it again from Tallied's Apple Card settings.")
    try:
        feed_limiter.check(f"walletfeed-feed:{feed.id}")
    except HTTPException:
        return _answer(429, "Too many events; WalletFeed will send them again.", {"Retry-After": "60"})

    raw = await _read_body(request, settings.wallet_feed_max_body_kb * 1024)
    if raw is None:
        return _answer(413, "The event is too large.")
    if not wallet_feed.signature_ok(feed, request.headers, raw, time.time()):
        logger.warning("WalletFeed event refused: bad or missing signature (feed %d)", feed.id)
        return _answer(401, "The signature does not match the signing secret saved in Tallied.")
    try:
        envelope = wallet_feed.parse_envelope(raw)
    except wallet_feed.EventRejected as e:
        logger.warning("WalletFeed event refused: %s (feed %d)", e, feed.id)
        return _answer(400, "Not a WalletFeed event in webhook format version 2.")
    header_id = request.headers.get("webhook-id")
    if header_id and header_id != envelope["id"]:
        return _answer(400, "webhook-id does not match the body's id.")

    tenant = public_db.get(Tenant, feed.tenant_id)
    if tenant is None or not tenant.is_active:
        return _answer(401, "This connection's household is not active.")
    schema = tenant.schema_name
    try:
        with tenant_session(schema) as db:
            try:
                outcome = wallet_feed.process_event(db, envelope)
            except Exception:
                db.rollback()
                raise
    except Exception:
        logger.exception("WalletFeed event %s (%s) could not be saved for %s", envelope.get("id"), envelope.get("type"), schema)
        return _answer(503, "Tallied could not save the event; WalletFeed will send it again.", {"Retry-After": "60"})
    logger.info("WalletFeed %s %s: %s", envelope.get("type"), envelope.get("id"), outcome)
    return {"status": outcome}


# ── Settings (cookie session or API key, tenant-scoped) ──────────────────────

class SigningSecret(BaseModel):
    secret: str | None = None


class HandlingUpdate(BaseModel):
    handling: str
    local_account_id: str | None = None


@router.get("/status")
def feed_status(db: Session = Depends(get_tenant_db), ctx: TenantContext = Depends(get_tenant_context)):
    return wallet_feed.status(db, ctx.tenant_id)


@router.post("/connect")
def feed_connect(db: Session = Depends(get_tenant_db), ctx: TenantContext = Depends(require_permission("write"))):
    """Create the connection. The Authorization value is in this response only."""
    try:
        _feed, token = wallet_feed.connect(db, ctx.tenant_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    db.commit()
    return {**wallet_feed.status(db, ctx.tenant_id), "authorization": f"Bearer {token}"}


@router.post("/key")
def feed_replace_key(db: Session = Depends(get_tenant_db), ctx: TenantContext = Depends(require_permission("write"))):
    """A new Authorization value; the old one stops working now."""
    try:
        token = wallet_feed.replace_key(db, ctx.tenant_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    db.commit()
    return {**wallet_feed.status(db, ctx.tenant_id), "authorization": f"Bearer {token}"}


@router.put("/signing-secret")
def feed_signing_secret(body: SigningSecret, db: Session = Depends(get_tenant_db),
                        ctx: TenantContext = Depends(require_permission("write"))):
    try:
        wallet_feed.set_signing_secret(db, ctx.tenant_id, body.secret)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()
    return wallet_feed.status(db, ctx.tenant_id)


@router.put("/accounts/{wallet_account_id}")
def feed_account_handling(wallet_account_id: str, body: HandlingUpdate, db: Session = Depends(get_tenant_db),
                          ctx: TenantContext = Depends(require_permission("write"))):
    try:
        wallet_feed.set_handling(db, wallet_account_id, body.handling, body.local_account_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()
    return wallet_feed.status(db, ctx.tenant_id)


@router.delete("")
def feed_disconnect(db: Session = Depends(get_tenant_db), ctx: TenantContext = Depends(require_permission("write"))):
    try:
        wallet_feed.disconnect(db, ctx.tenant_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    db.commit()
    return wallet_feed.status(db, ctx.tenant_id)
