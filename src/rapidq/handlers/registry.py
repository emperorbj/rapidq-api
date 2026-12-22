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
