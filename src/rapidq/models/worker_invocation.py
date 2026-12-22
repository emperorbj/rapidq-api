import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from rapidq.db.base import Base


class WorkerInvocation(Base):
    """One row per queue message a worker Lambda handled (PRD FR-16)."""

    __tablename__ = "worker_invocations"
    __table_args__ = (Index("ix_worker_invocations_started_at", "started_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    worker_type: Mapped[str] = mapped_column(String(32))
    function_name: Mapped[str | None] = mapped_column(String(128))
    function_version: Mapped[str | None] = mapped_column(String(32))
    request_id: Mapped[str] = mapped_column(String(128))
    # Kept when the job is deleted so worker history stays complete
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL")
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A runner Outcome value, or "error" when processing raised
    outcome: Mapped[str | None] = mapped_column(String(32))
