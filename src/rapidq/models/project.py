import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from rapidq.db.base import Base

if TYPE_CHECKING:
    from rapidq.models.api_key import ApiKey


DEFAULT_SUBMIT_RATE_PER_MINUTE = 60
DEFAULT_MAX_CONCURRENT_JOBS = 5
# The Brevo free tier allows 300 a day for the whole account
DEFAULT_DAILY_EMAIL_LIMIT = 100


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("owner_id", "name"),
        CheckConstraint("submit_rate_per_minute > 0", name="submit_rate_positive"),
        CheckConstraint("max_concurrent_jobs > 0", name="max_concurrent_positive"),
        CheckConstraint(
            "daily_email_limit >= 0", name="daily_email_limit_not_negative"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(100))
    # Per-project limits (PRD FR-3); changed in the database for now, no endpoint
    submit_rate_per_minute: Mapped[int] = mapped_column(
        Integer,
        default=DEFAULT_SUBMIT_RATE_PER_MINUTE,
        server_default=str(DEFAULT_SUBMIT_RATE_PER_MINUTE),
    )
    max_concurrent_jobs: Mapped[int] = mapped_column(
        Integer,
        default=DEFAULT_MAX_CONCURRENT_JOBS,
        server_default=str(DEFAULT_MAX_CONCURRENT_JOBS),
    )
    daily_email_limit: Mapped[int] = mapped_column(
        Integer,
        default=DEFAULT_DAILY_EMAIL_LIMIT,
        server_default=str(DEFAULT_DAILY_EMAIL_LIMIT),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # passive_deletes: let the DB's ON DELETE CASCADE remove keys instead of the ORM
    api_keys: Mapped[list["ApiKey"]] = relationship(
        order_by="ApiKey.created_at", passive_deletes=True
    )
