import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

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
    # For handlers that record progress as they go (email); commit what you write
    db: Session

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


# --- report generation -------------------------------------------------------

MAX_TABLE_ROWS = 5000
CellValue = str | int | float | bool | None
ShortText = Annotated[str, Field(min_length=1, max_length=300)]


def _check_row_widths(columns: list[str], rows: list[list[CellValue]]) -> None:
    for number, row in enumerate(rows, start=1):
        if len(row) != len(columns):
            raise ValueError(
                f"row {number} has {len(row)} values but there are {len(columns)} columns"
            )


class HeadingBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["heading"]
    text: ShortText
    level: int = Field(default=1, ge=1, le=3)


class ParagraphBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["paragraph"]
    text: str = Field(min_length=1, max_length=20000)


class TableBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["table"]
    columns: list[ShortText] = Field(min_length=1, max_length=30)
    rows: list[list[CellValue]] = Field(max_length=MAX_TABLE_ROWS)

    @model_validator(mode="after")
    def rows_match_columns(self) -> Self:
        _check_row_widths(self.columns, self.rows)
        return self


class KeyValue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: ShortText
    value: str = Field(max_length=2000)


class KeyValuesBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["key_values"]
    items: list[KeyValue] = Field(min_length=1, max_length=100)


ReportBlock = Annotated[
    HeadingBlock | ParagraphBlock | TableBlock | KeyValuesBlock,
    Field(discriminator="type"),
]


class GeneratePdfReportPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: ShortText
    subtitle: str | None = Field(default=None, max_length=300)
    author: str | None = Field(default=None, max_length=200)
    blocks: list[ReportBlock] = Field(min_length=1, max_length=1000)
    page_size: Literal["A4", "letter"] = "A4"
    orientation: Literal["portrait", "landscape"] = "portrait"


class Party(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ShortText
    address_lines: list[Annotated[str, Field(max_length=200)]] = Field(
        default_factory=list, max_length=6
    )
    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=50)
    tax_id: str | None = Field(default=None, max_length=50)


class LineItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, max_length=500)
    quantity: Decimal = Field(gt=0, max_digits=12, decimal_places=3)
    unit_price: Decimal = Field(ge=0, max_digits=14, decimal_places=4)
    tax_rate_percent: Decimal = Field(
        default=Decimal(0), ge=0, le=100, decimal_places=3
    )


class BillingPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    number: str = Field(min_length=1, max_length=64)
    issue_date: date
    # ISO 4217 code such as EUR or GHS; codes avoid symbols the built-in PDF fonts lack
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    seller: Party
    buyer: Party
    items: list[LineItem] = Field(min_length=1, max_length=200)
    notes: str | None = Field(default=None, max_length=2000)


class GenerateInvoicePayload(BillingPayload):
    due_date: date | None = None
    payment_details: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def due_after_issue(self) -> Self:
        if self.due_date and self.due_date < self.issue_date:
            raise ValueError("due_date must not be before issue_date")
        return self


class GenerateReceiptPayload(BillingPayload):
    paid_at: datetime | date
    payment_method: str = Field(min_length=1, max_length=100)


class ExcelChart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["bar", "line"]
    title: str | None = Field(default=None, max_length=200)
    category_column: ShortText
    value_columns: list[ShortText] = Field(min_length=1, max_length=5)


class ExcelSheet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Excel's own limits: 31 characters, none of []:*?/\
    name: str = Field(min_length=1, max_length=31, pattern=r"^[^\[\]:*?/\\]+$")
    columns: list[ShortText] = Field(min_length=1, max_length=100)
    rows: list[list[CellValue]] = Field(max_length=MAX_TABLE_ROWS)
    # Columns that get a SUM formula in a totals row
    totals: list[ShortText] = Field(default_factory=list)
    chart: ExcelChart | None = None

    @model_validator(mode="after")
    def references_are_valid(self) -> Self:
        _check_row_widths(self.columns, self.rows)
        referenced = list(self.totals)
        if self.chart:
            referenced += [self.chart.category_column, *self.chart.value_columns]
        unknown = [name for name in referenced if name not in self.columns]
        if unknown:
            raise ValueError(f"unknown columns referenced: {unknown}")
        return self


class GenerateExcelReportPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=200)
    sheets: list[ExcelSheet] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def sheet_names_unique(self) -> Self:
        names = [sheet.name.lower() for sheet in self.sheets]
        if len(set(names)) != len(names):
            raise ValueError("sheet names must be unique")
        return self


class GenerateCsvReportPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    columns: list[ShortText] = Field(min_length=1, max_length=100)
    rows: list[list[CellValue]] = Field(max_length=MAX_TABLE_ROWS)
    delimiter: Literal[",", ";", "\t"] = ","
    # Stops spreadsheet apps from running cells like =HYPERLINK(...) as formulas
    escape_formulas: bool = True

    @model_validator(mode="after")
    def rows_match_columns(self) -> Self:
        _check_row_widths(self.columns, self.rows)
        return self


# --- Word documents ----------------------------------------------------------

# Names usable as {{placeholders}} in .docx templates
FieldName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")]
PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
FieldValues = dict[FieldName, Annotated[str, Field(max_length=5000)]]


class GenerateWordDocumentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=300)
    author: str | None = Field(default=None, max_length=200)
    # Either build from blocks, or fill a .docx template from project storage
    blocks: list[ReportBlock] | None = Field(
        default=None, min_length=1, max_length=1000
    )
    template_key: StorageKey | None = None
    fields: FieldValues = Field(default_factory=dict, max_length=200)

    @model_validator(mode="after")
    def one_source(self) -> Self:
        if (self.blocks is None) == (self.template_key is None):
            raise ValueError("give either blocks or template_key, not both")
        if self.blocks is not None and self.fields:
            raise ValueError("fields are only used with template_key")
        return self


class Salary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    period: Literal["year", "month", "hour"] = "year"


class LetterPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    signatory_name: ShortText
    signatory_title: ShortText
    # The date printed on the letter; the generation date when omitted
    letter_date: date | None = None
    # A project .docx using these field names as {{placeholders}}; the built-in template when omitted
    template_key: StorageKey | None = None
    # Extra {{placeholders}} for a custom template
    extra_fields: FieldValues = Field(default_factory=dict, max_length=100)

    @model_validator(mode="after")
    def extra_fields_do_not_shadow(self) -> Self:
        clashes = sorted(set(self.extra_fields) & set(type(self).model_fields))
        if clashes:
            raise ValueError(f"extra_fields reuse built-in field names: {clashes}")
        return self


EmploymentType = Literal["full-time", "part-time", "fixed-term", "contract"]


class GenerateOfferLetterPayload(LetterPayload):
    company_name: ShortText
    company_address: str | None = Field(default=None, max_length=500)
    candidate_name: ShortText
    candidate_address: str | None = Field(default=None, max_length=500)
    job_title: ShortText
    department: str | None = Field(default=None, max_length=200)
    employment_type: EmploymentType = "full-time"
    start_date: date
    salary: Salary
    work_location: str | None = Field(default=None, max_length=300)
    reporting_to: str | None = Field(default=None, max_length=200)
    benefits: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(
        default_factory=list, max_length=20
    )
    offer_expires_on: date | None = None


class GenerateEmploymentContractPayload(LetterPayload):
    employer_name: ShortText
    employer_address: str | None = Field(default=None, max_length=500)
    employee_name: ShortText
    employee_address: str | None = Field(default=None, max_length=500)
    job_title: ShortText
    duties: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list, max_length=30
    )
    employment_type: EmploymentType = "full-time"
    start_date: date
    # Required for fixed-term contracts
    end_date: date | None = None
    probation_months: int = Field(default=0, ge=0, le=12)
    work_location: ShortText
    hours_per_week: Decimal = Field(gt=0, le=80, decimal_places=1)
    salary: Salary
    pay_frequency: Literal["weekly", "fortnightly", "monthly"] = "monthly"
    annual_leave_days: int = Field(ge=0, le=365)
    notice_period: str = Field(min_length=1, max_length=100, examples=["one month"])
    governing_law: str | None = Field(
        default=None, max_length=200, examples=["the laws of Ghana"]
    )

    @model_validator(mode="after")
    def term_dates(self) -> Self:
        if self.employment_type == "fixed-term" and self.end_date is None:
            raise ValueError("end_date is required for a fixed-term contract")
        if self.end_date and self.end_date <= self.start_date:
            raise ValueError("end_date must be after start_date")
        return self


# --- images ------------------------------------------------------------------

ImageFormat = Literal["jpeg", "png", "webp"]
# Lossy formats only; PNG is always lossless
Quality = Annotated[int, Field(ge=1, le=100)]
Dimension = Annotated[int, Field(ge=1, le=10000)]


class ImagePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_key: StorageKey
    # The input's format when it is JPEG, PNG or WebP, otherwise PNG
    format: ImageFormat | None = None
    quality: Quality = 85
    # Photo metadata (EXIF) can include the GPS location it was taken at
    keep_metadata: bool = False
    # Fills transparent areas when saving to JPEG, which has no transparency
    background: str = Field(default="#FFFFFF", pattern=r"^#[0-9A-Fa-f]{6}$")


class ResizeImagePayload(ImagePayload):
    width: Dimension | None = None
    height: Dimension | None = None
    # fit: keep the shape inside width x height; fill: crop to exactly width x height
    mode: Literal["fit", "fill"] = "fit"
    allow_upscale: bool = False

    @model_validator(mode="after")
    def needs_a_size(self) -> Self:
        if self.width is None and self.height is None:
            raise ValueError("give width, height or both")
        if self.mode == "fill" and (self.width is None or self.height is None):
            raise ValueError("mode 'fill' needs both width and height")
        return self


class CompressImagePayload(ImagePayload):
    quality: Quality = 75
    # Shrinks the longest side to this many pixels first
    max_dimension: Dimension | None = None


class ConvertImagePayload(ImagePayload):
    format: ImageFormat


class GenerateThumbnailPayload(ImagePayload):
    format: ImageFormat | None = "webp"
    sizes: list[Annotated[int, Field(ge=16, le=2048)]] = Field(
        default_factory=lambda: [128, 256, 512], min_length=1, max_length=8
    )
    # Crop to a centred square instead of keeping the shape
    square: bool = False

    @model_validator(mode="after")
    def sizes_unique(self) -> Self:
        if len(set(self.sizes)) != len(self.sizes):
            raise ValueError("sizes must be unique")
        return self


EmailAddress = Annotated[
    str, Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
]
# Line breaks in a subject or name could inject extra email headers
OneLine = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[^\r\n]+$")]
MAX_RECIPIENTS = 1000
BUILT_IN_EMAIL_FIELDS = {"email", "name"}


class Recipient(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailAddress
    name: OneLine | None = None
    # Values for {{placeholders}} in the subject, text and html
    fields: FieldValues = Field(default_factory=dict, max_length=50)

    @model_validator(mode="after")
    def fields_do_not_shadow(self) -> Self:
        clashes = sorted(set(self.fields) & BUILT_IN_EMAIL_FIELDS)
        if clashes:
            raise ValueError(f"fields reuse built-in names: {clashes}")
        return self

    def values(self) -> dict[str, str]:
        name = {"name": self.name} if self.name else {}
        return {"email": self.email, **name, **self.fields}


class EmailContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: OneLine
    text: str = Field(min_length=1, max_length=100_000)
    html: str | None = Field(default=None, max_length=200_000)
    reply_to: EmailAddress | None = None

    def check_recipients(self, recipients: list[Recipient]) -> None:
        # Checked at submission so a job never stops halfway on a missing value
        texts = (self.subject, self.text, self.html or "")
        needed = {m.group(1) for t in texts for m in PLACEHOLDER.finditer(t)}
        for i, recipient in enumerate(recipients):
            missing = sorted(needed - recipient.values().keys())
            if missing:
                raise ValueError(
                    f"recipient {i} ({recipient.email}) needs values for: {missing}"
                )


class SendEmailPayload(EmailContent):
    to: EmailAddress
    name: OneLine | None = None
    fields: FieldValues = Field(default_factory=dict, max_length=50)

    def recipient(self) -> Recipient:
        return Recipient(email=self.to, name=self.name, fields=self.fields)

    @model_validator(mode="after")
    def placeholders_have_values(self) -> Self:
        self.check_recipients([self.recipient()])
        return self


class SendBulkEmailPayload(EmailContent):
    recipients: list[Recipient] = Field(min_length=1, max_length=MAX_RECIPIENTS)

    @model_validator(mode="after")
    def recipients_valid(self) -> Self:
        seen: set[str] = set()
        for recipient in self.recipients:
            address = recipient.email.lower()
            if address in seen:
                raise ValueError(f"{recipient.email} is listed more than once")
            seen.add(address)
        self.check_recipients(self.recipients)
        return self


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
        JobTypeSpec(
            name="generate_pdf_report",
            description="Builds a PDF report from headings, paragraphs, tables and key-value blocks.",
            worker_type="documents",
            payload_model=GeneratePdfReportPayload,
            default_timeout_seconds=60,
            max_timeout_seconds=270,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="generate_invoice",
            description="Builds an invoice PDF; subtotal, tax and total are calculated from the line items.",
            worker_type="documents",
            payload_model=GenerateInvoicePayload,
            default_timeout_seconds=60,
            max_timeout_seconds=270,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="generate_receipt",
            description="Builds a payment receipt PDF; totals are calculated from the line items.",
            worker_type="documents",
            payload_model=GenerateReceiptPayload,
            default_timeout_seconds=60,
            max_timeout_seconds=270,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="generate_excel_report",
            description="Builds a formatted .xlsx workbook with optional SUM totals rows and charts.",
            worker_type="documents",
            payload_model=GenerateExcelReportPayload,
            default_timeout_seconds=60,
            max_timeout_seconds=270,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="generate_csv_report",
            description="Builds a CSV file from columns and rows, escaping cells that spreadsheets would run as formulas.",
            worker_type="documents",
            payload_model=GenerateCsvReportPayload,
            default_timeout_seconds=30,
            max_timeout_seconds=270,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="generate_word_document",
            description="Builds a .docx from blocks, or fills {{placeholders}} in a .docx template from project storage.",
            worker_type="documents",
            payload_model=GenerateWordDocumentPayload,
            default_timeout_seconds=60,
            max_timeout_seconds=270,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="generate_offer_letter",
            description="Builds an offer letter .docx from a built-in template or a project template.",
            worker_type="documents",
            payload_model=GenerateOfferLetterPayload,
            default_timeout_seconds=60,
            max_timeout_seconds=270,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="generate_employment_contract",
            description="Builds an employment contract .docx from a built-in sample template (needs legal review) or a project template.",
            worker_type="documents",
            payload_model=GenerateEmploymentContractPayload,
            default_timeout_seconds=60,
            max_timeout_seconds=270,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="resize_image",
            description="Resizes an image to fit within or fill a width x height box.",
            worker_type="images",
            payload_model=ResizeImagePayload,
            default_timeout_seconds=60,
            max_timeout_seconds=100,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="compress_image",
            description="Re-encodes an image at a lower quality, optionally capping its longest side.",
            worker_type="images",
            payload_model=CompressImagePayload,
            default_timeout_seconds=60,
            max_timeout_seconds=100,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="convert_image",
            description="Converts an image between JPEG, PNG and WebP.",
            worker_type="images",
            payload_model=ConvertImagePayload,
            default_timeout_seconds=60,
            max_timeout_seconds=100,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="generate_thumbnail",
            description="Creates thumbnails at one or more sizes, optionally square-cropped.",
            worker_type="images",
            payload_model=GenerateThumbnailPayload,
            default_timeout_seconds=60,
            max_timeout_seconds=100,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="send_email",
            description="Sends one email, with optional {{placeholders}} filled in.",
            worker_type="email",
            payload_model=SendEmailPayload,
            default_timeout_seconds=30,
            max_timeout_seconds=60,
            default_max_attempts=3,
            idempotent=True,
        ),
        JobTypeSpec(
            name="send_bulk_email",
            description="Sends personalised emails to up to 1,000 recipients in throttled batches, with per-recipient status.",
            worker_type="email",
            payload_model=SendBulkEmailPayload,
            default_timeout_seconds=240,
            max_timeout_seconds=270,
            default_max_attempts=3,
            idempotent=True,
        ),
    )
}


def get_job_type(name: str) -> JobTypeSpec | None:
    return JOB_TYPES.get(name)
