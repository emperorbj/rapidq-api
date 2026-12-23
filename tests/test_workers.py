from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from rapidq.models import JobStatus, WorkerInvocation
from rapidq.services.workers import delete_old_invocations
from tests.conftest import MakeJob


def add_invocation(
    db: Session, *, ago: timedelta, outcome: str | None, worker_type: str = "data"
) -> WorkerInvocation:
    started = datetime.now(UTC) - ago
    invocation = WorkerInvocation(
        worker_type=worker_type,
        request_id="req",
        started_at=started,
        finished_at=started + timedelta(seconds=1) if outcome else None,
        outcome=outcome,
    )
    db.add(invocation)
    db.commit()
    return invocation


def test_workers_endpoint_requires_an_api_key(client: TestClient) -> None:
    assert client.get("/v1/workers").status_code == 401


EMPTY_LANE = {"waiting": 0, "in_flight": 0, "delayed": 0}


def test_worker_type_with_no_history(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    response = client.get("/v1/workers", headers=key_headers)
    assert response.status_code == 200
    assert response.json() == [
        {
            "worker_type": worker_type,
            "last_seen_at": None,
            "running_jobs": 0,
            "invocations_last_hour": 0,
            "outcomes_last_hour": {},
            "queues": {lane: EMPTY_LANE for lane in ("high", "standard", "dlq")},
        }
        for worker_type in ("data", "documents", "images", "email")
    ]


def test_worker_status_summarises_recent_activity(
    client: TestClient, key_headers: dict[str, str], db: Session, make_job: MakeJob
) -> None:
    add_invocation(db, ago=timedelta(minutes=30), outcome="completed")
    add_invocation(db, ago=timedelta(minutes=20), outcome="completed")
    add_invocation(db, ago=timedelta(minutes=10), outcome="retrying")
    latest = add_invocation(db, ago=timedelta(seconds=5), outcome=None)
    add_invocation(db, ago=timedelta(hours=3), outcome="completed")
    make_job(status=JobStatus.ACTIVE)
    make_job(status=JobStatus.QUEUED)

    data, *others = client.get("/v1/workers", headers=key_headers).json()
    assert data["worker_type"] == "data"
    assert all(other["invocations_last_hour"] == 0 for other in others)
    assert datetime.fromisoformat(data["last_seen_at"]) == latest.started_at
    assert data["running_jobs"] == 1
    assert data["invocations_last_hour"] == 4
    assert data["outcomes_last_hour"] == {"completed": 2, "retrying": 1, "running": 1}


def test_old_invocation_records_are_pruned(db: Session) -> None:
    kept = add_invocation(db, ago=timedelta(days=6), outcome="completed")
    add_invocation(db, ago=timedelta(days=8), outcome="completed")
    assert delete_old_invocations(db) == 1
    assert [i.id for i in db.scalars(select(WorkerInvocation))] == [kept.id]
