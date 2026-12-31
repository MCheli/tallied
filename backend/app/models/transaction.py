from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Numeric, String, Text, false, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        Index("ix_transaction_date", "date"),
        Index("ix_transaction_category_date", "category", "date"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    account_id: Mapped[str | None] = mapped_column(String, ForeignKey("accounts.id"))
    date: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(19, 4))
    merchant: Mapped[str | None] = mapped_column(String)
    category: Mapped[str | None] = mapped_column(String)
    category_group: Mapped[str | None] = mapped_column(String)
    # Who set the category: "rule:<source>", "email", "manual", or the provider's name.
    category_source: Mapped[str | None] = mapped_column(String)
    is_recurring: Mapped[bool] = mapped_column(Boolean, default=False)
    # The provider sent this row as pending the last time it was seen. A pending row the provider stops
    # sending never posted under this id (services/released_holds.py).
    pending: Mapped[bool | None] = mapped_column(Boolean, default=False, server_default=false())
    notes: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now()
    )

    account = relationship("Account", back_populates="transactions")
