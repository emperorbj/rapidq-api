import json
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from typing import TYPE_CHECKING, cast, get_args

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from rapidq.core.config import get_settings
from rapidq.handlers.catalog import WorkerType
from rapidq.models import JobPriority

if TYPE_CHECKING:
    from mypy_boto3_sqs import SQSClient

logger = logging.getLogger(__name__)

HIGH_LANE_PRIORITIES = (JobPriority.CRITICAL, JobPriority.HIGH)
# SQS cannot hold a message back for longer than 15 minutes
MAX_DELAY_SECONDS = 900


class QueueNotConfiguredError(RuntimeError):
    pass


@cache
def _sqs_client() -> "SQSClient":
    settings = get_settings()
    session = boto3.Session(
        profile_name=settings.aws_profile, region_name=settings.aws_region
    )
    return session.client("sqs")


def queue_name(worker_type: WorkerType, priority: JobPriority) -> str:
    # SQS has no priorities, so each worker type gets a high and a standard lane (PRD FR-6)
    lane = "high" if priority in HIGH_LANE_PRIORITIES else "standard"
    return f"{worker_type}-{lane}"


def send_job_message(
    job_id: uuid.UUID,
    worker_type: WorkerType,
    priority: JobPriority,
    delay_seconds: int = 0,
) -> None:
    prefix = get_settings().sqs_queue_url_prefix
    if not prefix:
        raise QueueNotConfiguredError("SQS_QUEUE_URL_PREFIX is not configured")
    _sqs_client().send_message(
        QueueUrl=prefix + queue_name(worker_type, priority),
        MessageBody=json.dumps({"job_id": str(job_id)}),
        DelaySeconds=delay_seconds,
    )


DEPTH_ATTRIBUTES = {
    "ApproximateNumberOfMessages": "waiting",
    "ApproximateNumberOfMessagesNotVisible": "in_flight",
    "ApproximateNumberOfMessagesDelayed": "delayed",
}
# Dashboards poll often; caching keeps SQS requests inside the free tier
DEPTH_CACHE_SECONDS = 30
_depth_cache: tuple[float, dict[str, dict[str, int] | None]] | None = None


def _depth(prefix: str, name: str) -> dict[str, int] | None:
    try:
        response = _sqs_client().get_queue_attributes(
            QueueUrl=prefix + name, AttributeNames=["All"]
        )
    except (BotoCoreError, ClientError) as exc:
        logger.warning("Could not read depth of queue %s: %s", name, exc)
        return None
    attributes = cast(dict[str, str], response["Attributes"])
    return {
        label: int(attributes.get(key, 0)) for key, label in DEPTH_ATTRIBUTES.items()
    }


def queue_depths() -> dict[str, dict[str, int] | None]:
    """Approximate message counts per queue name, e.g. 'email-dlq'; None if unreadable."""
    global _depth_cache
    if _depth_cache and time.monotonic() - _depth_cache[0] < DEPTH_CACHE_SECONDS:
        return _depth_cache[1]
    prefix = get_settings().sqs_queue_url_prefix
    if not prefix:
        raise QueueNotConfiguredError("SQS_QUEUE_URL_PREFIX is not configured")
    names = [
        f"{worker_type}-{lane}"
        for worker_type in get_args(WorkerType)
        for lane in ("high", "standard", "dlq")
    ]
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        depths = dict(
            zip(names, pool.map(lambda n: _depth(prefix, n), names), strict=True)
        )
    _depth_cache = (time.monotonic(), depths)
    return depths
