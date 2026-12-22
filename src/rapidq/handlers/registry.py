from collections.abc import Callable
from typing import Any

from rapidq.handlers import echo
from rapidq.handlers.catalog import Continuation, JobContext

# Worker-only: keeps heavy handler libraries out of the API's imports
Handler = Callable[[Any, JobContext], dict[str, Any] | Continuation]

HANDLERS: dict[str, Handler] = {
    "echo": echo.run,
}
