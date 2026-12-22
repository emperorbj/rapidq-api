import json
import uuid
from functools import cache
from typing import TYPE_CHECKING

import boto3

from rapidq.core.config import get_settings
from rapidq.handlers.catalog import WorkerType
from rapidq.models import JobPriority

if TYPE_CHECKING:
    from mypy_boto3_sqs import SQSClient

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
