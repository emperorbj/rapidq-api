import io
import uuid
from typing import Any

import pytest
from docx import Document
from docx.document import Document as DocumentObject
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from rapidq.handlers import word
from rapidq.models import Job, JobStatus
from rapidq.workers.runner import process_job
from tests.conftest import MakeJob, StoredObject

RunJob = Any

OFFER = {
    "company_name": "Kente Analytics Ltd",
    "candidate_name": "Ama Mensah",
    "job_title": "Data Engineer",
    "start_date": "2027-02-01",
    "salary": {"amount": "120000", "currency": "GHS", "period": "year"},
    "signatory_name": "Kofi Boateng",
    "signatory_title": "Head of People",
    "letter_date": "2026-12-23",
}
CONTRACT = {
    "employer_name": "Kente Analytics Ltd",
    "employee_name": "Ama Mensah",
    "job_title": "Data Engineer",
    "start_date": "2027-02-01",
    "work_location": "Accra office",
    "hours_per_week": 40,
    "salary": {"amount": "10000", "currency": "GHS", "period": "month"},
    "annual_leave_days": 20,
    "notice_period": "one month",
    "signatory_name": "Kofi Boateng",
    "signatory_title": "Head of People",
    "letter_date": "2026-12-23",
}


def docx_bytes(document: DocumentObject) -> bytes:
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def all_text(content: bytes) -> str:
    document = Document(io.BytesIO(content))
    return "\n".join(p.text for p in word._all_paragraphs(document))


@pytest.fixture
def run_job(db: Session, make_job: MakeJob, bucket: dict[str, StoredObject]) -> RunJob:
    def run(
        job_type: str, payload: dict[str, Any], template: bytes | None = None
    ) -> Job:
        job = make_job(type=job_type, payload={})
        if template is not None:
            key = f"{job.project_id}/uploads/{uuid.uuid4()}/template.docx"
            bucket[key] = StoredObject(template, word.DOCX_TYPE)
            payload = {**payload, "template_key": key}
        job.payload = payload
        db.commit()
        process_job(db, job.id, worker_id="w1")
        db.expire_all()
        stored = db.get(Job, job.id)
        assert stored is not None
        return stored

    return run


def output_of(job: Job, bucket: dict[str, StoredObject]) -> bytes:
    assert job.status == JobStatus.COMPLETED, job.attempt_history[-1].error
    assert job.result is not None
    stored = bucket[job.result["output_key"]]
    assert stored.content_type == word.DOCX_TYPE
    return stored.body


def failure(job: Job) -> str:
    assert job.status == JobStatus.FAILED, job.status
    assert job.attempts == 1, "bad input must fail without retrying"
    return job.attempt_history[-1].error or ""


def split_run_template() -> bytes:
    # Word-style: one placeholder split over three runs, next to bold text
    document = Document()
    paragraph = document.add_paragraph()
    paragraph.add_run("Dear ")
    paragraph.add_run("Ms ").bold = True
    for part in ("{{cand", "idate_", "name}}"):
        paragraph.add_run(part)
    paragraph.add_run(", welcome to {{ company }}.")
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Salary: {{salary}}"
    document.sections[0].header.paragraphs[0].text = "Ref {{ref}}"
    return docx_bytes(document)


# --- template filling --------------------------------------------------------


def test_placeholders_split_across_runs_are_filled_and_formatting_kept(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    job = run_job(
        "generate_word_document",
        {
            "fields": {
                "candidate_name": "Ama",
                "company": "Kente",
                "salary": "GHS 10",
                "ref": "HR-9",
            }
        },
        template=split_run_template(),
    )
    document = Document(io.BytesIO(output_of(job, bucket)))
    paragraph = document.paragraphs[0]
    assert paragraph.text == "Dear Ms Ama, welcome to Kente."
    assert [run.bold for run in paragraph.runs if run.text == "Ms "] == [True]
    assert document.tables[0].cell(0, 0).text == "Salary: GHS 10"
    assert document.sections[0].header.paragraphs[0].text == "Ref HR-9"
    assert job.result is not None
    assert job.result["placeholders_filled"] == [
        "candidate_name",
        "company",
        "ref",
        "salary",
    ]


def test_missing_template_values_fail_with_their_names(run_job: RunJob) -> None:
    job = run_job(
        "generate_word_document",
        {"fields": {"company": "Kente"}},
        template=split_run_template(),
    )
    assert "Template needs values for: candidate_name, ref, salary" in failure(job)


def test_invalid_template_and_other_projects_template_fail(
    run_job: RunJob, db: Session, make_job: MakeJob, bucket: dict[str, StoredObject]
) -> None:
    assert "not a valid .docx" in failure(
        run_job("generate_word_document", {}, template=b"not a docx")
    )

    other = f"{uuid.uuid4()}/uploads/x/template.docx"
    bucket[other] = StoredObject(split_run_template(), word.DOCX_TYPE)
    job = make_job(type="generate_word_document", payload={"template_key": other})
    process_job(db, job.id, worker_id="w1")
    db.expire_all()
    assert "Input file not found" in failure(db.get(Job, job.id))  # type: ignore[arg-type]


def test_values_with_xml_forbidden_characters_are_cleaned(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    document = Document()
    document.add_paragraph("Hi {{name}}")
    job = run_job(
        "generate_word_document",
        {"fields": {"name": "Ada\x01 Love\x0blace"}},
        template=docx_bytes(document),
    )
    assert (
        Document(io.BytesIO(output_of(job, bucket))).paragraphs[0].text
        == "Hi Ada Lovelace"
    )


# --- generate_word_document from blocks --------------------------------------


def test_word_document_from_blocks(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    job = run_job(
        "generate_word_document",
        {
            "title": "Quarterly update",
            "author": "Finance",
            "blocks": [
                {"type": "heading", "text": "Summary", "level": 2},
                {"type": "paragraph", "text": "Revenue grew <b>12%</b>."},
                {
                    "type": "table",
                    "columns": ["Region", "Sales"],
                    "rows": [["North", 120], ["South", None]],
                },
                {"type": "key_values", "items": [{"label": "Owner", "value": "Ada"}]},
            ],
        },
    )
    document = Document(io.BytesIO(output_of(job, bucket)))
    assert [p.text for p in document.paragraphs[:3]] == [
        "Quarterly update",
        "Summary",
        "Revenue grew <b>12%</b>.",
    ]
    assert document.core_properties.title == "Quarterly update"
    assert document.core_properties.author == "Finance"
    sales = document.tables[0]
    assert [c.text for c in sales.rows[0].cells] == ["Region", "Sales"]
    assert sales.rows[0].cells[0].paragraphs[0].runs[0].bold is True
    assert [c.text for c in sales.rows[2].cells] == ["South", ""]
    assert [c.text for c in document.tables[1].rows[0].cells] == ["Owner", "Ada"]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"blocks": [{"type": "paragraph", "text": "x"}], "template_key": "k"},
        {"blocks": [{"type": "paragraph", "text": "x"}], "fields": {"a": "b"}},
    ],
    ids=["neither", "both", "fields-without-template"],
)
def test_word_document_needs_exactly_one_source(
    client: TestClient, key_headers: dict[str, str], payload: dict[str, Any]
) -> None:
    response = client.post(
        "/v1/jobs",
        json={"type": "generate_word_document", "payload": payload},
        headers=key_headers,
    )
    assert response.status_code == 422


# --- offer letters -----------------------------------------------------------


def test_built_in_offer_letter(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    job = run_job(
        "generate_offer_letter",
        {
            **OFFER,
            "department": "Platform",
            "benefits": ["Health insurance", "25 days leave"],
            "offer_expires_on": "2027-01-10",
        },
    )
    text = all_text(output_of(job, bucket))
    for expected in (
        "23 December 2026",
        "Offer of employment: Data Engineer",
        "Dear Ama Mensah,",
        "full-time position of Data Engineer in the Platform department at Kente Analytics Ltd, starting on 1 February 2027.",
        "GHS 120,000.00 per year",
        "Health insurance",
        "25 days leave",
        "by 10 January 2027",
        "Kofi Boateng",
    ):
        assert expected in text, expected
    assert "{{" not in text
    assert job.result is not None
    assert job.result["template"] == "built-in"
    assert job.result["output_key"].endswith("/offer_letter.docx")


def test_offer_letter_leaves_out_lines_for_missing_optional_fields(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    text = all_text(output_of(run_job("generate_offer_letter", OFFER), bucket))
    for absent in ("department", "report to", "benefits", "lapses"):
        assert absent not in text


def test_offer_letter_with_a_custom_template_and_extra_fields(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    document = Document()
    document.add_paragraph(
        "{{candidate_name}}: {{salary}} plus a {{bonus}} bonus, from {{start_date}}."
    )
    job = run_job(
        "generate_offer_letter",
        {**OFFER, "extra_fields": {"bonus": "10%"}},
        template=docx_bytes(document),
    )
    text = all_text(output_of(job, bucket))
    # strip(): the empty header and footer paragraphs add blank lines
    assert (
        text.strip()
        == "Ama Mensah: GHS 120,000.00 per year plus a 10% bonus, from 1 February 2027."
    )
    assert job.result is not None
    assert job.result["template"] == "custom"


def test_extra_fields_cannot_shadow_built_in_fields(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    response = client.post(
        "/v1/jobs",
        json={
            "type": "generate_offer_letter",
            "payload": {**OFFER, "extra_fields": {"salary": "lots"}},
        },
        headers=key_headers,
    )
    assert response.status_code == 422
    assert "extra_fields reuse built-in field names: ['salary']" in response.text


# --- employment contracts ----------------------------------------------------


def test_built_in_contract_has_numbered_clauses_and_sample_notice(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    job = run_job(
        "generate_employment_contract",
        {
            **CONTRACT,
            "duties": ["Build pipelines", "Review code"],
            "probation_months": 3,
            "governing_law": "the laws of Ghana",
        },
    )
    text = all_text(output_of(job, bucket))
    for expected in (
        word.SAMPLE_NOTICE,
        "1. Parties",
        "between Kente Analytics Ltd (the Employer) and Ama Mensah (the Employee)",
        "Build pipelines",
        "The first 3 month(s) are a probationary period.",
        "continues until ended under the Notice clause",
        "40 hours per week",
        "GHS 10,000.00 per month, paid monthly",
        "20 days of paid annual leave",
        "one month written notice",
        "governed by the laws of Ghana",
    ):
        assert expected in text, expected
    assert "{{" not in text


def test_fixed_term_contract_states_its_end_date(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    job = run_job(
        "generate_employment_contract",
        {**CONTRACT, "employment_type": "fixed-term", "end_date": "2027-07-31"},
    )
    text = all_text(output_of(job, bucket))
    assert "Employment starts on 1 February 2027 and ends on 31 July 2027." in text
    assert "probationary" not in text


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"employment_type": "fixed-term"}, "end_date is required"),
        ({"end_date": "2027-01-01"}, "end_date must be after start_date"),
    ],
    ids=["fixed-term-without-end", "end-before-start"],
)
def test_contract_term_dates_are_validated(
    client: TestClient,
    key_headers: dict[str, str],
    overrides: dict[str, Any],
    message: str,
) -> None:
    response = client.post(
        "/v1/jobs",
        json={
            "type": "generate_employment_contract",
            "payload": {**CONTRACT, **overrides},
        },
        headers=key_headers,
    )
    assert response.status_code == 422
    assert message in response.text
