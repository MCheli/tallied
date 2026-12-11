"""Email forwarding addresses: register, verify by one-time code, remove. Writes live in email_forwarding_service."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import TenantContext, get_tenant_context
from app.models.email_forwarding_address import EmailForwardingAddress
from app.services import email_forwarding_service as svc

router = APIRouter(prefix="/email-forwarding", tags=["email-import"])


class AddEmailRequest(BaseModel):
    email: str


@router.get("")
def list_forwarding_emails(
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    """List this user's forwarding addresses with their verification status (pending or verified)."""
    addrs = db.execute(
        select(EmailForwardingAddress).where(
            EmailForwardingAddress.user_id == ctx.user_id,
            EmailForwardingAddress.tenant_id == ctx.tenant_id,
        ).order_by(EmailForwardingAddress.id)
    ).scalars().all()
    return [svc.serialize(a) for a in addrs]


@router.post("")
def add_forwarding_email(
    body: AddEmailRequest,
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    """Register an address, pending verification. The response carries the one-time code (shown once):
    send an email from that address to the receipt address with the code in the subject."""
    if not body.email.strip():
        raise HTTPException(status_code=422, detail="Email address is required")
    try:
        addr, code = svc.register_address(db, ctx.user_id, ctx.tenant_id, body.email)
    except svc.AlreadyRegistered:
        raise HTTPException(status_code=409, detail="Email address already registered")
    return svc.serialize(addr, code)


@router.post("/{addr_id}/code")
def new_verification_code(
    addr_id: int,
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    """Issue a new one-time code for a pending address; the previous code stops working."""
    try:
        addr, code = svc.reissue_code(db, addr_id, ctx.user_id, ctx.tenant_id)
    except svc.NotFound:
        raise HTTPException(status_code=404, detail="Email address not found")
    except svc.AlreadyVerified:
        raise HTTPException(status_code=409, detail="Email address is already verified")
    return svc.serialize(addr, code)


@router.delete("/{addr_id}")
def delete_forwarding_email(
    addr_id: int,
    ctx: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
):
    """Remove a forwarding email address."""
    try:
        svc.delete_address(db, addr_id, ctx.user_id, ctx.tenant_id)
    except svc.NotFound:
        raise HTTPException(status_code=404, detail="Email address not found")
    return {"status": "deleted"}
