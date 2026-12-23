import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from rapidq.db.base import Base


class RateLimitWindow(Base):
    """Job submissions per project per clock minute (fixed-window rate limit)."""

    __tablename__ = "rate_limit_windows"

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    window_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True
    )
    count: Mapped[int] = mapped_column(Integer)


class AuthRateLimitWindow(Base):
    """Attempts on public auth endpoints per hashed IP or email, per window."""

    __tablename__ = "auth_rate_limit_windows"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True
    )
    count: Mapped[int] = mapped_column(Integer)
