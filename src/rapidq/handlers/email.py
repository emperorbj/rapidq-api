import html
import time
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from rapidq.core.errors import (
    EmailDeliveryError,
    EmailOutcomeUnknownError,
    EmailRejectedError,
)
from rapidq.handlers.catalog import (
    PLACEHOLDER,
    Continuation,
    EmailContent,
    JobContext,
    PermanentJobError,
    Recipient,
    SendBulkEmailPayload,
    SendEmailPayload,
)
from rapidq.models import DeliveryStatus, EmailDailyUsage, EmailDelivery, Project
from rapidq.services import email as email_service

# At most 5 emails a second, well under Brevo's API rate limit
SEND_INTERVAL_SECONDS = 0.2
# Time kept back to finish one send (10 s HTTP timeout) and save progress
STOP_MARGIN_SECONDS = 15.0
CANCEL_CHECK_EVERY = 20
LIMIT_REACHED = "The project's daily email limit was reached"
MAYBE_SENT = (
    "Sending was interrupted, so it may have been sent; not resent to avoid a duplicate"
)
MAX_ERROR = 500


def _fill(template: str, values: dict[str, str], escape: Callable[[str], str]) -> str:
    return PLACEHOLDER.sub(lambda m: escape(values[m.group(1)]), template)


def _one_line(value: str) -> str:
    # A field value with line breaks must not split the subject line
    return " ".join(value.split())


def _record_recipients(
    db: Session, job_id: uuid.UUID, recipients: list[Recipient]
) -> None:
    rows = [
        {
            "id": uuid.uuid4(),
            "job_id": job_id,
            "position": i,
            "email": r.email,
            "status": DeliveryStatus.PENDING,
        }
        for i, r in enumerate(recipients)
    ]
    # A retry or continuation finds its rows already there and keeps their status
    db.execute(
        insert(EmailDelivery)
        .values(rows)
        .on_conflict_do_nothing(index_elements=["job_id", "position"])
    )
    db.execute(
        update(EmailDelivery)
        .where(
            EmailDelivery.job_id == job_id,
            EmailDelivery.status == DeliveryStatus.SENDING,
        )
        .values(status=DeliveryStatus.UNKNOWN, error=MAYBE_SENT)
    )
    db.commit()


def _set_status(
    db: Session, delivery_id: uuid.UUID, status: DeliveryStatus, **values: Any
) -> None:
    db.execute(
        update(EmailDelivery)
        .where(EmailDelivery.id == delivery_id)
        .values(status=status, **values)
    )


def _reserve_quota(db: Session, project_id: uuid.UUID, limit: int) -> date | None:
    # One atomic statement, so parallel jobs of a project can't go past the limit together
    if limit <= 0:
        return None
    day = datetime.now(UTC).date()
    stmt = (
        insert(EmailDailyUsage)
        .values(project_id=project_id, day=day, sent=1)
        .on_conflict_do_update(
            index_elements=["project_id", "day"],
            set_={"sent": EmailDailyUsage.sent + 1},
            where=EmailDailyUsage.sent < limit,
        )
        .returning(EmailDailyUsage.sent)
    )
    return day if db.execute(stmt).first() is not None else None


def _release_quota(db: Session, project_id: uuid.UUID, day: date) -> None:
    db.execute(
        update(EmailDailyUsage)
        .where(EmailDailyUsage.project_id == project_id, EmailDailyUsage.day == day)
        .values(sent=func.greatest(EmailDailyUsage.sent - 1, 0))
    )


def _send_one(
    db: Session,
    ctx: JobContext,
    limit: int,
    delivery_id: uuid.UUID,
    content: EmailContent,
    recipient: Recipient,
) -> None:
    # Claiming the row first means no two workers can ever send to the same recipient
    claimed = db.execute(
        update(EmailDelivery)
        .where(
            EmailDelivery.id == delivery_id,
            EmailDelivery.status == DeliveryStatus.PENDING,
        )
        .values(status=DeliveryStatus.SENDING)
        .returning(EmailDelivery.id)
    ).first()
    if claimed is None:
        db.commit()
        return
    day = _reserve_quota(db, ctx.project_id, limit)
    if day is None:
        _set_status(db, delivery_id, DeliveryStatus.SKIPPED, error=LIMIT_REACHED)
        db.commit()
        return
    db.commit()

    values = recipient.values()
    try:
        message_id = email_service.send_via_brevo(
            recipient.email,
            _fill(content.subject, values, _one_line),
            _fill(content.text, values, str),
            _fill(content.html, values, html.escape) if content.html else None,
            to_name=recipient.name,
            reply_to=content.reply_to,
        )
    except EmailRejectedError as exc:
        _set_status(db, delivery_id, DeliveryStatus.FAILED, error=str(exc)[:MAX_ERROR])
        _release_quota(db, ctx.project_id, day)
        db.commit()
        return
    except EmailOutcomeUnknownError:
        _set_status(db, delivery_id, DeliveryStatus.UNKNOWN, error=MAYBE_SENT)
        db.commit()
        return
    except EmailDeliveryError:
        # Definitely not sent: give the recipient back for the job's retry
        _set_status(db, delivery_id, DeliveryStatus.PENDING)
        _release_quota(db, ctx.project_id, day)
        db.commit()
        raise
    _set_status(
        db,
        delivery_id,
        DeliveryStatus.SENT,
        message_id=message_id[:255] or None,
        error=None,
    )
    db.commit()


def _summary(db: Session, job_id: uuid.UUID) -> dict[str, Any]:
    rows = db.scalars(
        select(EmailDelivery)
        .where(EmailDelivery.job_id == job_id)
        .order_by(EmailDelivery.position)
    ).all()
    counts = {
        s.value: 0
        for s in (
            DeliveryStatus.SENT,
            DeliveryStatus.FAILED,
            DeliveryStatus.SKIPPED,
            DeliveryStatus.UNKNOWN,
        )
    }
    recipients = []
    for row in rows:
        counts[row.status.value] = counts.get(row.status.value, 0) + 1
        entry = {"email": row.email, "status": row.status.value}
        if row.message_id:
            entry["message_id"] = row.message_id
        if row.error:
            entry["error"] = row.error
        recipients.append(entry)
    return {"total": len(rows), **counts, "recipients": recipients}


def _deliver(
    content: EmailContent, recipients: list[Recipient], ctx: JobContext
) -> dict[str, Any] | Continuation:
    if not email_service.is_configured():
        raise PermanentJobError("Email provider is not configured on this worker")
    db = ctx.db
    _record_recipients(db, ctx.job_id, recipients)
    limit = (
        db.scalar(select(Project.daily_email_limit).where(Project.id == ctx.project_id))
        or 0
    )
    pending = db.execute(
        select(EmailDelivery.id, EmailDelivery.position)
        .where(
            EmailDelivery.job_id == ctx.job_id,
            EmailDelivery.status == DeliveryStatus.PENDING,
        )
        .order_by(EmailDelivery.position)
    ).all()
    db.commit()
    for i, (delivery_id, position) in enumerate(pending):
        if ctx.remaining_seconds() < STOP_MARGIN_SECONDS:
            return Continuation({"next_position": position})
        if i % CANCEL_CHECK_EVERY == 0:
            ctx.raise_if_cancelled()
        if i:
            time.sleep(SEND_INTERVAL_SECONDS)
        _send_one(db, ctx, limit, delivery_id, content, recipients[position])
    return _summary(db, ctx.job_id)


def send_bulk_email(
    payload: SendBulkEmailPayload, ctx: JobContext
) -> dict[str, Any] | Continuation:
    return _deliver(payload, payload.recipients, ctx)


def send_email(
    payload: SendEmailPayload, ctx: JobContext
) -> dict[str, Any] | Continuation:
    result = _deliver(payload, [payload.recipient()], ctx)
    if isinstance(result, Continuation):
        return result
    delivery = result["recipients"][0]
    if delivery["status"] != DeliveryStatus.SENT:
        raise PermanentJobError(
            f"Email was not sent ({delivery['status']}): {delivery.get('error', '')}"
        )
    return delivery
