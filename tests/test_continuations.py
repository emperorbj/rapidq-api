from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from rapidq.handlers import registry
from rapidq.handlers.catalog import Continuation, JobContext
from rapidq.models import Job, JobStatus
from rapidq.workers import runner
from rapidq.workers.runner import LAMBDA_SAFETY_MARGIN_SECONDS, Outcome, process_job
from tests.conftest import MakeJob, SentJobMessage


def refreshed(db: Session, job: Job) -> Job:
    db.expire_all()
    stored = db.get(Job, job.id)
    assert stored is not None
    return stored


@pytest.fixture(autouse=True)
def fixed_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "retry_delay_seconds", lambda attempt: 42)


def test_continuation_saves_checkpoint_and_requeues_without_using_an_attempt(
    db: Session,
    make_job: MakeJob,
    sqs_messages: list[SentJobMessage],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def first_chunk(_: Any, ctx: JobContext) -> Continuation:
        assert ctx.checkpoint is None
        return Continuation({"rows_done": 500})

    monkeypatch.setitem(registry.HANDLERS, "echo", first_chunk)
    job = make_job()
    assert process_job(db, job.id, worker_id="w1") == Outcome.CONTINUED

    stored = refreshed(db, job)
    assert stored.status == JobStatus.QUEUED
    assert stored.checkpoint == {"rows_done": 500}
    assert stored.attempts == 0
    assert stored.locked_by is None and stored.enqueued_at is not None
    assert [m.job_id for m in sqs_messages] == [job.id]
    assert stored.attempt_history[0].finished_at is not None
    assert stored.attempt_history[0].error is None


def test_next_run_resumes_from_checkpoint_and_completion_clears_it(
    db: Session, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any] | None] = []

    def resumable(_: Any, ctx: JobContext) -> dict[str, Any] | Continuation:
        seen.append(ctx.checkpoint)
        done = (ctx.checkpoint or {}).get("chunks", 0) + 1
        return {"chunks": done} if done == 3 else Continuation({"chunks": done})

    monkeypatch.setitem(registry.HANDLERS, "echo", resumable)
    job = make_job()
    outcomes = [process_job(db, job.id, worker_id="w1") for _ in range(3)]

    assert outcomes == [Outcome.CONTINUED, Outcome.CONTINUED, Outcome.COMPLETED]
    assert seen == [None, {"chunks": 1}, {"chunks": 2}]
    stored = refreshed(db, job)
    assert stored.result == {"chunks": 3}
    assert stored.checkpoint is None
    assert [a.attempt_no for a in stored.attempt_history] == [1, 2, 3]


def test_retry_after_a_failure_resumes_from_the_last_checkpoint(
    db: Session, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def crashes_in_second_chunk(_: Any, ctx: JobContext) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return Continuation({"chunks": 1})
        if calls == 2:
            raise ConnectionError("source went away")
        return {"resumed_from": ctx.checkpoint}

    monkeypatch.setitem(registry.HANDLERS, "echo", crashes_in_second_chunk)
    job = make_job()
    assert process_job(db, job.id, worker_id="w1") == Outcome.CONTINUED
    assert process_job(db, job.id, worker_id="w1") == Outcome.RETRYING
    assert refreshed(db, job).checkpoint == {"chunks": 1}
    assert process_job(db, job.id, worker_id="w1") == Outcome.COMPLETED

    stored = refreshed(db, job)
    assert stored.result == {"resumed_from": {"chunks": 1}}
    assert stored.attempts == 2


def test_pending_cancel_wins_over_continuing(
    db: Session,
    make_job: MakeJob,
    sqs_messages: list[SentJobMessage],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def cancelled_mid_chunk(_: Any, ctx: JobContext) -> Continuation:
        db.query(Job).filter(Job.id == ctx.job_id).update(
            {Job.cancel_requested_at: datetime.now(UTC)}
        )
        db.commit()
        return Continuation({"chunks": 1})

    monkeypatch.setitem(registry.HANDLERS, "echo", cancelled_mid_chunk)
    job = make_job()
    assert process_job(db, job.id, worker_id="w1") == Outcome.CANCELLED

    stored = refreshed(db, job)
    assert stored.status == JobStatus.CANCELLED
    assert stored.checkpoint == {"chunks": 1}
    assert stored.attempt_history[0].error == runner.CANCELLED_ERROR
    assert sqs_messages == []


def test_echo_steps_split_across_runs_when_time_is_short(
    db: Session, make_job: MakeJob
) -> None:
    job = make_job(payload={"message": "long", "sleep_seconds": 0.2, "steps": 3})
    # Leaves about 1.1 s per run: room for one 0.2 s step plus the save margin, not two
    budget = LAMBDA_SAFETY_MARGIN_SECONDS + 1.1
    outcomes = [
        process_job(db, job.id, worker_id="w1", remaining_seconds=budget)
        for _ in range(3)
    ]

    assert outcomes == [Outcome.CONTINUED, Outcome.CONTINUED, Outcome.COMPLETED]
    assert refreshed(db, job).result == {
        "message": "long",
        "steps": 3,
        "slept_seconds": pytest.approx(0.6),
    }


def test_echo_runs_all_steps_in_one_run_when_time_allows(
    db: Session, make_job: MakeJob
) -> None:
    job = make_job(payload={"message": "short", "sleep_seconds": 0, "steps": 4})
    assert process_job(db, job.id, worker_id="w1") == Outcome.COMPLETED
    assert refreshed(db, job).result == {
        "message": "short",
        "steps": 4,
        "slept_seconds": 0,
    }


def test_job_response_shows_checkpoint(
    client: TestClient, key_headers: dict[str, str], db: Session
) -> None:
    created = client.post(
        "/v1/jobs",
        json={"type": "echo", "payload": {"message": "hi"}},
        headers=key_headers,
    ).json()["data"]
    assert created["checkpoint"] is None
    db.query(Job).filter(Job.id == created["id"]).update(
        {Job.checkpoint: {"chunks": 2}}
    )
    db.commit()
    shown = client.get(f"/v1/jobs/{created['id']}", headers=key_headers).json()
    assert shown["checkpoint"] == {"chunks": 2}
