import io
from typing import Any

import openpyxl
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy.orm import Session

from rapidq.models import Job, JobStatus
from rapidq.workers.runner import process_job
from tests.conftest import MakeJob, StoredObject

RunJob = Any

SELLER = {
    "name": "Acme Ltd",
    "address_lines": ["1 High St", "Accra"],
    "tax_id": "GH-123",
}
BUYER = {"name": "Grace Hopper", "email": "grace@example.com"}


@pytest.fixture
def run_job(db: Session, make_job: MakeJob, bucket: dict[str, StoredObject]) -> RunJob:
    def run(job_type: str, payload: dict[str, Any]) -> tuple[Job, StoredObject]:
        job = make_job(type=job_type, payload=payload)
        process_job(db, job.id, worker_id="w1")
        db.expire_all()
        stored = db.get(Job, job.id)
        assert stored is not None
        assert stored.status == JobStatus.COMPLETED, stored.attempt_history[-1].error
        assert stored.result is not None
        return stored, bucket[stored.result["output_key"]]

    return run


def pdf_text(output: StoredObject) -> str:
    assert output.content_type == "application/pdf"
    return "\n".join(
        page.extract_text() for page in PdfReader(io.BytesIO(output.body)).pages
    )


def billing(**overrides: Any) -> dict[str, Any]:
    return {
        "number": "INV-0042",
        "issue_date": "2026-12-01",
        "currency": "EUR",
        "seller": SELLER,
        "buyer": BUYER,
        "items": [
            {
                "description": "Consulting",
                "quantity": 2,
                "unit_price": "10.00",
                "tax_rate_percent": 20,
            },
            {"description": "Travel", "quantity": 1, "unit_price": "5.555"},
        ],
        **overrides,
    }


# --- generate_pdf_report -----------------------------------------------------


def test_pdf_report_renders_every_block_type(run_job: RunJob) -> None:
    job, output = run_job(
        "generate_pdf_report",
        {
            "title": "Q4 results",
            "subtitle": "Board pack",
            "author": "Finance",
            "blocks": [
                {"type": "heading", "text": "Summary", "level": 2},
                {"type": "paragraph", "text": "Revenue grew <b>12%</b> & costs fell."},
                {
                    "type": "table",
                    "columns": ["Region", "Sales"],
                    "rows": [["North", 120], ["South", None]],
                },
                {
                    "type": "key_values",
                    "items": [{"label": "Prepared by", "value": "Ada"}],
                },
            ],
        },
    )
    text = pdf_text(output)
    for expected in (
        "Q4 results",
        "Board pack",
        "Summary",
        "North",
        "120",
        "Prepared by",
        "Ada",
    ):
        assert expected in text
    assert "Revenue grew <b>12%</b> & costs fell." in text, (
        "user markup must be shown, not interpreted"
    )
    assert job.result is not None
    assert job.result["pages"] == 1
    assert job.result["output_key"].endswith(f"/{job.id}/report.pdf")
    assert PdfReader(io.BytesIO(output.body)).metadata.title == "Q4 results"  # type: ignore[union-attr]


def test_pdf_report_spreads_long_tables_over_pages_and_landscape_works(
    run_job: RunJob,
) -> None:
    rows = [[f"row {i}", i] for i in range(200)]
    job, output = run_job(
        "generate_pdf_report",
        {
            "title": "Long",
            "orientation": "landscape",
            "blocks": [{"type": "table", "columns": ["Name", "N"], "rows": rows}],
        },
    )
    reader = PdfReader(io.BytesIO(output.body))
    assert job.result is not None
    assert job.result["pages"] == len(reader.pages) > 1
    box = reader.pages[0].mediabox
    assert float(box.width) > float(box.height)
    assert "Page 2" in reader.pages[1].extract_text()


# --- invoices and receipts ---------------------------------------------------


def test_invoice_totals_are_calculated_and_rounded_per_line(run_job: RunJob) -> None:
    job, output = run_job(
        "generate_invoice",
        billing(due_date="2026-12-31", payment_details="IBAN GB00 0000"),
    )
    assert job.result is not None
    # 2 x 10.00 = 20.00 (+4.00 tax at 20%); 5.555 rounds half-up to 5.56
    assert job.result["totals"] == {
        "currency": "EUR",
        "subtotal": "25.56",
        "tax": "4.00",
        "total": "29.56",
    }
    text = pdf_text(output)
    for expected in (
        "INVOICE",
        "INV-0042",
        "2026-12-31",
        "Acme Ltd",
        "Grace Hopper",
        "Tax ID: GH-123",
        "Consulting",
        "Tax 20%",
        "29.56",
        "IBAN GB00 0000",
    ):
        assert expected in text, expected


def test_zero_and_three_decimal_currencies_round_to_their_minor_unit(
    run_job: RunJob,
) -> None:
    yen, _ = run_job(
        "generate_invoice",
        billing(
            currency="JPY",
            items=[{"description": "Item", "quantity": 1, "unit_price": "1000.5"}],
        ),
    )
    assert yen.result is not None
    assert yen.result["totals"]["total"] == "1001"
    dinar, _ = run_job(
        "generate_invoice",
        billing(
            currency="KWD",
            items=[{"description": "Item", "quantity": 3, "unit_price": "0.3335"}],
        ),
    )
    assert dinar.result is not None
    assert dinar.result["totals"]["total"] == "1.001"


def test_receipt_is_marked_paid(run_job: RunJob) -> None:
    job, output = run_job(
        "generate_receipt",
        billing(number="RCT-7", paid_at="2026-12-02T14:30:00Z", payment_method="Card"),
    )
    text = pdf_text(output)
    for expected in ("RECEIPT", "RCT-7", "PAID", "Card", "2026-12-02T14:30"):
        assert expected in text, expected
    assert job.result is not None
    assert job.result["output_key"].endswith("/receipt.pdf")


# --- generate_excel_report ---------------------------------------------------


def test_excel_report_has_styles_totals_and_a_chart(run_job: RunJob) -> None:
    job, output = run_job(
        "generate_excel_report",
        {
            "title": "Sales",
            "sheets": [
                {
                    "name": "By region",
                    "columns": ["Region", "Units", "Revenue"],
                    "rows": [
                        ["North", 10, 120.5],
                        ["South", 4, 80],
                        ["=cmd|' /C calc'!A0", 1, 1],
                    ],
                    "totals": ["Units", "Revenue"],
                    "chart": {
                        "type": "bar",
                        "title": "Revenue",
                        "category_column": "Region",
                        "value_columns": ["Revenue"],
                    },
                },
                {"name": "Notes", "columns": ["Note"], "rows": [["ok"]]},
            ],
        },
    )
    assert job.result is not None
    assert job.result["sheets"] == [
        {"name": "By region", "rows": 3},
        {"name": "Notes", "rows": 1},
    ]
    assert output.content_type.startswith("application/vnd.openxmlformats")

    workbook = openpyxl.load_workbook(io.BytesIO(output.body))
    assert workbook.sheetnames == ["By region", "Notes"]
    assert workbook.properties.title == "Sales"
    sheet = workbook["By region"]
    assert sheet["A1"].font.bold and sheet.freeze_panes == "A2"
    assert (sheet["B2"].value, sheet["C2"].value) == (10, 120.5)
    assert (sheet["A5"].value, sheet["B5"].value, sheet["C5"].value) == (
        "Total",
        "=SUM(B2:B4)",
        "=SUM(C2:C4)",
    )
    assert sheet["A4"].data_type == "s", (
        "user text that looks like a formula stays text"
    )
    assert len(sheet._charts) == 1  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("sheet", "message"),
    [
        ({"name": "a/b", "columns": ["x"], "rows": []}, "name"),
        ({"name": "s", "columns": ["x"], "rows": [[1, 2]]}, "row 1 has 2 values"),
        (
            {"name": "s", "columns": ["x"], "rows": [], "totals": ["y"]},
            "unknown columns",
        ),
    ],
    ids=["bad-sheet-name", "ragged-row", "unknown-total-column"],
)
def test_bad_excel_payloads_are_rejected_at_submission(
    client: TestClient, key_headers: dict[str, str], sheet: dict[str, Any], message: str
) -> None:
    response = client.post(
        "/v1/jobs",
        json={"type": "generate_excel_report", "payload": {"sheets": [sheet]}},
        headers=key_headers,
    )
    assert response.status_code == 422
    assert message in response.text


# --- generate_csv_report -----------------------------------------------------


def test_csv_report_escapes_formula_cells_but_not_numbers(run_job: RunJob) -> None:
    job, output = run_job(
        "generate_csv_report",
        {
            "columns": ["name", "balance", "note"],
            "rows": [
                ["Ada", -5, "-12.5"],
                ['=HYPERLINK("http://evil")', 0, "@SUM(A1)"],
                ["Bo", None, True],
            ],
            "delimiter": ";",
        },
    )
    assert job.result is not None
    assert (job.result["rows"], job.result["escaped_cells"]) == (3, 2)
    assert output.body.decode().splitlines() == [
        "name;balance;note",
        "Ada;-5;-12.5",
        # The quotes inside the cell make csv wrap the whole cell in quotes
        '"\'=HYPERLINK(""http://evil"")";0;\'@SUM(A1)',
        "Bo;;true",
    ]


def test_formula_escaping_can_be_turned_off(run_job: RunJob) -> None:
    _, output = run_job(
        "generate_csv_report",
        {"columns": ["f"], "rows": [["=1+1"]], "escape_formulas": False},
    )
    assert output.body.decode().splitlines() == ["f", "=1+1"]


def test_invoice_with_due_date_before_issue_date_is_rejected(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    response = client.post(
        "/v1/jobs",
        json={"type": "generate_invoice", "payload": billing(due_date="2026-11-01")},
        headers=key_headers,
    )
    assert response.status_code == 422
    assert "due_date must not be before issue_date" in response.text
