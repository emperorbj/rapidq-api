import csv
import tempfile
from pathlib import Path
from typing import Any

from rapidq.handlers.catalog import (
    DetectMissingValuesPayload,
    JobContext,
    PermanentJobError,
    ProcessCsvPayload,
    ProcessExcelPayload,
    TableCheckPayload,
)
from rapidq.handlers.files import download_input, upload_output
from rapidq.handlers.tabular import (
    ColumnProfile,
    ErrorLog,
    Table,
    is_missing,
    open_by_extension,
    open_csv,
    open_xlsx,
    value_types,
)


def _check_table(table: Table, payload: TableCheckPayload) -> dict[str, Any]:
    header = table.header
    errors = ErrorLog(payload.max_errors)
    for name in [*payload.required_columns, *payload.column_types]:
        if name not in header:
            errors.add(1, name, "Column is missing from the header")
    required = {header.index(n) for n in payload.required_columns if n in header}
    typed = {header.index(n): t for n, t in payload.column_types.items() if n in header}
    profiles = [ColumnProfile(name) for name in header]

    rows = 0
    for row_number, values in table.rows:
        rows += 1
        if len(values) != len(header):
            errors.add(
                row_number, None, f"Expected {len(header)} fields, found {len(values)}"
            )
            continue
        for index, value in enumerate(values):
            profiles[index].add(value)
            if is_missing(value):
                if index in required:
                    errors.add(row_number, header[index], "Required value is missing")
            elif index in typed and typed[index] not in value_types(value):
                errors.add(
                    row_number,
                    header[index],
                    f"Expected {typed[index]}, got '{value[:50]}'",
                )

    return {
        "rows": rows,
        "columns": [profile.summary() for profile in profiles],
        "valid": errors.count == 0,
        "error_count": errors.count,
        "errors": errors.items,
    }


def process_csv(payload: ProcessCsvPayload, ctx: JobContext) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as directory:
        path = download_input(ctx, payload.input_key, Path(directory))
        return _check_table(open_csv(path, payload.delimiter), payload)


def process_excel(payload: ProcessExcelPayload, ctx: JobContext) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as directory:
        path = download_input(ctx, payload.input_key, Path(directory))
        table = open_xlsx(path, payload.sheet)
        return {
            "sheet": table.sheet,
            "sheets": table.sheets,
            **_check_table(table, payload),
        }


def detect_missing_values(
    payload: DetectMissingValuesPayload, ctx: JobContext
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as directory:
        path = download_input(ctx, payload.input_key, Path(directory))
        table = open_by_extension(path, payload.sheet)
        header = table.header
        unknown = [name for name in payload.columns or [] if name not in header]
        if unknown:
            raise PermanentJobError(f"Columns not found in the file: {unknown}")
        checked = (
            [header.index(n) for n in payload.columns]
            if payload.columns
            else list(range(len(header)))
        )

        cleaned_path = Path(directory) / "cleaned.csv"
        missing_counts = dict.fromkeys(checked, 0)
        rows = rows_with_missing = 0
        listed: list[int] = []
        with cleaned_path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(header)
            for row_number, values in table.rows:
                rows += 1
                values = values + [""] * (len(header) - len(values))
                gaps = [i for i in checked if is_missing(values[i])]
                for index in gaps:
                    missing_counts[index] += 1
                if gaps:
                    rows_with_missing += 1
                    if len(listed) < payload.max_rows_listed:
                        listed.append(row_number)
                if payload.clean == "fill":
                    fill = payload.fill_value or ""
                    writer.writerow(
                        [fill if i in gaps else v for i, v in enumerate(values)]
                    )
                elif payload.clean == "drop_rows" and not gaps:
                    writer.writerow(values)

        result: dict[str, Any] = {
            "rows": rows,
            "rows_with_missing": rows_with_missing,
            "complete_rows": rows - rows_with_missing,
            "columns": [
                {
                    "name": header[i],
                    "missing": count,
                    "missing_percent": round(100 * count / rows, 2) if rows else 0.0,
                }
                for i, count in missing_counts.items()
            ],
            "rows_with_missing_listed": listed,
            "output_key": None,
        }
        if payload.clean != "none":
            result["output_key"] = upload_output(
                ctx, cleaned_path, "cleaned.csv", "text/csv"
            )
        return result
