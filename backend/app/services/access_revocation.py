"""Revoke the access that outlives a login when a user leaves a tenant, or a user or tenant is deactivated.

API keys and sessions are checked against the user, the tenant and the membership on every request, so they
stop on their own. Three things are not:

- database credentials: a tld_* Postgres role logs in straight to the tenant schema, bypassing the app;
- webhook subscriptions: deliveries go to the URL whoever made them chose;
- email forwarding addresses: a verified address keeps routing receipts into the tenant.

revoke_access drops the roles first (each drop commits on its own, see db_credentials.revoke_credential),
then turns the webhooks and forwarding addresses off without committing, so the caller commits them together
with the membership or status change. A forwarding address also loses its verification, so it routes nothing
and can be registered again (and must be verified again) if the person comes back.
"""
import logging
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_credential import DbCredential
from app.models.email_forwarding_address import EmailForwardingAddress
from app.models.webhook import WebhookSubscription
from app.services.db_credentials import RevokeFailed, revoke_credential

logger = logging.getLogger("tallied.access_revocation")


@dataclass
class Revoked:
    db_roles: list[str] = field(default_factory=list)
    webhooks: int = 0
    forwarding_addresses: int = 0

    def as_dict(self) -> dict:
        return {
            "db_roles": self.db_roles,
            "webhooks": self.webhooks,
            "forwarding_addresses": self.forwarding_addresses,
        }


def _scoped(stmt, model, user_id: int | None, tenant_id: int | None):
    if user_id is not None:
        stmt = stmt.where(model.user_id == user_id)
    if tenant_id is not None:
        stmt = stmt.where(model.tenant_id == tenant_id)
    return stmt


def revoke_access(db: Session, *, user_id: int | None = None, tenant_id: int | None = None) -> Revoked:
    """Revoke the user's access (in one tenant, if given), or everyone's in the tenant (user_id None).

    Raises RevokeFailed if a Postgres role could not be dropped. Nothing else has been changed then, apart from
    roles already dropped (correctly marked inactive), so the caller should stop and let the admin retry.
    """
    if user_id is None and tenant_id is None:
        raise ValueError("revoke_access needs a user, a tenant or both")
    revoked = Revoked()

    credentials = db.execute(
        _scoped(select(DbCredential).where(DbCredential.is_active.is_(True)), DbCredential, user_id, tenant_id)
        .order_by(DbCredential.id)
    ).scalars().all()
    for credential in credentials:
        revoke_credential(db, credential)  # RevokeFailed propagates; the row stays active
        revoked.db_roles.append(credential.pg_username)

    webhooks = db.execute(
        _scoped(select(WebhookSubscription).where(WebhookSubscription.is_active.is_(True)),
                WebhookSubscription, user_id, tenant_id)
    ).scalars().all()
    for sub in webhooks:
        sub.is_active = False
    revoked.webhooks = len(webhooks)

    addresses = db.execute(
        _scoped(select(EmailForwardingAddress), EmailForwardingAddress, user_id, tenant_id).where(
            (EmailForwardingAddress.is_active.is_(True)) | (EmailForwardingAddress.verified_at.is_not(None))
        )
    ).scalars().all()
    for addr in addresses:
        addr.is_active = False
        addr.verified_at = None
        addr.verification_code_hash = None
        addr.verification_expires_at = None
    revoked.forwarding_addresses = len(addresses)

    logger.info("Revoked access for user=%s tenant=%s: %d db role(s), %d webhook(s), %d forwarding address(es)",
                user_id, tenant_id, len(revoked.db_roles), revoked.webhooks, revoked.forwarding_addresses)
    return revoked


__all__ = ["RevokeFailed", "Revoked", "revoke_access"]
