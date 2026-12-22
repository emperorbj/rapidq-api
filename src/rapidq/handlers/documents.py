import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from rapidq.handlers.catalog import (
    ExtractDocumentMetadataPayload,
    ExtractDocumentTextPayload,
    JobContext,
    PermanentJobError,
)
from rapidq.handlers.files import download_input, upload_output

# Caps how much of a hostile or huge PDF a single job will parse
MAX_PAGES = 1000
PREVIEW_CHARACTERS = 500
# Form feed: the conventional page separator in plain-text exports
PAGE_BREAK = "\f"


def _require_pdf(path: Path) -> None:
    # Real file type from its first bytes, not its name
    with path.open("rb") as file:
        if b"%PDF-" not in file.read(1024):
            raise PermanentJobError("File is not a PDF")


def _open_pdf(path: Path) -> tuple[PdfReader, bool]:
    # Returns the reader and whether its content opens without a password
    try:
        reader = PdfReader(path)
        # Many "encrypted" PDFs only restrict printing and open with an empty password
        readable = not reader.is_encrypted or bool(reader.decrypt(""))
        if readable:
            len(reader.pages)
    except PdfReadError as exc:
        raise PermanentJobError("PDF is damaged or unreadable") from exc
    return reader, readable


def extract_document_text(
    payload: ExtractDocumentTextPayload, ctx: JobContext
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as directory:
        path = download_input(ctx, payload.input_key, Path(directory))
        _require_pdf(path)
        reader, readable = _open_pdf(path)
        if not readable:
            raise PermanentJobError("PDF is password-protected")
        page_count = len(reader.pages)
        first = payload.first_page or 1
        last = min(payload.last_page or page_count, page_count)
        if first > page_count:
            raise PermanentJobError(
                f"first_page {first} is past the last page ({page_count})"
            )
        if last - first + 1 > MAX_PAGES:
            raise PermanentJobError(
                f"At most {MAX_PAGES} pages per job; use first_page and last_page"
            )

        mode: Literal["plain", "layout"] = "layout" if payload.layout else "plain"
        texts: list[str] = []
        for number in range(first, last + 1):
            # Cancellation is checked every 10 pages, since each check is a database query
            if number % 10 == 0:
                ctx.raise_if_cancelled()
            try:
                texts.append(
                    reader.pages[number - 1].extract_text(extraction_mode=mode).strip()
                )
            except PdfReadError as exc:
                raise PermanentJobError(
                    f"Page {number} is damaged or unreadable"
                ) from exc

        output = Path(directory) / "text.txt"
        full_text = PAGE_BREAK.join(texts)
        output.write_text(full_text, encoding="utf-8")
        return {
            "page_count": page_count,
            "pages": {"first": first, "last": last},
            "characters": sum(len(text) for text in texts),
            "characters_per_page": [len(text) for text in texts],
            # Usually scanned images: digital-PDF extraction finds no text on them
            "pages_without_text": [
                first + i for i, text in enumerate(texts) if not text
            ],
            "preview": full_text[:PREVIEW_CHARACTERS],
            "output_key": upload_output(
                ctx, output, "text.txt", "text/plain; charset=utf-8"
            ),
        }


def _date(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def extract_document_metadata(
    payload: ExtractDocumentMetadataPayload, ctx: JobContext
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as directory:
        path = download_input(ctx, payload.input_key, Path(directory))
        _require_pdf(path)
        reader, readable = _open_pdf(path)
        version = reader.pdf_header.removeprefix("%PDF-")
        if not readable:
            return {"encrypted": True, "readable": False, "pdf_version": version}
        try:
            info = reader.metadata
            first_page = reader.pages[0] if reader.pages else None
            return {
                "encrypted": reader.is_encrypted,
                "readable": True,
                "pdf_version": version,
                "page_count": len(reader.pages),
                "title": info.title if info else None,
                "author": info.author if info else None,
                "subject": info.subject if info else None,
                "creator": info.creator if info else None,
                "producer": info.producer if info else None,
                "created": _date(info.creation_date) if info else None,
                "modified": _date(info.modification_date) if info else None,
                "first_page_size_points": (
                    {
                        "width": round(float(first_page.mediabox.width), 2),
                        "height": round(float(first_page.mediabox.height), 2),
                    }
                    if first_page
                    else None
                ),
                "has_form_fields": bool(reader.get_fields()),
            }
        except PdfReadError as exc:
            raise PermanentJobError("PDF is damaged or unreadable") from exc
