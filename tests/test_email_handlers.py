from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from rapidq.core.config import get_settings
from rapidq.core.errors import (
    EmailDeliveryError,
    EmailOutcomeUnknownError,
    EmailRejectedError,
)
from rapidq.handlers import email as email_handlers
from rapidq.models import (
    EmailDailyUsage,
    EmailDelivery,
    Job,
    JobStatus,
    Project,
)
from rapidq.services import email as email_service
from rapidq.workers.runner import process_job
from tests.conftest import MakeJob


@dataclass
class FakeBrevo:
    sent: list[dict[str, Any]] = field(default_factory=list)
    # Error to raise instead of sending, keyed by recipient address
    errors: dict[str, BaseException] = field(default_factory=dict)
    on_send: Any = None

    def __call__(
        self,
        to: str,
        subject: str,
        text: str,
        html: str | None = None,
        *,
        to_name: str | None = None,
        reply_to: str | None = None,
    ) -> str:
        if to in self.errors:
            raise self.errors.pop(to)
        self.sent.append(
            {
                "to": to,
                "subject": subject,
                "text": text,
                "html": html,
                "name": to_name,
                "reply_to": reply_to,
            }
        )
        if self.on_send:
            self.on_send(len(self.sent))
        return f"<msg-{len(self.sent)}@brevo>"

    def addresses(self) -> list[str]:
        return [m["to"] for m in self.sent]


@pytest.fixture
def brevo(monkeypatch: pytest.MonkeyPatch) -> FakeBrevo:
    fake = FakeBrevo()
    monkeypatch.setattr(email_service, "send_via_brevo", fake)
    monkeypatch.setattr(email_service, "is_configured", lambda: True)
    monkeypatch.setattr(email_handlers, "SEND_INTERVAL_SECONDS", 0)
    return fake


def bulk(*addresses: str, **content: Any) -> dict[str, Any]:
    return {
        "subject": "Hello {{name}}",
        "text": "Hi {{name}}, your code is {{code}}.",
        "recipients": [
            {"email": a, "name": a.split("@")[0].title(), "fields": {"code": str(i)}}
            for i, a in enumerate(addresses)
        ],
        **content,
    }


def run(db: Session, job: Job) -> Job:
    process_job(db, job.id, worker_id="w1")
    db.expire_all()
    stored = db.get(Job, job.id)
    assert stored is not None
    return stored


def statuses(db: Session, job: Job) -> dict[str, str]:
    rows = db.scalars(select(EmailDelivery).where(EmailDelivery.job_id == job.id)).all()
    return {r.email: r.status.value for r in rows}


def test_send_email_fills_placeholders_and_escapes_html(
    db: Session, make_job: MakeJob, brevo: FakeBrevo
) -> None:
    job = make_job(
        type="send_email",
        payload={
            "to": "ama@example.com",
            "name": "Ama",
            "subject": "Order {{order}} for {{name}}",
            "text": "Total: {{total}}",
            "html": "<p>Total: <b>{{total}}</b></p>",
            "reply_to": "support@example.com",
            "fields": {
                "order": "A-1\nBcc: evil@example.com",
                "total": "<script>x</script>",
            },
        },
    )
    job = run(db, job)

    assert job.status == JobStatus.COMPLETED
    assert job.result == {
        "email": "ama@example.com",
        "status": "sent",
        "message_id": "<msg-1@brevo>",
    }
    [message] = brevo.sent
    # A line break in a value can't add a header to the subject
    assert message["subject"] == "Order A-1 Bcc: evil@example.com for Ama"
    assert message["text"] == "Total: <script>x</script>"
    assert message["html"] == "<p>Total: <b>&lt;script&gt;x&lt;/script&gt;</b></p>"
    assert (message["name"], message["reply_to"]) == ("Ama", "support@example.com")


def test_bulk_email_sends_each_recipient_and_reports_status(
    db: Session, make_job: MakeJob, brevo: FakeBrevo
) -> None:
    job = run(
        db, make_job(type="send_bulk_email", payload=bulk("a@x.io", "b@x.io", "c@x.io"))
    )

    assert job.status == JobStatus.COMPLETED
    assert job.result is not None
    assert {
        k: job.result[k] for k in ("total", "sent", "failed", "skipped", "unknown")
    } == {"total": 3, "sent": 3, "failed": 0, "skipped": 0, "unknown": 0}
    assert [r["status"] for r in job.result["recipients"]] == ["sent"] * 3
    assert brevo.addresses() == ["a@x.io", "b@x.io", "c@x.io"]
    assert brevo.sent[1]["text"] == "Hi B, your code is 1."


def test_worker_killed_mid_send_never_sends_a_duplicate(
    db: Session, make_job: MakeJob, brevo: FakeBrevo
) -> None:
    # An unexpected crash leaves b@x.io marked 'sending': it may already have gone out
    brevo.errors["b@x.io"] = RuntimeError("worker killed")
    job = run(
        db, make_job(type="send_bulk_email", payload=bulk("a@x.io", "b@x.io", "c@x.io"))
    )
    assert job.status == JobStatus.RETRYING
    assert statuses(db, job) == {
        "a@x.io": "sent",
        "b@x.io": "sending",
        "c@x.io": "pending",
    }

    job = run(db, job)

    assert job.status == JobStatus.COMPLETED
    assert brevo.addresses() == ["a@x.io", "c@x.io"]
    assert statuses(db, job) == {
        "a@x.io": "sent",
        "b@x.io": "unknown",
        "c@x.io": "sent",
    }
    assert job.result is not None and job.result["unknown"] == 1


def test_provider_outage_gives_the_recipient_back_for_the_retry(
    db: Session, make_job: MakeJob, brevo: FakeBrevo
) -> None:
    brevo.errors["b@x.io"] = EmailDeliveryError("Could not send email, try again later")
    job = run(
        db, make_job(type="send_bulk_email", payload=bulk("a@x.io", "b@x.io", "c@x.io"))
    )
    assert job.status == JobStatus.RETRYING
    assert statuses(db, job)["b@x.io"] == "pending"

    job = run(db, job)

    assert job.status == JobStatus.COMPLETED
    assert brevo.addresses() == ["a@x.io", "b@x.io", "c@x.io"]
    usage = db.scalars(select(EmailDailyUsage)).one()
    assert usage.sent == 3


def test_no_answer_from_provider_is_unknown_and_not_resent(
    db: Session, make_job: MakeJob, brevo: FakeBrevo
) -> None:
    brevo.errors["a@x.io"] = EmailOutcomeUnknownError(
        "No answer from the email provider"
    )
    job = run(db, make_job(type="send_bulk_email", payload=bulk("a@x.io", "b@x.io")))

    assert job.status == JobStatus.COMPLETED
    assert brevo.addresses() == ["b@x.io"]
    assert job.result is not None
    assert job.result["recipients"][0]["status"] == "unknown"
    assert "not resent" in job.result["recipients"][0]["error"]


def test_refused_recipient_fails_alone_and_frees_its_quota(
    db: Session, make_job: MakeJob, brevo: FakeBrevo
) -> None:
    brevo.errors["bad@x.io"] = EmailRejectedError(
        "Email provider refused the message: invalid email"
    )
    job = make_job(type="send_bulk_email", payload=bulk("bad@x.io", "b@x.io", "c@x.io"))
    project = db.get(Project, job.project_id)
    assert project is not None
    project.daily_email_limit = 2
    db.commit()

    job = run(db, job)

    assert job.status == JobStatus.COMPLETED
    assert statuses(db, job) == {
        "bad@x.io": "failed",
        "b@x.io": "sent",
        "c@x.io": "sent",
    }
    assert (
        job.result is not None
        and "invalid email" in job.result["recipients"][0]["error"]
    )


def test_daily_limit_skips_the_rest_across_jobs(
    db: Session, make_job: MakeJob, brevo: FakeBrevo
) -> None:
    first = make_job(type="send_bulk_email", payload=bulk("a@x.io", "b@x.io", "c@x.io"))
    project = db.get(Project, first.project_id)
    assert project is not None
    project.daily_email_limit = 2
    db.commit()

    first = run(db, first)
    second = run(db, make_job(type="send_bulk_email", payload=bulk("d@x.io")))

    assert statuses(db, first) == {
        "a@x.io": "sent",
        "b@x.io": "sent",
        "c@x.io": "skipped",
    }
    assert second.status == JobStatus.COMPLETED
    assert second.result is not None and second.result["skipped"] == 1
    assert brevo.addresses() == ["a@x.io", "b@x.io"]
    usage = db.scalars(select(EmailDailyUsage)).one()
    assert (usage.day, usage.sent) == (datetime.now(UTC).date(), 2)


def test_send_email_over_the_limit_fails_the_job(
    db: Session, make_job: MakeJob, brevo: FakeBrevo
) -> None:
    job = make_job(
        type="send_email", payload={"to": "a@x.io", "subject": "Hi", "text": "Hello"}
    )
    project = db.get(Project, job.project_id)
    assert project is not None
    project.daily_email_limit = 0
    db.commit()

    job = run(db, job)

    assert job.status == JobStatus.FAILED
    assert job.attempts == 1
    assert "daily email limit" in (job.attempt_history[-1].error or "")
    assert brevo.sent == []


def test_long_batch_saves_progress_and_continues(
    db: Session, make_job: MakeJob, brevo: FakeBrevo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run_out_of_time(sent_count: int) -> None:
        if sent_count == 2:
            monkeypatch.setattr(email_handlers, "STOP_MARGIN_SECONDS", 10_000)

    brevo.on_send = run_out_of_time
    job = run(
        db,
        make_job(
            type="send_bulk_email", payload=bulk("a@x.io", "b@x.io", "c@x.io", "d@x.io")
        ),
    )
    assert job.status == JobStatus.QUEUED
    assert job.checkpoint == {"next_position": 2}

    monkeypatch.setattr(email_handlers, "STOP_MARGIN_SECONDS", 15.0)
    brevo.on_send = None
    job = run(db, job)

    assert job.status == JobStatus.COMPLETED
    assert brevo.addresses() == ["a@x.io", "b@x.io", "c@x.io", "d@x.io"]


def test_cancel_stops_before_sending(
    db: Session, make_job: MakeJob, brevo: FakeBrevo
) -> None:
    job = make_job(type="send_bulk_email", payload=bulk("a@x.io"))
    job.cancel_requested_at = datetime.now(UTC)
    db.commit()

    job = run(db, job)

    assert job.status == JobStatus.CANCELLED
    assert brevo.sent == []
    assert statuses(db, job) == {"a@x.io": "pending"}


def test_unconfigured_provider_fails_permanently(
    db: Session, make_job: MakeJob, brevo: FakeBrevo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(email_service, "is_configured", lambda: False)
    job = run(
        db,
        make_job(
            type="send_email", payload={"to": "a@x.io", "subject": "Hi", "text": "x"}
        ),
    )

    assert job.status == JobStatus.FAILED
    assert job.attempts == 1
    assert "not configured" in (job.attempt_history[-1].error or "")


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (bulk("a@x.io", "A@X.io"), "listed more than once"),
        (
            {**bulk("a@x.io"), "text": "Hi {{nickname}}"},
            "needs values for: ['nickname']",
        ),
        ({**bulk("a@x.io"), "subject": "Hi\nBcc: x@y.io"}, "subject"),
        (bulk("not-an-email"), "recipients"),
        (
            {
                "subject": "s",
                "text": "t",
                "recipients": [{"email": "a@x.io", "fields": {"name": "x"}}],
            },
            "reuse built-in names",
        ),
        ({"subject": "s", "text": "t", "recipients": []}, "recipients"),
    ],
)
def test_bad_bulk_payloads_are_rejected_at_submission(
    client: TestClient,
    key_headers: dict[str, str],
    payload: dict[str, Any],
    message: str,
) -> None:
    response = client.post(
        "/v1/jobs",
        json={"type": "send_bulk_email", "payload": payload},
        headers=key_headers,
    )
    assert response.status_code == 422
    assert message in str(response.json()["detail"])


def test_send_email_needs_values_for_its_placeholders(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    payload = {"to": "a@x.io", "subject": "Hi {{name}}", "text": "x"}
    response = client.post(
        "/v1/jobs", json={"type": "send_email", "payload": payload}, headers=key_headers
    )
    assert response.status_code == 422
    assert "needs values for: ['name']" in str(response.json()["detail"])


class TestSendViaBrevo:
    @pytest.fixture(autouse=True)
    def configured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = get_settings().model_copy(
            update={
                "brevo_api_key": SecretStr("test-key"),
                "brevo_sender_email": "sender@x.io",
            }
        )
        monkeypatch.setattr(email_service, "get_settings", lambda: settings)

    def answer(
        self, monkeypatch: pytest.MonkeyPatch, result: httpx.Response | Exception
    ) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []

        def fake_post(url: str, **kwargs: Any) -> httpx.Response:
            calls.append(kwargs["json"])
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(httpx, "post", fake_post)
        return calls

    def test_returns_message_id_and_sends_reply_to(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self.answer(
            monkeypatch, httpx.Response(201, json={"messageId": "<abc@brevo>"})
        )
        assert (
            email_service.send_via_brevo(
                "a@x.io", "s", "t", reply_to="r@x.io", to_name="A"
            )
            == "<abc@brevo>"
        )
        assert calls[0]["replyTo"] == {"email": "r@x.io"}
        assert calls[0]["to"] == [{"email": "a@x.io", "name": "A"}]
        assert "htmlContent" not in calls[0]

    @pytest.mark.parametrize(
        ("result", "error"),
        [
            (
                httpx.Response(400, json={"message": "invalid email"}),
                EmailRejectedError,
            ),
            (httpx.Response(429), EmailDeliveryError),
            (httpx.Response(401), EmailDeliveryError),
            (httpx.Response(502), EmailDeliveryError),
            (httpx.ConnectError("refused"), EmailDeliveryError),
            (httpx.ReadTimeout("slow"), EmailOutcomeUnknownError),
        ],
    )
    def test_errors_say_whether_a_retry_is_safe(
        self,
        monkeypatch: pytest.MonkeyPatch,
        result: httpx.Response | Exception,
        error: type[Exception],
    ) -> None:
        self.answer(monkeypatch, result)
        with pytest.raises(EmailDeliveryError) as raised:
            email_service.send_via_brevo("a@x.io", "s", "t")
        assert type(raised.value) is error


def test_job_rows_go_with_the_job(
    db: Session, make_job: MakeJob, brevo: FakeBrevo
) -> None:
    job = run(db, make_job(type="send_bulk_email", payload=bulk("a@x.io")))
    db.delete(job)
    db.commit()
    assert (
        db.scalars(select(EmailDelivery).where(EmailDelivery.job_id == job.id)).all()
        == []
    )
