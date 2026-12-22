import csv
import math
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.utils.exceptions import InvalidFileException

from rapidq.handlers.catalog import ColumnType, PermanentJobError

# Caps keep a hostile file (e.g. a zip bomb .xlsx) from running until the timeout
MAX_ROWS = 1_000_000
MAX_COLUMNS = 500
MISSING_TOKENS = frozenset({"", "na", "n/a", "null", "none", "nan"})
CSV_SAMPLE_BYTES = 64 * 1024

_INTEGER = re.compile(r"[+-]?\d+")
_NUMBER = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}([T ].+)?")
_BOOLEAN = frozenset({"true", "false", "yes", "no"})
# Most specific first: a column of whole numbers is "integer", not "number"
_TYPE_ORDER: tuple[ColumnType, ...] = ("integer", "number", "boolean", "date")

Row = tuple[int, list[str]]


@dataclass
class Table:
    header: list[str]
    # (row number as the user sees it in the file, cell values)
    rows: Iterator[Row]
    sheet: str | None = None
    sheets: list[str] | None = None


def is_missing(value: str) -> bool:
    return value.strip().lower() in MISSING_TOKENS


def value_types(value: str) -> set[ColumnType]:
    text = value.strip()
    types: set[ColumnType] = set()
    if _INTEGER.fullmatch(text):
        types.update(("integer", "number"))
    elif _NUMBER.fullmatch(text) and math.isfinite(float(text)):
        types.add("number")
    if text.lower() in _BOOLEAN:
        types.add("boolean")
    if _DATE.fullmatch(text):
        try:
            datetime.fromisoformat(text)
            types.add("date")
        except ValueError:
            pass
    return types


def _clean_header(raw: list[str]) -> list[str]:
    if len(raw) > MAX_COLUMNS:
        raise PermanentJobError(f"File has more than {MAX_COLUMNS} columns")
    header: list[str] = []
    for position, name in enumerate(raw, start=1):
        name = name.strip() or f"column_{position}"
        if name in header:
            raise PermanentJobError(f"Duplicate column name '{name}'")
        header.append(name)
    return header


def _capped(rows: Iterator[Row]) -> Iterator[Row]:
    for count, row in enumerate(rows, start=1):
        if count > MAX_ROWS:
            raise PermanentJobError(f"File has more than {MAX_ROWS:,} rows")
        yield row


def _start(
    rows: Iterator[Row], sheet: str | None = None, sheets: list[str] | None = None
) -> Table:
    for _, first in rows:
        return Table(_clean_header(first), _capped(rows), sheet, sheets)
    raise PermanentJobError("File is empty: no header row")


def _detect_delimiter(path: Path) -> str:
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as file:
        sample = file.read(CSV_SAMPLE_BYTES)
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        return ","


def _csv_rows(path: Path, delimiter: str) -> Iterator[Row]:
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.reader(file, delimiter=delimiter)
        try:
            for values in reader:
                if any(value.strip() for value in values):
                    yield reader.line_num, values
        except UnicodeDecodeError as exc:
            raise PermanentJobError("File is not valid UTF-8 text") from exc
        except csv.Error as exc:
            raise PermanentJobError(
                f"Malformed CSV near line {reader.line_num}: {exc}"
            ) from exc


def open_csv(path: Path, delimiter: str | None = None) -> Table:
    return _start(_csv_rows(path, delimiter or _detect_delimiter(path)))


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime) and value.time() == time(0):
        return value.date().isoformat()
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return str(value)


def _xlsx_rows(workbook: Any, sheet: Any) -> Iterator[Row]:
    try:
        for number, cells in enumerate(sheet.iter_rows(values_only=True), start=1):
            values = [_cell_text(cell) for cell in cells]
            # Excel keeps formatted-but-empty cells; drop them from the row's end
            while values and not values[-1].strip():
                values.pop()
            if values:
                yield number, values
    finally:
        workbook.close()


def open_xlsx(path: Path, sheet: str | None = None) -> Table:
    try:
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except (InvalidFileException, zipfile.BadZipFile, KeyError, OSError) as exc:
        raise PermanentJobError("File is not a valid .xlsx workbook") from exc
    names = list(workbook.sheetnames)
    if sheet is not None and sheet not in names:
        workbook.close()
        raise PermanentJobError(f"Sheet '{sheet}' not found; the workbook has {names}")
    chosen = sheet or names[0]
    table = _start(_xlsx_rows(workbook, workbook[chosen]), chosen, names)
    # Excel rows are only as long as their last filled cell, so pad short ones
    width = len(table.header)
    table.rows = (
        (n, values + [""] * (width - len(values))) for n, values in table.rows
    )
    return table


def open_by_extension(path: Path, sheet: str | None = None) -> Table:
    if path.suffix == ".csv":
        return open_csv(path)
    if path.suffix == ".xlsx":
        return open_xlsx(path, sheet)
    raise PermanentJobError("Unsupported file type: expected a .csv or .xlsx file")


@dataclass
class ErrorLog:
    limit: int
    count: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)

    def add(self, row: int, column: str | None, message: str) -> None:
        self.count += 1
        if len(self.items) < self.limit:
            self.items.append({"row": row, "column": column, "message": message})


@dataclass
class ColumnProfile:
    name: str
    filled: int = 0
    missing: int = 0
    candidates: set[ColumnType] = field(default_factory=lambda: set(_TYPE_ORDER))
    numbers: list[float] = field(default_factory=lambda: [math.inf, -math.inf])
    dates: list[str] = field(default_factory=list)
    examples: list[str] = field(default_factory=list)

    def add(self, value: str) -> None:
        if is_missing(value):
            self.missing += 1
            return
        self.filled += 1
        text = value.strip()
        types = value_types(text)
        self.candidates &= types
        if "number" in types:
            number = float(text)
            self.numbers = [min(self.numbers[0], number), max(self.numbers[1], number)]
        if "date" in types:
            self.dates = (
                [min(self.dates[0], text), max(self.dates[1], text)]
                if self.dates
                else [text, text]
            )
        if len(self.examples) < 3 and text not in self.examples:
            self.examples.append(text[:100])

    def inferred_type(self) -> str:
        if self.filled == 0:
            return "empty"
        return next((t for t in _TYPE_ORDER if t in self.candidates), "text")

    def summary(self) -> dict[str, Any]:
        kind = self.inferred_type()
        low: Any = None
        high: Any = None
        if kind in ("integer", "number"):
            low, high = self.numbers
            if kind == "integer":
                low, high = int(low), int(high)
        elif kind == "date":
            low, high = self.dates
        return {
            "name": self.name,
            "type": kind,
            "filled": self.filled,
            "missing": self.missing,
            "min": low,
            "max": high,
            "examples": self.examples,
        }
