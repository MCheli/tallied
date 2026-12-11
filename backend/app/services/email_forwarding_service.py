"""Forwarding addresses: registration, one-time verification codes, and verification by inbound email.

Tallied has no outbound mail, so ownership of an address is proven the other way round: registering an
address issues a one-time code, and the address starts routing receipts only after an email sent *from*
that address (SMTP envelope sender, SPF/DKIM checked by the worker) arrives with the code in its subject.
Until then the row routes nothing (`resolve_forwarding_email` matches verified rows only).

Only an HMAC of the code is stored; the plain code is returned once, when it is issued.
"""
import hashlib
import hmac
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models.email_forwarding_address import EmailForwardingAddress

logger = logging.getLogger("tallied.email_forwarding")

CODE_TTL = timedelta(days=7)
CODE_PREFIX = "TALLIED"
# No 0/O/1/I: the code is read off a screen and typed into a subject line.
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_PATTERN = re.compile(rf"\b{CODE_PREFIX}-([{CODE_ALPHABET}]{{4}})-?([{CODE_ALPHABET}]{{4}})\b", re.IGNORECASE)


class AlreadyRegistered(Exception):
    """The address is verified for someone (this user or another)."""


class NotFound(Exception):
    pass


class AlreadyVerified(Exception):
    pass


def _now() -> datetime:
    """Naive UTC, matching the DateTime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _new_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{CODE_PREFIX}-{raw[:4]}-{raw[4:]}"


def _hash_code(code: str) -> str:
    normalized = code.upper().replace(f"{CODE_PREFIX}-", "").replace("-", "")
    return hmac.new(settings.secret_key.encode(), f"fwd-verify:{normalized}".encode(), hashlib.sha256).hexdigest()


def _issue_code(addr: EmailForwardingAddress) -> str:
    code = _new_code()
    addr.verification_code_hash = _hash_code(code)
    addr.verification_expires_at = _now() + CODE_TTL
    return code


def serialize(addr: EmailForwardingAddress, code: str | None = None) -> dict:
    out = {
        "id": addr.id,
        "email": addr.email,
        "is_active": addr.is_active,
        "status": "verified" if addr.verified_at else "pending",
        "verified_at": addr.verified_at.isoformat() if addr.verified_at else None,
        "verification_expires_at": addr.verification_expires_at.isoformat() if addr.verification_expires_at else None,
        "created_at": addr.created_at.isoformat() if addr.created_at else None,
    }
    if code is not None:
        out["verification_code"] = code  # shown once; only its hash is stored
    return out


def register_address(db: Session, user_id: int, tenant_id: int, email: str) -> tuple[EmailForwardingAddress, str]:
    """Register `email` for this user and tenant, pending verification. Returns the row and its one-time code.

    A verified row for the address (anyone's) blocks registration. An unverified row grants nothing, so it
    never blocks: this user's own pending row gets a fresh code, and someone else's pending row is replaced
    (otherwise anyone could squat an address they cannot verify).
    """
    email = email.lower().strip()
    existing = db.execute(select(EmailForwardingAddress).where(EmailForwardingAddress.email == email)).scalar_one_or_none()
    if existing is not None:
        if existing.verified_at is not None:
            raise AlreadyRegistered(email)
        if existing.user_id == user_id and existing.tenant_id == tenant_id:
            code = _issue_code(existing)
            db.commit()
            db.refresh(existing)
            return existing, code
        logger.info("Replacing an unverified forwarding address row %s with a new registration", existing.id)
        db.delete(existing)
        db.flush()

    addr = EmailForwardingAddress(user_id=user_id, tenant_id=tenant_id, email=email, is_active=True)
    code = _issue_code(addr)
    db.add(addr)
    db.commit()
    db.refresh(addr)
    return addr, code


def _owned(db: Session, addr_id: int, user_id: int, tenant_id: int) -> EmailForwardingAddress:
    addr = db.execute(
        select(EmailForwardingAddress).where(
            EmailForwardingAddress.id == addr_id,
            EmailForwardingAddress.user_id == user_id,
            EmailForwardingAddress.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()
    if addr is None:
        raise NotFound(addr_id)
    return addr


def reissue_code(db: Session, addr_id: int, user_id: int, tenant_id: int) -> tuple[EmailForwardingAddress, str]:
    """A new code for a pending address; the previous code stops working."""
    addr = _owned(db, addr_id, user_id, tenant_id)
    if addr.verified_at is not None:
        raise AlreadyVerified(addr_id)
    code = _issue_code(addr)
    db.commit()
    db.refresh(addr)
    return addr, code


def delete_address(db: Session, addr_id: int, user_id: int, tenant_id: int) -> None:
    addr = _owned(db, addr_id, user_id, tenant_id)
    db.delete(addr)
    db.commit()


def find_codes(subject: str) -> list[str]:
    return [f"{CODE_PREFIX}-{a.upper()}-{b.upper()}" for a, b in CODE_PATTERN.findall(subject or "")]


def verify_from_inbound(db: Session, forwarded_by: str, subject: str) -> EmailForwardingAddress | None:
    """Verify the pending row for the envelope sender if the subject carries its live code.

    Only the row whose email equals the sender can be verified, so one person cannot verify someone
    else's address with their own code. Returns the verified row, or None when nothing was verified.
    """
    codes = find_codes(subject)
    if not codes:
        return None
    addr = db.execute(
        select(EmailForwardingAddress).where(EmailForwardingAddress.email == forwarded_by.lower().strip())
    ).scalar_one_or_none()
    if addr is None or addr.verified_at is not None or not addr.verification_code_hash:
        return None
    if addr.verification_expires_at is None or addr.verification_expires_at <= _now():
        logger.info("Verification code for forwarding address %s has expired", addr.id)
        return None
    if not any(hmac.compare_digest(_hash_code(c), addr.verification_code_hash) for c in codes):
        logger.info("Wrong verification code for forwarding address %s", addr.id)
        return None
    addr.verified_at = _now()
    addr.verification_code_hash = None
    addr.verification_expires_at = None
    db.commit()
    logger.info("Forwarding address %s verified", addr.id)
    return addr
