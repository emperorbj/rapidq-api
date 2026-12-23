import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from rapidq.models import Job, JobAttempt, JobStatus
from rapidq.services.metrics import project_metrics
from tests.conftest import LoginAs, MakeJob, QueueDepths, make_api_key

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


def finished_job(
    db: Session,
    make_job: MakeJob,
    status: JobStatus,
    *,
    ago: timedelta,
    run_seconds: list[float],
    job_type: str = "echo",
) -> Job:
    completed_at = NOW - ago
    job = make_job(
        type=job_type,
        status=status,
        created_at=completed_at - timedelta(minutes=1),
        completed_at=completed_at,
    )
    for i, seconds in enumerate(run_seconds, start=1):
        started = completed_at - timedelta(seconds=sum(run_seconds[i - 1 :]))
        db.add(
            JobAttempt(
                job_id=job.id,
                attempt_no=i,
                worker_id="w",
                started_at=started,
                finished_at=started + timedelta(seconds=seconds),
            )
        )
    db.commit()
    return job


def test_metrics_count_rates_run_time_and_timeline(
    db: Session, make_job: MakeJob
) -> None:
    # A retried job's run time is the sum of its attempts
    finished_job(
        db, make_job, JobStatus.COMPLETED, ago=timedelta(minutes=10), run_seconds=[2, 4]
    )
    finished_job(
        db, make_job, JobStatus.COMPLETED, ago=timedelta(minutes=10), run_seconds=[3]
    )
    finished_job(
        db,
        make_job,
        JobStatus.COMPLETED,
        ago=timedelta(hours=3),
        run_seconds=[9],
        job_type="send_email",
    )
    finished_job(
        db, make_job, JobStatus.DEAD, ago=timedelta(hours=3), run_seconds=[1, 1, 1]
    )
    finished_job(
        db,
        make_job,
        JobStatus.CANCELLED,
        ago=timedelta(hours=1, minutes=1),
        run_seconds=[],
    )
    # Outside the 24h window
    old = finished_job(
        db, make_job, JobStatus.FAILED, ago=timedelta(days=2), run_seconds=[1]
    )
    make_job(status=JobStatus.QUEUED, created_at=NOW - timedelta(minutes=1))
    make_job(status=JobStatus.ACTIVE, created_at=NOW - timedelta(minutes=2))

    metrics = project_metrics(db, old.project_id, "24h", now=NOW)

    assert metrics.submitted == 7
    assert metrics.finished == {"completed": 3, "failed": 0, "dead": 1, "cancelled": 1}
    assert metrics.failure_rate == 0.25
    assert metrics.completed_per_minute == round(3 / 1440, 3)
    assert metrics.avg_run_seconds == 6.0
    assert metrics.p95_run_seconds == pytest.approx(8.7)
    assert metrics.current == {"queued": 1, "retrying": 0, "active": 1}
    assert [
        (t.type, t.completed, t.failed, t.avg_run_seconds) for t in metrics.by_type
    ] == [
        ("echo", 2, 1, 4.5),
        ("send_email", 1, 0, 9.0),
    ]
    assert len(metrics.timeline) == 25
    assert metrics.timeline[0].start == datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    by_hour = {
        b.start.hour: (b.completed, b.failed)
        for b in metrics.timeline
        if b.completed or b.failed
    }
    assert by_hour == {9: (1, 1), 11: (2, 0)}


def test_metrics_with_no_jobs(db: Session, make_job: MakeJob) -> None:
    project_id = make_job().project_id
    db.query(Job).filter(Job.project_id == project_id).delete()
    db.commit()

    metrics = project_metrics(db, project_id, "1h", now=NOW)

    assert (metrics.submitted, metrics.failure_rate, metrics.avg_run_seconds) == (
        0,
        None,
        None,
    )
    assert metrics.completed_per_minute == 0
    assert [b.start.minute for b in metrics.timeline] == list(range(0, 60, 5)) + [0]
    assert all(b.completed == b.failed == 0 for b in metrics.timeline)


@pytest.fixture
def project(client: TestClient, auth_headers: dict[str, str]) -> dict[str, Any]:
    response = client.post(
        "/v1/projects", json={"name": "Dashboard"}, headers=auth_headers
    )
    project_id = response.json()["data"]["id"]
    key = client.post(
        f"/v1/projects/{project_id}/api-keys", json={"name": "ci"}, headers=auth_headers
    )
    return {"id": project_id, "key_headers": {"X-API-Key": key.json()["data"]["key"]}}


def submit(client: TestClient, project: dict[str, Any], message: str = "hi") -> str:
    response = client.post(
        "/v1/jobs",
        json={"type": "echo", "payload": {"message": message}},
        headers=project["key_headers"],
    )
    job_id: str = response.json()["data"]["id"]
    return job_id


def test_owner_lists_views_cancels_and_retries_jobs(
    client: TestClient,
    db: Session,
    auth_headers: dict[str, str],
    project: dict[str, Any],
) -> None:
    base = f"/v1/projects/{project['id']}/jobs"
    first, second = submit(client, project, "one"), submit(client, project, "two")

    page = client.get(base, params={"limit": 1}, headers=auth_headers).json()
    assert [j["id"] for j in page["items"]] == [second]
    rest = client.get(
        base, params={"cursor": page["next_cursor"]}, headers=auth_headers
    ).json()
    assert [j["id"] for j in rest["items"]] == [first]

    detail = client.get(f"{base}/{first}", headers=auth_headers).json()
    assert detail["payload"]["message"] == "one"

    cancel = client.post(f"{base}/{first}/cancel", headers=auth_headers)
    assert cancel.json()["message"] == "Job cancelled. It will not be processed."
    assert cancel.json()["data"]["status"] == "cancelled"

    job = db.get(Job, uuid.UUID(second))
    assert job is not None
    job.status = JobStatus.DEAD
    db.commit()
    retry = client.post(f"{base}/{second}/retry", headers=auth_headers)
    assert retry.status_code == 200
    assert retry.json()["data"]["status"] == "queued"

    dead = client.get(base, params={"status": "dead"}, headers=auth_headers).json()
    assert dead["items"] == []


def test_owner_sees_project_metrics(
    client: TestClient, auth_headers: dict[str, str], project: dict[str, Any]
) -> None:
    submit(client, project)
    response = client.get(
        f"/v1/projects/{project['id']}/metrics",
        params={"window": "7d"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["window"], body["submitted"], body["current"]["queued"]) == (
        "7d",
        1,
        1,
    )
    assert len(body["timeline"]) == 8

    by_key = client.get("/v1/metrics", headers=project["key_headers"])
    assert by_key.json()["submitted"] == 1
    bad_window = client.get(
        "/v1/metrics", params={"window": "1y"}, headers=project["key_headers"]
    )
    assert bad_window.status_code == 422


def test_other_users_cannot_see_the_project(
    client: TestClient, login_as: LoginAs, project: dict[str, Any]
) -> None:
    job_id = submit(client, project)
    intruder = login_as("intruder@example.com")
    for method, path in [
        ("GET", "/jobs"),
        ("GET", f"/jobs/{job_id}"),
        ("POST", f"/jobs/{job_id}/cancel"),
        ("POST", f"/jobs/{job_id}/retry"),
        ("GET", "/metrics"),
    ]:
        response = client.request(
            method, f"/v1/projects/{project['id']}{path}", headers=intruder
        )
        assert response.status_code == 404, path
        assert response.json()["detail"] == "Project not found"


def test_job_from_another_project_is_not_found(
    client: TestClient, auth_headers: dict[str, str], project: dict[str, Any]
) -> None:
    other_key = make_api_key(client, auth_headers, "Other")
    other_job = client.post(
        "/v1/jobs",
        json={"type": "echo", "payload": {"message": "x"}},
        headers=other_key,
    )
    response = client.get(
        f"/v1/projects/{project['id']}/jobs/{other_job.json()['data']['id']}",
        headers=auth_headers,
    )
    assert response.status_code == 404


def test_dashboard_routes_need_a_verified_login(
    client: TestClient, project: dict[str, Any]
) -> None:
    assert client.get(f"/v1/projects/{project['id']}/jobs").status_code == 401
    # An API key is not a login
    response = client.get(
        f"/v1/projects/{project['id']}/jobs", headers=project["key_headers"]
    )
    assert response.status_code == 401


def test_workers_accepts_login_or_api_key(
    client: TestClient,
    auth_headers: dict[str, str],
    project: dict[str, Any],
    queue_depths: QueueDepths,
) -> None:
    queue_depths["email-dlq"] = {"waiting": 2, "in_flight": 0, "delayed": 0}
    queue_depths["email-high"] = None

    for headers in (auth_headers, project["key_headers"]):
        response = client.get("/v1/workers", headers=headers)
        assert response.status_code == 200
        email = next(w for w in response.json() if w["worker_type"] == "email")
        assert email["queues"]["dlq"]["waiting"] == 2
        assert email["queues"]["high"] is None
    assert client.get("/v1/workers").status_code == 401


def test_cors_rejects_unknown_origins(client: TestClient) -> None:
    response = client.options(
        "/v1/workers",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in response.headers
