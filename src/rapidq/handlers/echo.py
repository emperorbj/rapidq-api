import time
from typing import Any

from rapidq.handlers.catalog import EchoPayload, JobContext


class EchoFailure(Exception):
    pass


def run(payload: EchoPayload, ctx: JobContext) -> dict[str, Any]:
    deadline = time.monotonic() + payload.sleep_seconds
    while (remaining := deadline - time.monotonic()) > 0:
        ctx.raise_if_cancelled()
        time.sleep(min(1.0, remaining))
    if payload.fail:
        raise EchoFailure("Echo job failed on request (fail=true)")
    return {"message": payload.message, "slept_seconds": payload.sleep_seconds}
