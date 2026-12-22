import random
import signal
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType

from rapidq.aws.sqs import MAX_DELAY_SECONDS

BASE_DELAY_SECONDS = 10
# Wait before re-trying a job whose project is already running its maximum
THROTTLE_DELAY_SECONDS = (10, 30)


class JobTimeoutError(Exception):
    pass


def retry_delay_seconds(attempt: int, rng: Callable[[], float] = random.random) -> int:
    # "Full jitter": a random delay up to the exponential ceiling spreads retries apart
    ceiling = min(MAX_DELAY_SECONDS, BASE_DELAY_SECONDS * 2 ** (attempt - 1))
    return int(rng() * ceiling)


def throttle_delay_seconds(rng: Callable[[], float] = random.random) -> int:
    low, high = THROTTLE_DELAY_SECONDS
    return low + int(rng() * (high - low))


@contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError(
            "time_limit relies on SIGALRM and must run on the main thread"
        )

    def on_timeout(signum: int, frame: FrameType | None) -> None:
        raise JobTimeoutError(f"Job exceeded its {seconds:g}s time limit")

    previous = signal.signal(signal.SIGALRM, on_timeout)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@contextmanager
def alarm_deferred() -> Iterator[None]:
    # Hold back a time-limit alarm until the block ends, so it can't interrupt a DB round trip
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
