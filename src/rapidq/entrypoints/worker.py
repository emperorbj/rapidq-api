import json
import logging
import uuid
from typing import Any

from rapidq.db.session import SessionLocal
from rapidq.workers.runner import process_job

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _remaining_seconds(context: Any) -> float | None:
    get_remaining = getattr(context, "get_remaining_time_in_millis", None)
    return get_remaining() / 1000 if get_remaining else None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    # Partial batch response: only failed messages return to the queue (and on to the DLQ)
    failures: list[dict[str, str]] = []
    for record in event["Records"]:
        message_id = record["messageId"]
        try:
            job_id = uuid.UUID(json.loads(record["body"])["job_id"])
            with SessionLocal() as db:
                outcome = process_job(
                    db,
                    job_id,
                    worker_id=context.aws_request_id,
                    remaining_seconds=_remaining_seconds(context),
                )
            logger.info("Message %s for job %s: %s", message_id, job_id, outcome)
        except Exception:
            logger.exception("Message %s could not be processed", message_id)
            failures.append({"itemIdentifier": message_id})
    return {"batchItemFailures": failures}
