"""Limits on the public auth endpoints, counted in Postgres so all Lambda instances share them."""

import hashlib
import ipaddress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from rapidq.core.errors import RateLimitError
from rapidq.models import AuthRateLimitWindow


@dataclass(frozen=True)
class Limit:
    name: str
    max_requests: int
    # At most rate_limits.WINDOW_RETENTION, or cleanup would reset the count early
    window: timedelta


# Per-account limits are higher than per-IP ones, so one address can't lock someone else out
LOGIN_PER_IP = Limit("login-ip", 20, timedelta(minutes=15))
LOGIN_PER_ACCOUNT = Limit("login-account", 60, timedelta(minutes=15))
REGISTER_PER_IP = Limit("register-ip", 10, timedelta(hours=1))
# Shared by every endpoint that emails an address on request
EMAIL_PER_IP = Limit("email-ip", 10, timedelta(hours=1))
EMAIL_PER_ACCOUNT = Limit("email-account", 5, timedelta(hours=1))


def _normalize_ip(ip: str) -> str:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    # One IPv6 customer usually controls a whole /64, so count it as one address
    if address.version == 6:
        return str(ipaddress.ip_network((address, 64), strict=False))
    return ip


def _count(db: Session, limit: Limit, subject: str) -> None:
    now = datetime.now(UTC)
    window_seconds = int(limit.window.total_seconds())
    elapsed = int(now.timestamp()) % window_seconds
    window_start = now.replace(microsecond=0) - timedelta(seconds=elapsed)
    # Hashed so the table holds no readable emails or IP addresses
    key = hashlib.sha256(f"{limit.name}:{subject}".encode()).hexdigest()
    count = db.scalar(
        insert(AuthRateLimitWindow)
        .values(key=key, window_start=window_start, count=1)
        .on_conflict_do_update(
            index_elements=[AuthRateLimitWindow.key, AuthRateLimitWindow.window_start],
            set_={"count": AuthRateLimitWindow.count + 1},
        )
        .returning(AuthRateLimitWindow.count)
    )
    # Commit now so the attempt still counts when the request itself fails
    db.commit()
    if count is not None and count > limit.max_requests:
        raise RateLimitError(
            "Too many attempts, try again later",
            retry_after_seconds=window_seconds - elapsed,
        )


def check_login(db: Session, ip: str, email: str) -> None:
    # The IP comes first: once it is blocked, its requests stop counting against the account
    _count(db, LOGIN_PER_IP, _normalize_ip(ip))
    _count(db, LOGIN_PER_ACCOUNT, email)


def check_register(db: Session, ip: str) -> None:
    _count(db, REGISTER_PER_IP, _normalize_ip(ip))


def check_email_request(db: Session, ip: str, email: str) -> None:
    _count(db, EMAIL_PER_IP, _normalize_ip(ip))
    _count(db, EMAIL_PER_ACCOUNT, email)
