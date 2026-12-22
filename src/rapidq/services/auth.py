import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from rapidq.core.errors import (
    AppError,
    AuthenticationError,
    ConflictError,
    EmailDeliveryError,
)
from rapidq.core.security import (
    burn_password_check,
    generate_otp,
    hash_otp,
    hash_password,
    otp_matches,
    verify_password,
)
from rapidq.db.base import violated_constraint
from rapidq.models import EmailVerificationCode, User
from rapidq.services import email as email_service

logger = logging.getLogger(__name__)

OTP_TTL = timedelta(minutes=10)
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_COOLDOWN = timedelta(seconds=60)


class InvalidVerificationCodeError(AppError):
    status_code = 400

    def __init__(self) -> None:
        super().__init__("Invalid or expired verification code")


def normalize_email(email: str) -> str:
    return email.strip().lower()


def _get_user_by_email(db: Session, email: str) -> User | None:
    return db.scalar(select(User).where(User.email == normalize_email(email)))


def register_user(db: Session, email: str, password: str) -> User:
    user = User(email=normalize_email(email), password_hash=hash_password(password))
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if violated_constraint(exc) == "uq_users_email":
            raise ConflictError("Email is already registered") from exc
        raise
    # Account creation must not depend on the email provider; the user can request a resend
    try:
        issue_verification_code(db, user)
    except EmailDeliveryError:
        logger.exception("Verification email failed for user %s", user.id)
    return user


def authenticate_user(db: Session, email: str, password: str) -> User:
    user = _get_user_by_email(db, email)
    if user is None:
        burn_password_check(password)
        raise AuthenticationError("Invalid email or password")
    if not verify_password(password, user.password_hash):
        raise AuthenticationError("Invalid email or password")
    return user


def issue_verification_code(db: Session, user: User) -> None:
    code = generate_otp()
    now = datetime.now(UTC)
    record = db.get(EmailVerificationCode, user.id) or EmailVerificationCode(
        user_id=user.id
    )
    record.code_hash = hash_otp(user.id, code)
    record.attempts = 0
    record.expires_at = now + OTP_TTL
    record.sent_at = now
    db.add(record)
    db.commit()
    minutes = int(OTP_TTL.total_seconds() // 60)
    email_service.send_email(
        to=user.email,
        subject="Your rapidq verification code",
        text=f"Your verification code is {code}. It expires in {minutes} minutes.",
        html=f"<p>Your verification code is <strong>{code}</strong>.</p>"
        f"<p>It expires in {minutes} minutes.</p>",
    )


def resend_verification_code(db: Session, email: str) -> None:
    user = _get_user_by_email(db, email)
    if user is None or user.email_verified_at is not None:
        return
    record = db.get(EmailVerificationCode, user.id)
    if record and datetime.now(UTC) - record.sent_at < OTP_RESEND_COOLDOWN:
        return
    issue_verification_code(db, user)


def verify_email(db: Session, email: str, code: str) -> User:
    user = _get_user_by_email(db, email)
    if user is None or user.email_verified_at is not None:
        raise InvalidVerificationCodeError()
    query = select(EmailVerificationCode).where(
        EmailVerificationCode.user_id == user.id
    )
    # Row lock so concurrent guesses can't slip past the attempt limit
    record = db.scalar(query.with_for_update())
    if (
        record is None
        or record.expires_at <= datetime.now(UTC)
        or record.attempts >= OTP_MAX_ATTEMPTS
    ):
        db.rollback()
        raise InvalidVerificationCodeError()
    if not otp_matches(user.id, code, record.code_hash):
        record.attempts += 1
        db.commit()
        raise InvalidVerificationCodeError()
    user.email_verified_at = datetime.now(UTC)
    db.delete(record)
    db.commit()
    return user
