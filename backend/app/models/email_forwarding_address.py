"""Email forwarding address model — maps personal emails to users/tenants.

An address routes receipts only once it is verified: registering it issues a one-time code, and the
address becomes verified when an email sent from it arrives with that code in the subject
(services/email_forwarding_service.py). Only the code's hash is stored.
"""
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class EmailForwardingAddress(Base):
    __tablename__ = "email_forwarding_addresses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False)
    email: Mapped[str] = mapped_column(String, unique=True, nullable=False, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())
    # SHA-256 of the pending one-time code; null once verified (or when no code is outstanding)
    verification_code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verification_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # naive UTC
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # naive UTC
