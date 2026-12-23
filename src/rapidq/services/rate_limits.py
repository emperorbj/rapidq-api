import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from rapidq.core.errors import RateLimitError
from rapidq.models import AuthRateLimitWindow, Project, RateLimitWindow

WINDOW = timedelta(minutes=1)
WINDOW_RETENTION = timedelta(hours=1)


def count_submission(db: Session, project_id: uuid.UUID) -> None:
    """Counts one submission in the current minute; raises if the project is over its limit.

    Runs in the caller's transaction, so a rejected or failed submission is not counted.
    """
    now = datetime.now(UTC)
    window_start = now.replace(second=0, microsecond=0)
    # Upsert: one atomic statement, so concurrent requests can't both read the old count
    count = db.scalar(
        insert(RateLimitWindow)
        .values(project_id=project_id, window_start=window_start, count=1)
        .on_conflict_do_update(
            index_elements=[RateLimitWindow.project_id, RateLimitWindow.window_start],
            set_={"count": RateLimitWindow.count + 1},
        )
        .returning(RateLimitWindow.count)
    )
    limit = db.scalar(
        select(Project.submit_rate_per_minute).where(Project.id == project_id)
    )
    if count is not None and limit is not None and count > limit:
        db.rollback()
        retry_after = max(1, int((window_start + WINDOW - now).total_seconds()) + 1)
        raise RateLimitError(
            f"Rate limit of {limit} job submissions per minute exceeded",
            retry_after_seconds=retry_after,
        )


def delete_old_windows(db: Session) -> int:
    cutoff = datetime.now(UTC) - WINDOW_RETENTION
    deleted = 0
    for model in (RateLimitWindow, AuthRateLimitWindow):
        result = cast(
            CursorResult[Any],
            db.execute(delete(model).where(model.window_start < cutoff)),
        )
        deleted += result.rowcount
    db.commit()
    return deleted
