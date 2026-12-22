from datetime import datetime

from pydantic import BaseModel


class WorkerTypeStatus(BaseModel):
    worker_type: str
    # Null until a worker of this type has handled its first message
    last_seen_at: datetime | None
    running_jobs: int
    invocations_last_hour: int
    # Count per runner outcome (completed, retrying, ...); "running" = not finished yet
    outcomes_last_hour: dict[str, int]
