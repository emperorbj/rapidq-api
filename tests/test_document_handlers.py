import io
import uuid
from typing import Any

import pytest
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from sqlalchemy.orm import Session

from rapidq.handlers import documents
from rapidq.models import Job, JobStatus
from rapidq.workers.runner import process_job
from tests.conftest import MakeJob, StoredObject

RunJob = Any


def pdf_bytes(
    pages: list[str], title: str = "Quarterly report", author: str = "Ada"
) -> bytes:
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.setTitle(title)
    pdf.setAuthor(author)
    for text in pages:
        if text:
            pdf.drawString(72, 750, text)
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def encrypted(content: bytes, user_password: str) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(content)))
    writer.encrypt(user_password=user_password, owner_password="owner-secret")
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.fixture
def run_job(db: Session, make_job: MakeJob, bucket: dict[str, StoredObject]) -> RunJob:
    def run(
        job_type: str, content: bytes, filename: str = "doc.pdf", **options: Any
    ) -> Job:
        job = make_job(type=job_type, payload={})
        key = f"{job.project_id}/uploads/{uuid.uuid4()}/{filename}"
        bucket[key] = StoredObject(content, "application/pdf")
        job.payload = {"input_key": key, **options}
        db.commit()
        process_job(db, job.id, worker_id="w1")
        db.expire_all()
        stored = db.get(Job, job.id)
        assert stored is not None
        return stored

    return run


def failure(job: Job) -> str:
    assert job.status == JobStatus.FAILED, job.status
    assert job.attempts == 1, "bad input must fail without retrying"
    return job.attempt_history[-1].error or ""


# --- extract_document_text ---------------------------------------------------


def test_extracts_text_per_page_into_a_text_file(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    job = run_job(
        "extract_document_text", pdf_bytes(["Hello page one", "", "Third page"])
    )
    assert job.status == JobStatus.COMPLETED
    result = job.result
    assert result is not None
    assert result["page_count"] == 3
    assert result["pages"] == {"first": 1, "last": 3}
    assert result["pages_without_text"] == [2]
    assert result["preview"].startswith("Hello page one")
    assert result["output_key"] == f"{job.project_id}/{job.id}/text.txt"

    stored = bucket[result["output_key"]]
    assert stored.content_type == "text/plain; charset=utf-8"
    assert stored.body.decode().split(documents.PAGE_BREAK) == [
        "Hello page one",
        "",
        "Third page",
    ]
    assert result["characters"] == len("Hello page one") + len("Third page")


def test_extracts_only_the_requested_pages(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    job = run_job(
        "extract_document_text",
        pdf_bytes(["one", "two", "three"]),
        first_page=2,
        last_page=9,
    )
    assert job.result is not None
    assert job.result["pages"] == {"first": 2, "last": 3}
    assert bucket[job.result["output_key"]].body.decode().split(
        documents.PAGE_BREAK
    ) == ["two", "three"]


def test_page_cap_applies_to_the_requested_range(
    run_job: RunJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(documents, "MAX_PAGES", 2)
    content = pdf_bytes(["a", "b", "c"])
    assert "At most 2 pages" in failure(run_job("extract_document_text", content))
    assert (
        run_job("extract_document_text", content, last_page=2).status
        == JobStatus.COMPLETED
    )


@pytest.mark.parametrize(
    ("make_content", "message"),
    [
        (lambda: b"PK\x03\x04 this is a zip, renamed to .pdf", "File is not a PDF"),
        (lambda: b"%PDF-1.7\n garbage with no objects", "damaged or unreadable"),
        (lambda: encrypted(pdf_bytes(["secret"]), "letmein"), "password-protected"),
    ],
    ids=["not-a-pdf", "damaged", "password"],
)
def test_bad_pdfs_fail_permanently_for_text(
    run_job: RunJob, make_content: Any, message: str
) -> None:
    assert message in failure(run_job("extract_document_text", make_content()))


def test_first_page_past_the_end_fails(run_job: RunJob) -> None:
    job = run_job("extract_document_text", pdf_bytes(["only"]), first_page=5)
    assert "past the last page" in failure(job)


# --- extract_document_metadata -----------------------------------------------


def test_reads_pdf_metadata(run_job: RunJob) -> None:
    job = run_job(
        "extract_document_metadata",
        pdf_bytes(["a", "b"], title="Q3 numbers", author="Grace"),
    )
    result = job.result
    assert result is not None
    assert (result["encrypted"], result["readable"], result["page_count"]) == (
        False,
        True,
        2,
    )
    assert (result["title"], result["author"]) == ("Q3 numbers", "Grace")
    assert "ReportLab" in result["producer"]
    assert result["created"] is not None
    assert result["first_page_size_points"] == {"width": 595.28, "height": 841.89}
    assert result["has_form_fields"] is False


def test_metadata_of_a_print_restricted_pdf_still_reads(run_job: RunJob) -> None:
    job = run_job(
        "extract_document_metadata", encrypted(pdf_bytes(["a"]), user_password="")
    )
    assert job.result is not None
    assert (
        job.result["encrypted"],
        job.result["readable"],
        job.result["page_count"],
    ) == (True, True, 1)


def test_metadata_of_a_password_protected_pdf_reports_it(run_job: RunJob) -> None:
    job = run_job(
        "extract_document_metadata",
        encrypted(pdf_bytes(["a"]), user_password="letmein"),
    )
    assert job.status == JobStatus.COMPLETED
    assert job.result is not None
    assert (job.result["encrypted"], job.result["readable"]) == (True, False)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"just text, not a pdf", "File is not a PDF"),
        (b"%PDF-1.7\n garbage with no objects", "damaged or unreadable"),
    ],
    ids=["not-a-pdf", "damaged"],
)
def test_bad_pdfs_fail_permanently_for_metadata(
    run_job: RunJob, content: bytes, message: str
) -> None:
    assert message in failure(run_job("extract_document_metadata", content))


# --- routing -----------------------------------------------------------------


def test_document_jobs_go_to_the_documents_queues(
    client: Any, key_headers: dict[str, str], sqs_messages: list[Any]
) -> None:
    response = client.post(
        "/v1/jobs",
        json={
            "type": "extract_document_metadata",
            "payload": {"input_key": "k"},
            "priority": "high",
        },
        headers=key_headers,
    )
    assert response.status_code == 202
    assert (sqs_messages[-1].worker_type, sqs_messages[-1].priority) == (
        "documents",
        "high",
    )
