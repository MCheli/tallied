"""Writes behind the platform admin routes (app/api/platform_admin.py).

Taking someone out (removing a membership, deactivating a user or a tenant) also revokes the access that
outlives a login: database roles, webhooks and forwarding addresses (services/access_revocation.py).
The revocation runs first; if a database role cannot be dropped, RevokeFailed is raised and the membership
or status is left as it was, so the admin sees the failure and can retry.
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tenant import Tenant, TenantMembership
from app.models.user import User
from app.services.access_revocation import Revoked, revoke_access


def update_user(db: Session, user: User, *, is_active: bool | None, is_admin: bool | None) -> tuple[dict, Revoked | None]:
    """Apply the changes; deactivating an active user revokes their access in every tenant."""
    revoked = revoke_access(db, user_id=user.id) if is_active is False and user.is_active else None
    changes = {}
    if is_active is not None:
        changes["is_active"] = is_active
        user.is_active = is_active
    if is_admin is not None:
        changes["is_admin"] = is_admin
        user.is_admin = is_admin
    db.commit()
    db.refresh(user)
    return changes, revoked


def update_tenant(db: Session, tenant: Tenant, *, display_name: str | None, is_active: bool | None) -> Revoked | None:
    """Apply the changes; deactivating an active tenant revokes everyone's access to it."""
    revoked = revoke_access(db, tenant_id=tenant.id) if is_active is False and tenant.is_active else None
    if display_name is not None:
        tenant.display_name = display_name
    if is_active is not None:
        tenant.is_active = is_active
    db.commit()
    db.refresh(tenant)
    return revoked


def find_membership(db: Session, user_id: int, tenant_id: int) -> TenantMembership | None:
    return db.execute(
        select(TenantMembership).where(
            TenantMembership.user_id == user_id,
            TenantMembership.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()


def remove_membership(db: Session, membership: TenantMembership) -> Revoked:
    """Revoke the user's access in the tenant, then remove the membership."""
    revoked = revoke_access(db, user_id=membership.user_id, tenant_id=membership.tenant_id)
    db.delete(membership)
    db.commit()
    return revoked
