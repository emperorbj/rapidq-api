import io
import uuid
from datetime import datetime
from typing import Any

import openpyxl
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from rapidq.aws import s3
from rapidq.models import Job, JobStatus
from rapidq.workers.runner import process_job
from tests.conftest import MakeJob, StoredObject

RunJob = Any


def xlsx_bytes(
    rows: list[list[Any]], extra_sheets: dict[str, list[list[Any]]] | None = None
) -> bytes:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Data"
    for row in rows:
        sheet.append(row)
    for name, extra_rows in (extra_sheets or {}).items():
        extra = workbook.create_sheet(name)
        for row in extra_rows:
            extra.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


@pytest.fixture
def run_job(db: Session, make_job: MakeJob, bucket: dict[str, StoredObject]) -> RunJob:
    def run(
        job_type: str, content: bytes, filename: str = "data.csv", **options: Any
    ) -> Job:
        job = make_job(type=job_type, payload={})
        key = f"{job.project_id}/uploads/{uuid.uuid4()}/{filename}"
        bucket[key] = StoredObject(content, "application/octet-stream")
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


def columns_by_name(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {column["name"]: column for column in result["columns"]}


# --- process_csv -------------------------------------------------------------


def test_process_csv_profiles_every_column(run_job: RunJob) -> None:
    job = run_job(
        "process_csv",
        b"id,price,active,joined,name,notes\n"
        b"1,9.5,true,2024-01-05,Ada,\n"
        b"2,10,no,2024-03-01,Grace,NA\n"
        b"3,-1.25,yes,2023-12-31,Linus,null\n",
    )
    assert job.status == JobStatus.COMPLETED
    result = job.result
    assert result is not None
    assert (result["rows"], result["valid"], result["error_count"]) == (3, True, 0)
    columns = columns_by_name(result)
    assert columns["id"] == {
        "name": "id",
        "type": "integer",
        "filled": 3,
        "missing": 0,
        "min": 1,
        "max": 3,
        "examples": ["1", "2", "3"],
    }
    assert (
        columns["price"]["type"],
        columns["price"]["min"],
        columns["price"]["max"],
    ) == ("number", -1.25, 10)
    assert columns["active"]["type"] == "boolean"
    assert (
        columns["joined"]["type"],
        columns["joined"]["min"],
        columns["joined"]["max"],
    ) == ("date", "2023-12-31", "2024-03-01")
    assert columns["name"]["type"] == "text"
    assert (columns["notes"]["type"], columns["notes"]["missing"]) == ("empty", 3)


def test_process_csv_reports_validation_errors_with_row_numbers(
    run_job: RunJob,
) -> None:
    job = run_job(
        "process_csv",
        b"id,email,age\n1,a@x.com,30\n,b@x.com,abc\n3,c@x.com\n",
        required_columns=["id", "email", "phone"],
        column_types={"age": "integer"},
    )
    result = job.result
    assert result is not None
    assert result["valid"] is False
    assert result["error_count"] == 4
    assert result["errors"] == [
        {"row": 1, "column": "phone", "message": "Column is missing from the header"},
        {"row": 3, "column": "id", "message": "Required value is missing"},
        {"row": 3, "column": "age", "message": "Expected integer, got 'abc'"},
        {"row": 4, "column": None, "message": "Expected 3 fields, found 2"},
    ]


def test_error_list_is_capped_but_count_is_complete(run_job: RunJob) -> None:
    rows = b"".join(b"x\n" for _ in range(5))
    job = run_job(
        "process_csv", b"n\n" + rows, column_types={"n": "integer"}, max_errors=2
    )
    assert job.result is not None
    assert job.result["error_count"] == 5
    assert len(job.result["errors"]) == 2


def test_delimiter_is_detected_or_can_be_given(run_job: RunJob) -> None:
    detected = run_job("process_csv", b"a;b\n1;2\n3;4\n")
    assert [c["name"] for c in detected.result["columns"]] == ["a", "b"]  # type: ignore[index]
    given = run_job("process_csv", b"a|b\n1|2\n", delimiter="|")
    assert [c["name"] for c in given.result["columns"]] == ["a", "b"]  # type: ignore[index]


def test_blank_lines_are_skipped_and_row_numbers_match_the_file(
    run_job: RunJob,
) -> None:
    job = run_job("process_csv", b"n\n1\n\n x\n", column_types={"n": "integer"})
    assert job.result is not None
    assert job.result["rows"] == 2
    assert job.result["errors"][0]["row"] == 4


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "File is empty"),
        (b"name\n\xff\xfe broken\n", "not valid UTF-8"),
        (b"a,a\n1,2\n", "Duplicate column name 'a'"),
    ],
    ids=["empty", "not-utf8", "duplicate-header"],
)
def test_bad_csv_files_fail_permanently(
    run_job: RunJob, content: bytes, message: str
) -> None:
    assert message in failure(run_job("process_csv", content))


def test_row_cap_stops_huge_files(
    run_job: RunJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rapidq.handlers import tabular

    monkeypatch.setattr(tabular, "MAX_ROWS", 2)
    assert "more than 2 rows" in failure(run_job("process_csv", b"n\n1\n2\n3\n"))


# --- storage boundaries ------------------------------------------------------


def test_job_cannot_read_another_projects_file(
    db: Session, make_job: MakeJob, bucket: dict[str, StoredObject]
) -> None:
    other_key = f"{uuid.uuid4()}/uploads/x/data.csv"
    bucket[other_key] = StoredObject(b"secret\n1\n", "text/csv")
    job = make_job(type="process_csv", payload={"input_key": other_key})
    process_job(db, job.id, worker_id="w1")
    db.expire_all()
    assert "Input file not found" in failure(db.get(Job, job.id))  # type: ignore[arg-type]


def test_missing_and_oversized_inputs_fail(
    db: Session,
    make_job: MakeJob,
    bucket: dict[str, StoredObject],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = make_job(type="process_csv", payload={})
    missing.payload = {"input_key": f"{missing.project_id}/uploads/x/nope.csv"}
    db.commit()
    process_job(db, missing.id, worker_id="w1")

    monkeypatch.setattr(s3, "MAX_UPLOAD_BYTES", 10)
    big = make_job(type="process_csv", payload={})
    key = f"{big.project_id}/uploads/x/big.csv"
    bucket[key] = StoredObject(b"n\n" + b"1\n" * 10, "text/csv")
    big.payload = {"input_key": key}
    db.commit()
    process_job(db, big.id, worker_id="w1")

    db.expire_all()
    assert "Input file not found" in failure(db.get(Job, missing.id))  # type: ignore[arg-type]
    assert "larger than 25 MB" in failure(db.get(Job, big.id))  # type: ignore[arg-type]


# --- process_excel -----------------------------------------------------------


def test_process_excel_profiles_typed_cells(run_job: RunJob) -> None:
    content = xlsx_bytes(
        [
            ["id", "price", "joined", "ok"],
            [1, 2.5, datetime(2024, 1, 5), True],
            [2, 3.0, datetime(2024, 2, 1, 13, 30), False],
            [3, None, None, None],
        ],
        extra_sheets={"Notes": [["x"]]},
    )
    job = run_job("process_excel", content, filename="book.xlsx")
    result = job.result
    assert result is not None
    assert (result["sheet"], result["sheets"], result["rows"]) == (
        "Data",
        ["Data", "Notes"],
        3,
    )
    columns = columns_by_name(result)
    assert (columns["id"]["type"], columns["id"]["max"]) == ("integer", 3)
    assert (
        columns["price"]["type"],
        columns["price"]["min"],
        columns["price"]["missing"],
    ) == ("number", 2.5, 1)
    assert (columns["joined"]["type"], columns["joined"]["min"]) == (
        "date",
        "2024-01-05",
    )
    assert (columns["ok"]["type"], columns["ok"]["missing"]) == ("boolean", 1)
    assert result["valid"] is True, "short Excel rows are padded, not ragged"


def test_process_excel_reads_the_chosen_sheet(run_job: RunJob) -> None:
    content = xlsx_bytes([["a"], [1]], extra_sheets={"Second": [["b"], ["x"]]})
    job = run_job("process_excel", content, filename="book.xlsx", sheet="Second")
    assert job.result is not None
    assert (job.result["sheet"], job.result["columns"][0]["name"]) == ("Second", "b")


def test_process_excel_bad_inputs_fail_permanently(run_job: RunJob) -> None:
    unknown = run_job(
        "process_excel", xlsx_bytes([["a"], [1]]), filename="b.xlsx", sheet="Nope"
    )
    assert "Sheet 'Nope' not found" in failure(unknown)
    corrupt = run_job("process_excel", b"not a workbook", filename="b.xlsx")
    assert "not a valid .xlsx" in failure(corrupt)


# --- detect_missing_values ---------------------------------------------------

PEOPLE = b"name,age,city\nAda,36,London\nGrace,,NYC\nLinus,NA,\nKen,50,null\n"


def test_detect_missing_values_counts_per_column_and_row(run_job: RunJob) -> None:
    job = run_job("detect_missing_values", PEOPLE)
    result = job.result
    assert result is not None
    assert (result["rows"], result["rows_with_missing"], result["complete_rows"]) == (
        4,
        3,
        1,
    )
    assert result["columns"] == [
        {"name": "name", "missing": 0, "missing_percent": 0.0},
        {"name": "age", "missing": 2, "missing_percent": 50.0},
        {"name": "city", "missing": 2, "missing_percent": 50.0},
    ]
    assert result["rows_with_missing_listed"] == [3, 4, 5]
    assert result["output_key"] is None


def test_drop_rows_writes_a_cleaned_csv_to_the_jobs_output_key(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    job = run_job("detect_missing_values", PEOPLE, clean="drop_rows")
    assert job.result is not None
    key = job.result["output_key"]
    assert key == f"{job.project_id}/{job.id}/cleaned.csv"
    assert bucket[key] == StoredObject(
        b"name,age,city\r\nAda,36,London\r\n", "text/csv"
    )


def test_fill_only_touches_the_checked_columns(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    job = run_job(
        "detect_missing_values", PEOPLE, columns=["age"], clean="fill", fill_value="0"
    )
    assert job.result is not None
    assert job.result["rows_with_missing"] == 2
    assert [c["name"] for c in job.result["columns"]] == ["age"]
    assert bucket[job.result["output_key"]].body.decode().splitlines() == [
        "name,age,city",
        "Ada,36,London",
        "Grace,0,NYC",
        "Linus,0,",
        "Ken,50,null",
    ]


def test_detect_missing_values_reads_xlsx(run_job: RunJob) -> None:
    job = run_job(
        "detect_missing_values",
        xlsx_bytes([["a", "b"], [1, None], [2, 3]]),
        filename="b.xlsx",
    )
    assert job.result is not None
    assert job.result["rows_with_missing_listed"] == [2]


def test_detect_missing_values_bad_inputs_fail_permanently(run_job: RunJob) -> None:
    assert "Unsupported file type" in failure(
        run_job("detect_missing_values", b"a\n1\n", filename="data.txt")
    )
    assert "Columns not found" in failure(
        run_job("detect_missing_values", PEOPLE, columns=["zip"])
    )


# --- payload validation at submission ----------------------------------------


@pytest.mark.parametrize(
    ("job_type", "payload"),
    [
        ("process_csv", {}),
        ("process_csv", {"input_key": "k", "surprise": 1}),
        ("process_csv", {"input_key": "k", "column_types": {"a": "money"}}),
        ("detect_missing_values", {"input_key": "k", "clean": "fill"}),
    ],
    ids=["no-input-key", "unknown-field", "unknown-type", "fill-without-value"],
)
def test_invalid_payloads_are_rejected_at_submission(
    client: TestClient,
    key_headers: dict[str, str],
    job_type: str,
    payload: dict[str, Any],
) -> None:
    response = client.post(
        "/v1/jobs", json={"type": job_type, "payload": payload}, headers=key_headers
    )
    assert response.status_code == 422
