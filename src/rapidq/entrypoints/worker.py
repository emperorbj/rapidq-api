import json
import logging
import uuid
from typing import Any

from sqlalchemy.orm import Session

from rapidq.core.config import get_settings
from rapidq.db.session import SessionLocal
from rapidq.services.workers import finish_invocation, start_invocation
from rapidq.workers.runner import process_job

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _remaining_seconds(context: Any) -> float | None:
    get_remaining = getattr(context, "get_remaining_time_in_millis", None)
    return get_remaining() / 1000 if get_remaining else None


def _process_record(db: Session, record: dict[str, Any], context: Any) -> str:
    job_id = uuid.UUID(json.loads(record["body"])["job_id"])
    invocation_id = start_invocation(db, get_settings().worker_type, context, job_id)
    outcome = "error"
    try:
        outcome = process_job(
            db,
            job_id,
            worker_id=context.aws_request_id,
            remaining_seconds=_remaining_seconds(context),
        )
    except Exception:
        # Clear the failed transaction so the invocation can still be closed
        db.rollback()
        raise
    finally:
        finish_invocation(db, invocation_id, outcome)
    return outcome


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    # Partial batch response: only failed messages return to the queue (and on to the DLQ)
    failures: list[dict[str, str]] = []
    for record in event["Records"]:
        message_id = record["messageId"]
        try:
            with SessionLocal() as db:
                outcome = _process_record(db, record, context)
            logger.info("Message %s: %s", message_id, outcome)
        except Exception:
            logger.exception("Message %s could not be processed", message_id)
            failures.append({"itemIdentifier": message_id})
    return {"batchItemFailures": failures}
