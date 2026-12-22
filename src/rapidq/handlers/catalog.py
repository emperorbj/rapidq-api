import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

WorkerType = Literal["data"]


class PermanentJobError(Exception):
    """Raise from a handler when retrying cannot help (e.g. a corrupt input file)."""


class JobCancelledError(Exception):
    pass


@dataclass(frozen=True)
class JobContext:
    """What a handler knows about its run besides the payload."""

    job_id: uuid.UUID
    attempt: int
    is_cancel_requested: Callable[[], bool]
    # Progress saved by this job's previous run, or None on its first run
    checkpoint: dict[str, Any] | None
    # time.monotonic() value at which this run's time budget ends
    deadline: float

    def raise_if_cancelled(self) -> None:
        # Each call is a database query, so call it between units of work, not in tight loops
        if self.is_cancel_requested():
            raise JobCancelledError("Job was cancelled while running")

    def remaining_seconds(self) -> float:
        return self.deadline - time.monotonic()


@dataclass(frozen=True)
class Continuation:
    """Return from a handler to save progress and resume in a fresh invocation."""

    checkpoint: dict[str, Any]


class EchoPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=1000)
    sleep_seconds: float = Field(default=0, ge=0, le=60)
    # Each step sleeps sleep_seconds; long runs are split into chunks between steps
    steps: int = Field(default=1, ge=1, le=100)
    # Lets you exercise the failure path end to end
    fail: bool = False


@dataclass(frozen=True)
class JobTypeSpec:
    name: str
    description: str
    worker_type: WorkerType
    payload_model: type[BaseModel]
    default_timeout_seconds: int
    # Must stay below the worker Lambda's function timeout (PRD FR-14)
    max_timeout_seconds: int
    default_max_attempts: int
    idempotent: bool


JOB_TYPES: dict[str, JobTypeSpec] = {
    spec.name: spec
    for spec in (
        JobTypeSpec(
            name="echo",
            description="Diagnostic job: waits sleep_seconds per step for `steps` steps, then returns the message (or fails if fail=true).",
            worker_type="data",
            payload_model=EchoPayload,
            default_timeout_seconds=30,
            max_timeout_seconds=120,
            default_max_attempts=3,
            idempotent=True,
        ),
    )
}


def get_job_type(name: str) -> JobTypeSpec | None:
    return JOB_TYPES.get(name)
