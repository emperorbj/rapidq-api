import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from rapidq.aws import sqs
from rapidq.models import ApiKey, Job, JobPriority, JobStatus
from rapidq.schemas.jobs import MAX_PAYLOAD_BYTES
from tests.conftest import LoginAs

ECHO = {"type": "echo", "payload": {"message": "hello"}}


def make_api_key(
    client: TestClient, user_headers: dict[str, str], name: str
) -> dict[str, str]:
    project = client.post("/v1/projects", json={"name": name}, headers=user_headers)
    project_id = project.json()["data"]["id"]
    key = client.post(
        f"/v1/projects/{project_id}/api-keys", json={"name": "ci"}, headers=user_headers
    )
    return {"X-API-Key": key.json()["data"]["key"]}


@pytest.fixture
def key_headers(client: TestClient, auth_headers: dict[str, str]) -> dict[str, str]:
    return make_api_key(client, auth_headers, "Billing")


def submit(
    client: TestClient, headers: dict[str, str], **overrides: Any
) -> dict[str, Any]:
    response = client.post("/v1/jobs", json={**ECHO, **overrides}, headers=headers)
    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()["data"]
    return body


def test_submit_applies_catalog_defaults(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    response = client.post("/v1/jobs", json=ECHO, headers=key_headers)
    assert response.status_code == 202
    assert "queued" in response.json()["message"]
    job = response.json()["data"]
    assert job["status"] == "queued"
    assert job["priority"] == "normal"
    assert job["max_attempts"] == 3 and job["timeout_seconds"] == 30
    assert job["payload"] == {"message": "hello", "sleep_seconds": 0, "fail": False}
    assert job["enqueued_at"] is not None
    assert job["attempts"] == 0 and job["attempt_history"] == []


def test_submit_honours_overrides(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    job = submit(
        client, key_headers, priority="critical", max_attempts=5, timeout_seconds=90
    )
    assert (job["priority"], job["max_attempts"], job["timeout_seconds"]) == (
        "critical",
        5,
        90,
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        (
            {"type": "launch_rockets"},
            "Unknown job type 'launch_rockets'. Supported: echo",
        ),
        ({"payload": {}}, "payload.message: Field required"),
        (
            {"payload": {"message": "hi", "shell": "rm -rf /"}},
            "payload.shell: Extra inputs",
        ),
        ({"payload": {"message": "hi", "sleep_seconds": 600}}, "payload.sleep_seconds"),
        ({"timeout_seconds": 121}, "timeout_seconds for 'echo' must be at most 120"),
        ({"priority": "urgent"}, "Input should be"),
        ({"max_attempts": 0}, "greater than or equal to 1"),
    ],
)
def test_submit_rejects_invalid_jobs(
    client: TestClient,
    key_headers: dict[str, str],
    overrides: dict[str, Any],
    expected: str,
) -> None:
    response = client.post("/v1/jobs", json={**ECHO, **overrides}, headers=key_headers)
    assert response.status_code == 422
    assert expected in response.text


def test_oversized_payload_is_rejected(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    payload = {"message": "hi", "blob": "x" * MAX_PAYLOAD_BYTES}
    response = client.post(
        "/v1/jobs", json={**ECHO, "payload": payload}, headers=key_headers
    )
    assert response.status_code == 422
    assert "Payload exceeds 256 KB" in response.text


def test_jobs_require_a_valid_api_key(
    client: TestClient, auth_headers: dict[str, str], key_headers: dict[str, str]
) -> None:
    assert client.post("/v1/jobs", json=ECHO).status_code == 401
    assert (
        client.post("/v1/jobs", json=ECHO, headers={"X-API-Key": "rq_nope"}).status_code
        == 401
    )
    # A user login token is not an API key
    assert client.post("/v1/jobs", json=ECHO, headers=auth_headers).status_code == 401


def test_revoked_key_is_rejected(
    client: TestClient, auth_headers: dict[str, str], key_headers: dict[str, str]
) -> None:
    project = client.get("/v1/projects", headers=auth_headers).json()[0]
    key_id = project["api_keys"][0]["id"]
    client.delete(
        f"/v1/projects/{project['id']}/api-keys/{key_id}", headers=auth_headers
    )
    assert client.post("/v1/jobs", json=ECHO, headers=key_headers).status_code == 401


def test_using_a_key_records_last_used(
    client: TestClient, key_headers: dict[str, str], db: Session
) -> None:
    job = submit(client, key_headers)
    stored = db.get(Job, uuid.UUID(job["id"]))
    assert stored is not None and stored.api_key_id is not None
    api_key = db.get(ApiKey, stored.api_key_id)
    assert api_key is not None and api_key.last_used_at is not None


def test_get_job(client: TestClient, key_headers: dict[str, str]) -> None:
    job = submit(client, key_headers)
    response = client.get(f"/v1/jobs/{job['id']}", headers=key_headers)
    assert response.status_code == 200
    assert response.json()["payload"] == {
        "message": "hello",
        "sleep_seconds": 0,
        "fail": False,
    }
    assert (
        client.get(f"/v1/jobs/{uuid.uuid4()}", headers=key_headers).status_code == 404
    )


def test_projects_cannot_see_each_others_jobs(
    client: TestClient, key_headers: dict[str, str], login_as: LoginAs
) -> None:
    job = submit(client, key_headers)
    other_key = make_api_key(client, login_as("other@example.com"), "Other")
    assert client.get(f"/v1/jobs/{job['id']}", headers=other_key).status_code == 404
    assert (
        client.post(f"/v1/jobs/{job['id']}/cancel", headers=other_key).status_code
        == 404
    )
    assert client.get("/v1/jobs", headers=other_key).json()["items"] == []


def test_list_paginates_newest_first_without_gaps(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    submitted = [submit(client, key_headers)["id"] for _ in range(5)]
    seen: list[str] = []
    cursor = None
    for _ in range(3):
        params: dict[str, Any] = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        page = client.get("/v1/jobs", params=params, headers=key_headers).json()
        seen += [item["id"] for item in page["items"]]
        cursor = page["next_cursor"]
    assert seen == list(reversed(submitted))
    assert cursor is None
    assert "payload" not in page["items"][0]


def test_list_filters_by_status_and_type(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    keep = submit(client, key_headers)
    cancelled = submit(client, key_headers)
    client.post(f"/v1/jobs/{cancelled['id']}/cancel", headers=key_headers)

    queued = client.get(
        "/v1/jobs", params={"status": "queued"}, headers=key_headers
    ).json()
    assert [item["id"] for item in queued["items"]] == [keep["id"]]
    other = client.get("/v1/jobs", params={"type": "other"}, headers=key_headers).json()
    assert other["items"] == []


def test_invalid_cursor_is_rejected(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    response = client.get(
        "/v1/jobs", params={"cursor": "not-a-cursor"}, headers=key_headers
    )
    assert response.status_code == 422


def test_cancel_queued_job_once(
    client: TestClient, key_headers: dict[str, str], db: Session
) -> None:
    job = submit(client, key_headers)
    response = client.post(f"/v1/jobs/{job['id']}/cancel", headers=key_headers)
    assert response.status_code == 200
    assert "cancelled" in response.json()["message"]
    assert response.json()["data"]["status"] == "cancelled"
    assert response.json()["data"]["completed_at"] is not None

    again = client.post(f"/v1/jobs/{job['id']}/cancel", headers=key_headers)
    assert again.status_code == 409
    assert again.json()["detail"] == "Job is cancelled and can no longer be cancelled"


def test_cancelling_a_running_job_requests_a_stop(
    client: TestClient, key_headers: dict[str, str], db: Session
) -> None:
    job = submit(client, key_headers)
    stored = db.get(Job, uuid.UUID(job["id"]))
    assert stored is not None
    stored.status = JobStatus.ACTIVE
    db.commit()

    response = client.post(f"/v1/jobs/{job['id']}/cancel", headers=key_headers)
    assert response.status_code == 200
    assert "Cancellation requested" in response.json()["message"]
    data = response.json()["data"]
    assert data["status"] == "active" and data["cancel_requested_at"] is not None

    again = client.post(f"/v1/jobs/{job['id']}/cancel", headers=key_headers)
    assert again.json()["data"]["cancel_requested_at"] == data["cancel_requested_at"]


def test_finished_job_cannot_be_cancelled(
    client: TestClient, key_headers: dict[str, str], db: Session
) -> None:
    job = submit(client, key_headers)
    stored = db.get(Job, uuid.UUID(job["id"]))
    assert stored is not None
    stored.status = JobStatus.COMPLETED
    db.commit()
    response = client.post(f"/v1/jobs/{job['id']}/cancel", headers=key_headers)
    assert response.status_code == 409
    assert (
        response.json()["detail"] == "Job is completed and can no longer be cancelled"
    )


def test_job_due_soon_is_sent_with_a_delay(
    client: TestClient, key_headers: dict[str, str], sqs_messages: list[Any]
) -> None:
    run_at = datetime.now(UTC) + timedelta(minutes=5)
    response = client.post(
        "/v1/jobs", json={**ECHO, "run_at": run_at.isoformat()}, headers=key_headers
    )
    assert response.status_code == 202
    assert "scheduled for" in response.json()["message"]
    data = response.json()["data"]
    assert data["status"] == "queued" and data["enqueued_at"] is not None
    assert datetime.fromisoformat(data["run_at"]) == run_at
    assert 298 <= sqs_messages[0].delay_seconds <= 300


def test_job_far_in_the_future_waits_for_the_sweep(
    client: TestClient, key_headers: dict[str, str], sqs_messages: list[Any]
) -> None:
    run_at = datetime.now(UTC) + timedelta(hours=2)
    job = submit(client, key_headers, run_at=run_at.isoformat())
    assert job["status"] == "queued" and job["enqueued_at"] is None
    assert sqs_messages == []


def test_past_run_at_runs_now(
    client: TestClient, key_headers: dict[str, str], sqs_messages: list[Any]
) -> None:
    run_at = datetime.now(UTC) - timedelta(minutes=1)
    response = client.post(
        "/v1/jobs", json={**ECHO, "run_at": run_at.isoformat()}, headers=key_headers
    )
    assert "Job accepted and queued" in response.json()["message"]
    assert sqs_messages[0].delay_seconds == 0


@pytest.mark.parametrize(
    ("run_at", "error"),
    [
        ("2026-12-25T08:00:00", "timezone"),
        ((datetime.now(UTC) + timedelta(days=31)).isoformat(), "within 30 days"),
    ],
)
def test_invalid_run_at_is_rejected(
    client: TestClient, key_headers: dict[str, str], run_at: str, error: str
) -> None:
    response = client.post(
        "/v1/jobs", json={**ECHO, "run_at": run_at}, headers=key_headers
    )
    assert response.status_code == 422
    assert error in str(response.json()["detail"])


def test_submit_publishes_to_the_priority_lane(
    client: TestClient, key_headers: dict[str, str], sqs_messages: list[Any]
) -> None:
    job = submit(client, key_headers, priority="critical")
    assert job["enqueued_at"] is not None
    (message,) = sqs_messages
    assert str(message.job_id) == job["id"]
    assert (message.worker_type, message.priority) == ("data", "critical")


def test_publish_failure_still_accepts_the_job(
    client: TestClient, key_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_send(*_: Any) -> None:
        raise ConnectionError("SQS unreachable")

    monkeypatch.setattr(sqs, "send_job_message", broken_send)
    job = submit(client, key_headers)
    assert job["status"] == "queued"
    assert job["enqueued_at"] is None


@pytest.mark.parametrize(
    ("priority", "queue"),
    [
        (JobPriority.CRITICAL, "data-high"),
        (JobPriority.HIGH, "data-high"),
        (JobPriority.NORMAL, "data-standard"),
        (JobPriority.LOW, "data-standard"),
    ],
)
def test_priority_maps_to_lane(priority: JobPriority, queue: str) -> None:
    assert sqs.queue_name("data", priority) == queue
