import time
from typing import Any

from rapidq.handlers.catalog import Continuation, EchoPayload, JobContext

# Time left after a step to save the checkpoint
SAVE_MARGIN_SECONDS = 1.0


class EchoFailure(Exception):
    pass


def _sleep(seconds: float, ctx: JobContext) -> None:
    deadline = time.monotonic() + seconds
    while (remaining := deadline - time.monotonic()) > 0:
        ctx.raise_if_cancelled()
        time.sleep(min(1.0, remaining))


def run(payload: EchoPayload, ctx: JobContext) -> dict[str, Any] | Continuation:
    done = start = int((ctx.checkpoint or {}).get("completed_steps", 0))
    while done < payload.steps:
        # Always finish at least one step per run, so every run makes progress
        too_little_time = (
            ctx.remaining_seconds() < payload.sleep_seconds + SAVE_MARGIN_SECONDS
        )
        if done > start and too_little_time:
            return Continuation({"completed_steps": done})
        _sleep(payload.sleep_seconds, ctx)
        done += 1
    if payload.fail:
        raise EchoFailure("Echo job failed on request (fail=true)")
    return {
        "message": payload.message,
        "steps": payload.steps,
        "slept_seconds": payload.sleep_seconds * payload.steps,
    }
