from fastapi import APIRouter

from rapidq.api.deps import CurrentApiKey, DbSession
from rapidq.schemas.metrics import MetricsWindow, ProjectMetrics
from rapidq.services import metrics as metrics_service

router = APIRouter(prefix="/v1/metrics", tags=["metrics"])


@router.get("")
def get_metrics(
    api_key: CurrentApiKey, db: DbSession, window: MetricsWindow = "24h"
) -> ProjectMetrics:
    return metrics_service.project_metrics(db, api_key.project_id, window)
