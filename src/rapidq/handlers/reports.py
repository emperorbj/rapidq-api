import csv
import re
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape, letter
from reportlab.lib.styles import ParagraphStyle, PropertySet, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    Flowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from rapidq.handlers.catalog import (
    BillingPayload,
    CellValue,
    ExcelSheet,
    GenerateCsvReportPayload,
    GenerateExcelReportPayload,
    GenerateInvoicePayload,
    GeneratePdfReportPayload,
    GenerateReceiptPayload,
    JobContext,
    LineItem,
    Party,
)
from rapidq.handlers.files import upload_output

XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# Currencies whose amounts are not in hundredths (ISO 4217 minor units)
ZERO_DECIMAL_CURRENCIES = frozenset(
    {"JPY", "KRW", "VND", "CLP", "ISK", "UGX", "XAF", "XOF", "PYG", "RWF"}
)
THREE_DECIMAL_CURRENCIES = frozenset({"BHD", "KWD", "OMR", "JOD", "TND", "IQD", "LYD"})
# Cells spreadsheet apps would run as formulas (OWASP "CSV injection")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_PLAIN_NUMBER = re.compile(r"[+-]?\d+(\.\d+)?")
_MARGIN = 18 * mm

_styles = getSampleStyleSheet()
_body = _styles["BodyText"]
_small = ParagraphStyle("small", parent=_body, fontSize=8, leading=10)
_right = ParagraphStyle("right", parent=_body, alignment=2)
_heading_styles = {
    1: _styles["Heading1"],
    2: _styles["Heading2"],
    3: _styles["Heading3"],
}


def _cell_text(value: CellValue) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _markup(value: Any) -> str:
    # ReportLab reads <b>, <font> etc. as markup, so user text must be escaped
    return escape(str(value)).replace("\n", "<br/>")


def _paragraph(value: Any, style: PropertySet = _body) -> Paragraph:
    return Paragraph(_markup(value), style)


def _table(
    rows: list[list[Any]], widths: list[float] | None = None, header: bool = True
) -> Table:
    table = Table(rows, colWidths=widths, repeatRows=1 if header else 0)
    commands: list[Any] = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey),
    ]
    if header:
        commands.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E8EEF4")))
    table.setStyle(TableStyle(commands))
    return table


def _write_pdf(
    path: Path,
    story: list[Flowable],
    title: str,
    author: str | None,
    pagesize: tuple[float, float],
) -> int:
    def footer(canvas: Canvas, doc: SimpleDocTemplate) -> None:
        canvas.setFont("Helvetica", 8)
        canvas.drawRightString(pagesize[0] - _MARGIN, 10 * mm, f"Page {doc.page}")

    doc = SimpleDocTemplate(
        str(path),
        pagesize=pagesize,
        title=title,
        author=author or "",
        leftMargin=_MARGIN,
        rightMargin=_MARGIN,
        topMargin=_MARGIN,
        bottomMargin=_MARGIN,
    )
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return int(doc.page)


def _upload(
    ctx: JobContext, path: Path, content_type: str, **extra: Any
) -> dict[str, Any]:
    return {
        "output_key": upload_output(ctx, path, path.name, content_type),
        "size_bytes": path.stat().st_size,
        **extra,
    }


# --- generate_pdf_report -----------------------------------------------------


def generate_pdf_report(
    payload: GeneratePdfReportPayload, ctx: JobContext
) -> dict[str, Any]:
    pagesize = A4 if payload.page_size == "A4" else letter
    if payload.orientation == "landscape":
        pagesize = landscape(pagesize)
    story: list[Flowable] = [_paragraph(payload.title, _styles["Title"])]
    if payload.subtitle:
        story.append(_paragraph(payload.subtitle, _styles["Italic"]))
    for block in payload.blocks:
        if block.type == "heading":
            story.append(_paragraph(block.text, _heading_styles[block.level]))
        elif block.type == "paragraph":
            story.append(_paragraph(block.text))
        elif block.type == "table":
            rows = [[_paragraph(c, _small) for c in block.columns]]
            rows += [
                [_paragraph(_cell_text(v), _small) for v in row] for row in block.rows
            ]
            story.append(_table(rows))
        else:
            rows = [
                [_paragraph(i.label, _small), _paragraph(i.value, _small)]
                for i in block.items
            ]
            story.append(_table(rows, widths=[55 * mm, None], header=False))  # type: ignore[list-item]
        story.append(Spacer(1, 4 * mm))

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "report.pdf"
        pages = _write_pdf(path, story, payload.title, payload.author, pagesize)
        return _upload(ctx, path, "application/pdf", pages=pages)


# --- invoices and receipts ---------------------------------------------------


@dataclass(frozen=True)
class BillingLine:
    item: LineItem
    net: Decimal
    tax: Decimal


def _minor_unit(currency: str) -> Decimal:
    if currency in ZERO_DECIMAL_CURRENCIES:
        return Decimal(1)
    if currency in THREE_DECIMAL_CURRENCIES:
        return Decimal("0.001")
    return Decimal("0.01")


def billing_totals(payload: BillingPayload) -> dict[str, Any]:
    # Each line is rounded before summing, so the PDF's lines always add up to its totals
    unit = _minor_unit(payload.currency)
    lines: list[BillingLine] = []
    tax_by_rate: dict[Decimal, Decimal] = defaultdict(Decimal)
    for item in payload.items:
        net = (item.quantity * item.unit_price).quantize(unit, ROUND_HALF_UP)
        tax = (net * item.tax_rate_percent / 100).quantize(unit, ROUND_HALF_UP)
        tax_by_rate[item.tax_rate_percent] += tax
        lines.append(BillingLine(item, net, tax))
    subtotal = sum((line.net for line in lines), Decimal(0))
    tax_total = sum(tax_by_rate.values(), Decimal(0))
    return {
        "unit": unit,
        "lines": lines,
        "subtotal": subtotal,
        "tax_by_rate": dict(sorted(tax_by_rate.items())),
        "tax": tax_total,
        "total": subtotal + tax_total,
    }


def _money(amount: Decimal, unit: Decimal) -> str:
    places = -unit.as_tuple().exponent  # type: ignore[operator]
    return f"{amount:,.{places}f}"


def _number(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _party(label: str, party: Party) -> list[Flowable]:
    lines = [party.name, *party.address_lines]
    lines += [line for line in (party.email, party.phone) if line]
    if party.tax_id:
        lines.append(f"Tax ID: {party.tax_id}")
    return [
        Paragraph(f"<b>{_markup(label)}</b>", _small),
        _paragraph("\n".join(lines), _small),
    ]


def _billing_pdf(
    payload: BillingPayload,
    heading: str,
    facts: list[tuple[str, str]],
    extra: list[Flowable],
) -> tuple[list[Flowable], dict[str, Any]]:
    totals = billing_totals(payload)
    unit, currency = totals["unit"], payload.currency
    width = A4[0] - 2 * _MARGIN

    fact_rows = [
        [_paragraph(label, _small), _paragraph(value, _small)] for label, value in facts
    ]
    header = Table(
        [
            [
                [Paragraph(f"<b>{heading}</b>", _styles["Title"]), Table(fact_rows)],
                _party("From", payload.seller),
            ]
        ],
        colWidths=[width * 0.55, width * 0.45],
    )
    header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))

    item_rows: list[list[Any]] = [
        [
            _paragraph(h, _small)
            for h in (
                "Description",
                "Qty",
                "Unit price",
                "Tax %",
                f"Amount ({currency})",
            )
        ]
    ]
    for line in totals["lines"]:
        item = line.item
        item_rows.append(
            [
                _paragraph(item.description, _small),
                _paragraph(_number(item.quantity), _small),
                _paragraph(
                    _money(item.unit_price.quantize(unit, ROUND_HALF_UP), unit), _small
                ),
                _paragraph(_number(item.tax_rate_percent), _small),
                _paragraph(_money(line.net, unit), _small),
            ]
        )
    items = _table(
        item_rows,
        widths=[width * 0.46, width * 0.1, width * 0.16, width * 0.1, width * 0.18],
    )

    total_rows = [["Subtotal", _money(totals["subtotal"], unit)]]
    total_rows += [
        [f"Tax {_number(rate)}%", _money(tax, unit)]
        for rate, tax in totals["tax_by_rate"].items()
        if rate
    ]
    total_rows.append([f"Total ({currency})", _money(totals["total"], unit)])
    summary = Table(total_rows, colWidths=[width * 0.3, width * 0.2], hAlign="RIGHT")
    summary.setStyle(
        TableStyle(
            [
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                ("LINEABOVE", (0, -1), (-1, -1), 0.75, colors.black),
            ]
        )
    )

    story: list[Flowable] = [
        header,
        Spacer(1, 6 * mm),
        *_party("Bill to", payload.buyer),
        Spacer(1, 6 * mm),
        items,
        Spacer(1, 4 * mm),
        summary,
        Spacer(1, 6 * mm),
        *extra,
    ]
    if payload.notes:
        story += [Paragraph("<b>Notes</b>", _small), _paragraph(payload.notes, _small)]
    result_totals = {
        "currency": currency,
        "subtotal": _money(totals["subtotal"], unit).replace(",", ""),
        "tax": _money(totals["tax"], unit).replace(",", ""),
        "total": _money(totals["total"], unit).replace(",", ""),
    }
    return story, result_totals


def _render_billing(
    ctx: JobContext,
    payload: BillingPayload,
    filename: str,
    heading: str,
    facts: list[tuple[str, str]],
    extra: list[Flowable],
) -> dict[str, Any]:
    story, totals = _billing_pdf(payload, heading, facts, extra)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / filename
        pages = _write_pdf(
            path, story, f"{heading.title()} {payload.number}", payload.seller.name, A4
        )
        return _upload(ctx, path, "application/pdf", pages=pages, totals=totals)


def generate_invoice(
    payload: GenerateInvoicePayload, ctx: JobContext
) -> dict[str, Any]:
    facts = [
        ("Invoice no.", payload.number),
        ("Issue date", payload.issue_date.isoformat()),
    ]
    if payload.due_date:
        facts.append(("Due date", payload.due_date.isoformat()))
    extra: list[Flowable] = []
    if payload.payment_details:
        extra = [
            Paragraph("<b>Payment details</b>", _small),
            _paragraph(payload.payment_details, _small),
            Spacer(1, 4 * mm),
        ]
    return _render_billing(ctx, payload, "invoice.pdf", "INVOICE", facts, extra)


def generate_receipt(
    payload: GenerateReceiptPayload, ctx: JobContext
) -> dict[str, Any]:
    paid = payload.paid_at
    paid_text = (
        paid.isoformat(timespec="minutes")
        if isinstance(paid, datetime)
        else date.isoformat(paid)
    )
    facts = [
        ("Receipt no.", payload.number),
        ("Issue date", payload.issue_date.isoformat()),
        ("Paid on", paid_text),
        ("Payment method", payload.payment_method),
    ]
    stamp = ParagraphStyle(
        "paid", parent=_styles["Heading1"], textColor=colors.HexColor("#1B7F3B")
    )
    return _render_billing(
        ctx, payload, "receipt.pdf", "RECEIPT", facts, [Paragraph("PAID", stamp)]
    )


# --- generate_excel_report ---------------------------------------------------


def _write_sheet(sheet: Worksheet, spec: ExcelSheet) -> None:
    header_font, header_fill = Font(bold=True), PatternFill("solid", fgColor="E8EEF4")
    for column, name in enumerate(spec.columns, start=1):
        cell = sheet.cell(row=1, column=column, value=name)
        cell.font, cell.fill = header_font, header_fill
    for row_number, row in enumerate(spec.rows, start=2):
        for column, value in enumerate(row, start=1):
            cell = sheet.cell(row=row_number, column=column, value=value)
            # openpyxl would store "=..." text as a live formula; keep user text as text
            if isinstance(value, str) and value.startswith("="):
                cell.data_type = "s"
    sheet.freeze_panes = "A2"

    last_row = len(spec.rows) + 1
    letters = {
        name: get_column_letter(i) for i, name in enumerate(spec.columns, start=1)
    }
    if spec.totals and spec.rows:
        totals_row = last_row + 1
        if spec.columns[0] not in spec.totals:
            sheet.cell(row=totals_row, column=1, value="Total").font = header_font
        for name in spec.totals:
            letter_ = letters[name]
            cell = sheet[f"{letter_}{totals_row}"]
            cell.value = f"=SUM({letter_}2:{letter_}{last_row})"
            cell.font = header_font

    for name, letter_ in letters.items():
        index = spec.columns.index(name)
        longest = max([len(name), *(len(_cell_text(row[index])) for row in spec.rows)])
        sheet.column_dimensions[letter_].width = min(max(longest, 8), 60) + 2

    if spec.chart and spec.rows:
        chart = BarChart() if spec.chart.type == "bar" else LineChart()
        chart.title = spec.chart.title
        for name in spec.chart.value_columns:
            column = spec.columns.index(name) + 1
            chart.add_data(
                Reference(sheet, min_col=column, min_row=1, max_row=last_row),
                titles_from_data=True,
            )
        category = spec.columns.index(spec.chart.category_column) + 1
        chart.set_categories(
            Reference(sheet, min_col=category, min_row=2, max_row=last_row)
        )
        sheet.add_chart(chart, f"{get_column_letter(len(spec.columns) + 2)}2")


def generate_excel_report(
    payload: GenerateExcelReportPayload, ctx: JobContext
) -> dict[str, Any]:
    workbook = Workbook()
    if workbook.active is not None:
        workbook.remove(workbook.active)
    if payload.title:
        workbook.properties.title = payload.title
    for spec in payload.sheets:
        _write_sheet(workbook.create_sheet(spec.name), spec)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "report.xlsx"
        workbook.save(path)
        sheets = [
            {"name": spec.name, "rows": len(spec.rows)} for spec in payload.sheets
        ]
        return _upload(ctx, path, XLSX_TYPE, sheets=sheets)


# --- generate_csv_report -----------------------------------------------------


def _csv_value(value: CellValue, escape_formulas: bool) -> tuple[str, bool]:
    text = _cell_text(value)
    risky = (
        escape_formulas
        and isinstance(value, str)
        and text.startswith(_FORMULA_START)
        and not _PLAIN_NUMBER.fullmatch(text)
    )
    return ("'" + text, True) if risky else (text, False)


def generate_csv_report(
    payload: GenerateCsvReportPayload, ctx: JobContext
) -> dict[str, Any]:
    escaped = 0
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "report.csv"
        with path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file, delimiter=payload.delimiter)
            writer.writerow(payload.columns)
            for row in payload.rows:
                values = [_csv_value(value, payload.escape_formulas) for value in row]
                escaped += sum(changed for _, changed in values)
                writer.writerow([text for text, _ in values])
        return _upload(
            ctx,
            path,
            "text/csv; charset=utf-8",
            rows=len(payload.rows),
            escaped_cells=escaped,
        )
