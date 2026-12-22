import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Each worker type is its own Lambda with its own queues (PRD §5.4)
WorkerType = Literal["data", "documents", "images", "email"]


class PermanentJobError(Exception):
    """Raise from a handler when retrying cannot help (e.g. a corrupt input file)."""


class JobCancelledError(Exception):
    pass


@dataclass(frozen=True)
class JobContext:
    """What a handler knows about its run besides the payload."""

    job_id: uuid.UUID
    project_id: uuid.UUID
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


ColumnType = Literal["integer", "number", "boolean", "date", "text"]
# Path of a file in project storage, as returned by POST /v1/files
StorageKey = Annotated[str, Field(min_length=1, max_length=1024)]


class TableCheckPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_key: StorageKey
    required_columns: list[str] = Field(default_factory=list, max_length=500)
    column_types: dict[str, ColumnType] = Field(default_factory=dict, max_length=500)
    # Only the first max_errors problems are listed; error_count counts them all
    max_errors: int = Field(default=100, ge=1, le=1000)


class ProcessCsvPayload(TableCheckPayload):
    # Detected from the file when omitted
    delimiter: str | None = Field(default=None, min_length=1, max_length=1)


class ProcessExcelPayload(TableCheckPayload):
    # The first sheet when omitted
    sheet: str | None = Field(default=None, min_length=1, max_length=31)


class DetectMissingValuesPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_key: StorageKey
    # For .xlsx inputs; the first sheet when omitted
    sheet: str | None = Field(default=None, min_length=1, max_length=31)
    # Columns to check; all columns when omitted
    columns: list[str] | None = Field(default=None, min_length=1, max_length=500)
    clean: Literal["none", "drop_rows", "fill"] = "none"
    fill_value: str | None = Field(default=None, min_length=1, max_length=1000)
    max_rows_listed: int = Field(default=100, ge=0, le=1000)

    @model_validator(mode="after")
    def fill_needs_a_value(self) -> Self:
        if self.clean == "fill" and self.fill_value is None:
            raise ValueError("fill_value is required when clean is 'fill'")
        return self


class ExtractDocumentTextPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_key: StorageKey
    # 1-based and inclusive; the whole document when omitted
    first_page: int | None = Field(default=None, ge=1)
    last_page: int | None = Field(default=None, ge=1)
    # Keeps columns and spacing roughly as laid out on the page
    layout: bool = False

    @model_validator(mode="after")
    def pages_in_order(self) -> Self:
        if self.first_page and self.last_page and self.first_page > self.last_page:
            raise ValueError("first_page must not be after last_page")
        return self


class ExtractDocumentMetadataPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_key: StorageKey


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
        JobTypeSpec(
            name="process_csv",
            description="Reads a CSV file, profiles every column and checks optional required columns and column types.",
            worker_type="data",
            payload_model=ProcessCsvPayload,
            default_timeout_seconds=120,
            max_timeout_seconds=150,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="process_excel",
            description="Reads one sheet of an .xlsx workbook, profiles every column and checks optional required columns and column types.",
            worker_type="data",
            payload_model=ProcessExcelPayload,
            default_timeout_seconds=120,
            max_timeout_seconds=150,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="detect_missing_values",
            description="Reports missing values per column and row in a CSV or .xlsx file, optionally writing a cleaned CSV.",
            worker_type="data",
            payload_model=DetectMissingValuesPayload,
            default_timeout_seconds=120,
            max_timeout_seconds=150,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="extract_document_text",
            description="Extracts the text of a digital PDF page by page into a .txt file (scanned pages have no text; OCR is not included).",
            worker_type="documents",
            payload_model=ExtractDocumentTextPayload,
            default_timeout_seconds=120,
            max_timeout_seconds=270,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="extract_document_metadata",
            description="Reads a PDF's page count, version, title, author, dates, producer and page size.",
            worker_type="documents",
            payload_model=ExtractDocumentMetadataPayload,
            default_timeout_seconds=30,
            max_timeout_seconds=270,
            default_max_attempts=3,
            idempotent=True,
        ),
    )
}


def get_job_type(name: str) -> JobTypeSpec | None:
    return JOB_TYPES.get(name)
