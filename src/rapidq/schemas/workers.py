from datetime import datetime

from pydantic import BaseModel


class LaneDepth(BaseModel):
    # Approximate counts from SQS, which can lag by about a minute
    waiting: int
    in_flight: int
    delayed: int


class QueueDepths(BaseModel):
    # Null when that queue could not be read
    high: LaneDepth | None
    standard: LaneDepth | None
    # Messages that failed delivery 3 times; normally 0
    dlq: LaneDepth | None


class WorkerTypeStatus(BaseModel):
    worker_type: str
    # Null until a worker of this type has handled its first message
    last_seen_at: datetime | None
    running_jobs: int
    invocations_last_hour: int
    # Count per runner outcome (completed, retrying, ...); "running" = not finished yet
    outcomes_last_hour: dict[str, int]
    # Null when the API has no SQS queue prefix configured
    queues: QueueDepths | None
