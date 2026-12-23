from datetime import datetime
from typing import Literal

from pydantic import BaseModel

MetricsWindow = Literal["1h", "24h", "7d"]


class JobTypeMetrics(BaseModel):
    type: str
    completed: int
    # Failed plus dead
    failed: int
    avg_run_seconds: float | None


class MetricsBucket(BaseModel):
    start: datetime
    completed: int
    failed: int


class ProjectMetrics(BaseModel):
    window: MetricsWindow
    since: datetime
    # Jobs created in the window
    submitted: int
    # Jobs that reached a final status in the window, per status
    finished: dict[str, int]
    # (failed + dead) / (completed + failed + dead); null when nothing finished
    failure_rate: float | None
    completed_per_minute: float
    # Time spent running, summed over all attempts and chunks of each completed job
    avg_run_seconds: float | None
    p95_run_seconds: float | None
    # Jobs waiting or running right now
    current: dict[str, int]
    by_type: list[JobTypeMetrics]
    timeline: list[MetricsBucket]
