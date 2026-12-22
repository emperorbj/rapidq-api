import logging
from typing import Any

from rapidq.db.session import SessionLocal
from rapidq.services.rate_limits import delete_old_windows
from rapidq.services.workers import delete_old_invocations
from rapidq.workers.maintenance import recover_stalled_jobs, resend_unenqueued_jobs

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def handler(event: dict[str, Any], context: Any) -> dict[str, int]:
    with SessionLocal() as db:
        recovered = recover_stalled_jobs(db)
        resent = resend_unenqueued_jobs(db)
        pruned = delete_old_invocations(db)
        pruned_windows = delete_old_windows(db)
    logger.info(
        "Maintenance: recovered %s stalled, re-sent %s, pruned %s invocations and %s rate windows",
        recovered,
        resent,
        pruned,
        pruned_windows,
    )
    return {
        "recovered_stalled": recovered,
        "resent_unenqueued": resent,
        "pruned_invocations": pruned,
        "pruned_rate_limit_windows": pruned_windows,
    }
