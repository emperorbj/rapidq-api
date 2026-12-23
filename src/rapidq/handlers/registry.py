from collections.abc import Callable
from importlib import import_module
from typing import Any, cast

from rapidq.handlers.catalog import Continuation, JobContext

Handler = Callable[[Any, JobContext], dict[str, Any] | Continuation]

# "module:function"; imported on first use so each worker's zip only needs its own libraries
HANDLER_PATHS: dict[str, str] = {
    "echo": "rapidq.handlers.echo:run",
    "process_csv": "rapidq.handlers.data:process_csv",
    "process_excel": "rapidq.handlers.data:process_excel",
    "detect_missing_values": "rapidq.handlers.data:detect_missing_values",
    "extract_document_text": "rapidq.handlers.documents:extract_document_text",
    "extract_document_metadata": "rapidq.handlers.documents:extract_document_metadata",
    "generate_pdf_report": "rapidq.handlers.reports:generate_pdf_report",
    "generate_invoice": "rapidq.handlers.reports:generate_invoice",
    "generate_receipt": "rapidq.handlers.reports:generate_receipt",
    "generate_excel_report": "rapidq.handlers.reports:generate_excel_report",
    "generate_csv_report": "rapidq.handlers.reports:generate_csv_report",
    "generate_word_document": "rapidq.handlers.word:generate_word_document",
    "generate_offer_letter": "rapidq.handlers.word:generate_offer_letter",
    "generate_employment_contract": "rapidq.handlers.word:generate_employment_contract",
    "resize_image": "rapidq.handlers.images:resize_image",
    "compress_image": "rapidq.handlers.images:compress_image",
    "convert_image": "rapidq.handlers.images:convert_image",
    "generate_thumbnail": "rapidq.handlers.images:generate_thumbnail",
    "send_email": "rapidq.handlers.email:send_email",
    "send_bulk_email": "rapidq.handlers.email:send_bulk_email",
}

# Loaded handlers; tests put stand-ins here
HANDLERS: dict[str, Handler] = {}


def get_handler(job_type: str) -> Handler | None:
    if job_type not in HANDLERS:
        path = HANDLER_PATHS.get(job_type)
        if path is None:
            return None
        module, function = path.split(":")
        HANDLERS[job_type] = cast(Handler, getattr(import_module(module), function))
    return HANDLERS[job_type]
