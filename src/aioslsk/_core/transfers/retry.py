"""When a transfer is tried again, and when it fails for good

These are the rules of the retry, as functions of what they are given and
nothing else: no clock, no randomness, no state. The caller reads the clock
and samples the jitter before it asks, so a table of cases tells everything

A failure that can pass counts as a failure without progress and the next try
waits for a delay that grows with each one. A try that moved a byte starts the
count over. A failure that cannot pass ends the transfer
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import random

from ..._model.config import RetryPolicy
from ..._model.enums import TransferFailure
from ..._model.transfers import FailureInfo, RetryInfo
from ..._util.backoff import BACKOFF_JITTER, backoff
from ..._util.clock import epoch_to_datetime

__all__ = [
    'BACKOFF_JITTER',
    'RETRIED',
    'GivingUp',
    'Retrying',
    'backoff_delay',
    'decide_failure',
    'failure_for_reason',
    'is_temporary',
    'sample_jitter',
]

RETRIED: frozenset[TransferFailure] = frozenset({TransferFailure.CONNECTION_FAILED, TransferFailure.INTERRUPTED})
"""The failures that can pass, the others end the transfer"""

# What a peer says when it refuses, compared in lower case and without the
# dot at the end
REASONS: dict[str, TransferFailure] = {
    'file not shared': TransferFailure.FILE_NOT_SHARED,
    'file read error': TransferFailure.REMOTE_READ_ERROR,
}

TEMPORARY_REASONS: frozenset[str] = frozenset({'too many files', 'too many megabytes', 'pending shutdown'})
"""What a peer says when it can take the file later, compared in the same way"""


@dataclass(frozen=True, slots=True)
class Retrying:
    """Try again after ``delay`` seconds, with this accounting"""

    retry: RetryInfo
    delay: float


@dataclass(frozen=True, slots=True)
class GivingUp:
    """The transfer fails, with this accounting"""

    failure: FailureInfo
    retry: RetryInfo


def sample_jitter(rng: random.Random) -> float:
    """A fraction to add to a delay, taken before it is asked for"""
    return rng.uniform(-BACKOFF_JITTER, BACKOFF_JITTER)


def backoff_delay(policy: RetryPolicy, failures: int, jitter: float = 0.0) -> float:
    """Seconds to wait after ``failures`` failures in a row

    :param jitter: the fraction that the delay is changed by, see
        :func:`sample_jitter`. The delay is never above ``max_backoff``
    """
    return backoff(
        policy.initial_backoff.total_seconds(), policy.max_backoff.total_seconds(), max(failures - 1, 0), jitter
    )


def failure_for_reason(reason: str) -> TransferFailure:
    """What kind of failure a reason of the peer is"""
    return REASONS.get(_normalise(reason), TransferFailure.REMOTE_REJECTED)


def is_temporary(reason: str) -> bool:
    """Whether a peer that does not queue a file may do so later"""
    return _normalise(reason) in TEMPORARY_REASONS


def _normalise(reason: str) -> str:
    return reason.strip().rstrip('.').casefold()


def decide_failure(
    policy: RetryPolicy,
    current: RetryInfo,
    failure: TransferFailure,
    message: str = '',
    *,
    remote_reason: str | None = None,
    progressed: bool = False,
    now: float,
    jitter: float = 0.0,
) -> Retrying | GivingUp:
    """What a failure leads to

    :param current: the accounting before this failure
    :param progressed: a byte moved during the try, the count starts over
    :param now: seconds since the epoch
    :param jitter: see :func:`backoff_delay`
    """
    attempts = 0 if progressed else current.attempts + 1
    if failure not in RETRIED:
        return GivingUp(FailureInfo(failure, remote_reason, message), replace(current, next_attempt_at=None))

    limit = policy.max_failures_without_progress
    if limit is not None and attempts >= limit:
        text = f"{attempts} failures without progress, the last : {failure.value}"
        return GivingUp(
            FailureInfo(TransferFailure.ATTEMPTS_EXHAUSTED, remote_reason, text),
            RetryInfo(attempts, last_failure=failure),
        )

    delay = backoff_delay(policy, attempts, jitter)
    return Retrying(RetryInfo(attempts, epoch_to_datetime(now + delay), failure), delay)
