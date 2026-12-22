import logging
from typing import Any

from rapidq.db.session import SessionLocal
from rapidq.workers.maintenance import recover_stalled_jobs, resend_unenqueued_jobs

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def handler(event: dict[str, Any], context: Any) -> dict[str, int]:
    with SessionLocal() as db:
        recovered = recover_stalled_jobs(db)
        resent = resend_unenqueued_jobs(db)
    logger.info(
        "Maintenance: recovered %s stalled jobs, re-sent %s jobs", recovered, resent
    )
    return {"recovered_stalled": recovered, "resent_unenqueued": resent}
