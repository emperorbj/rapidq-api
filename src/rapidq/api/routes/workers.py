from fastapi import APIRouter

from rapidq.api.deps import CurrentApiKey, DbSession
from rapidq.schemas.workers import WorkerTypeStatus
from rapidq.services import workers as worker_service

router = APIRouter(prefix="/v1/workers", tags=["workers"])


@router.get("")
def list_workers(_: CurrentApiKey, db: DbSession) -> list[WorkerTypeStatus]:
    # Platform-wide aggregates only: no job IDs or project data leave this endpoint
    return worker_service.worker_statuses(db)
