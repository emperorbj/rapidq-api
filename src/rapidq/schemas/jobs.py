import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from rapidq.handlers.catalog import JOB_TYPES, get_job_type
from rapidq.models import JobPriority, JobStatus

MAX_PAYLOAD_BYTES = 256 * 1024
MAX_SCHEDULE_AHEAD = timedelta(days=30)


def _contains_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_contains_nul(k) or _contains_nul(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_contains_nul(item) for item in value)
    return False


def _format_payload_errors(exc: ValidationError) -> str:
    return "; ".join(
        f"payload.{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
        for err in exc.errors()
    )


class JobCreate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "type": "echo",
                    "payload": {"message": "hello rapidq", "sleep_seconds": 1},
                    "priority": "normal",
                }
            ]
        }
    )

    type: str = Field(min_length=1, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: JobPriority = JobPriority.NORMAL
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    timeout_seconds: int | None = Field(default=None, ge=1)
    run_at: AwareDatetime | None = Field(
        default=None,
        description="Earliest time to run the job (ISO 8601 with a timezone). A past time runs it now.",
    )

    @model_validator(mode="after")
    def validate_against_catalog(self) -> Self:
        spec = get_job_type(self.type)
        if spec is None:
            supported = ", ".join(sorted(JOB_TYPES))
            raise ValueError(f"Unknown job type '{self.type}'. Supported: {supported}")
        # Size check runs first so oversized payloads are rejected before deeper parsing
        if len(json.dumps(self.payload).encode()) > MAX_PAYLOAD_BYTES:
            raise ValueError(f"Payload exceeds {MAX_PAYLOAD_BYTES // 1024} KB")
        # Postgres JSONB cannot store U+0000, so it would fail later as a 500
        if _contains_nul(self.payload):
            raise ValueError("Payload must not contain NUL (\\u0000) characters")
        try:
            validated = spec.payload_model.model_validate(self.payload)
        except ValidationError as exc:
            raise ValueError(_format_payload_errors(exc)) from None
        if self.timeout_seconds and self.timeout_seconds > spec.max_timeout_seconds:
            raise ValueError(
                f"timeout_seconds for '{spec.name}' must be at most {spec.max_timeout_seconds}"
            )
        if self.run_at and self.run_at - datetime.now(UTC) > MAX_SCHEDULE_AHEAD:
            raise ValueError(f"run_at must be within {MAX_SCHEDULE_AHEAD.days} days")
        self.payload = validated.model_dump(mode="json")
        return self


class JobAttemptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    attempt_no: int
    worker_id: str | None
    started_at: datetime
    finished_at: datetime | None
    error: str | None


class JobSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    type: str
    priority: JobPriority
    status: JobStatus
    attempts: int
    max_attempts: int
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None


class JobResponse(JobSummaryResponse):
    payload: dict[str, Any]
    result: dict[str, Any] | None
    checkpoint: dict[str, Any] | None
    timeout_seconds: int
    enqueued_at: datetime | None
    # When the job is due: its requested start time or its next retry
    run_at: datetime | None
    cancel_requested_at: datetime | None
    attempt_history: list[JobAttemptResponse]


class JobPage(BaseModel):
    items: list[JobSummaryResponse]
    # Pass back as ?cursor= to get the next page; null means this is the last page
    next_cursor: str | None
