"""The retry policy: where it sits in the config, and what it decides"""

from datetime import datetime, timedelta, timezone
import random

import pytest

from aioslsk._core.transfers.retry import (
    BACKOFF_JITTER,
    GivingUp,
    Retrying,
    backoff_delay,
    decide_failure,
    failure_for_reason,
    sample_jitter,
)
from aioslsk._model.enums import TransferFailure
from aioslsk._model.transfers import FailureInfo, RetryInfo
from aioslsk.config import Config, Credentials, RetryPolicy, TransferConfig

F = TransferFailure
NOW = 1_000_000.0


class TestRetryPolicy:
    def test_the_defaults_retry_without_end(self):
        policy = RetryPolicy()

        assert policy.max_failures_without_progress is None
        assert policy.initial_backoff == timedelta(seconds=10)
        assert policy.max_backoff == timedelta(minutes=10)

    def test_it_is_part_of_the_config(self):
        config = Config(Credentials('me', 'secret'))

        assert config.transfers == TransferConfig()
        assert config.transfers.retry == RetryPolicy()

    @pytest.mark.parametrize('failures', [0, -1])
    def test_a_cap_below_one_is_refused(self, failures: int):
        with pytest.raises(ValueError, match="at least 1"):
            RetryPolicy(max_failures_without_progress=failures)

    @pytest.mark.parametrize('initial', [timedelta(0), timedelta(seconds=-1)])
    def test_a_delay_of_nothing_is_refused(self, initial: timedelta):
        with pytest.raises(ValueError, match="above 0"):
            RetryPolicy(initial_backoff=initial)

    def test_a_maximum_below_the_start_is_refused(self):
        with pytest.raises(ValueError, match="cannot be below"):
            RetryPolicy(initial_backoff=timedelta(seconds=30), max_backoff=timedelta(seconds=10))

    def test_the_same_start_and_maximum_is_a_constant_delay(self):
        policy = RetryPolicy(initial_backoff=timedelta(seconds=5), max_backoff=timedelta(seconds=5))

        assert policy.initial_backoff == policy.max_backoff


class TestBackoff:
    @pytest.mark.parametrize(
        ('failures', 'delay'),
        [(0, 10), (1, 10), (2, 20), (3, 40), (4, 80), (5, 100), (6, 100), (10_000, 100)],
    )
    def test_it_doubles_up_to_the_maximum(self, failures: int, delay: float):
        policy = RetryPolicy(initial_backoff=timedelta(seconds=10), max_backoff=timedelta(seconds=100))

        assert backoff_delay(policy, failures) == delay

    @pytest.mark.parametrize('jitter', [-BACKOFF_JITTER, 0.0, BACKOFF_JITTER])
    def test_the_jitter_moves_the_delay_by_its_fraction(self, jitter: float):
        assert backoff_delay(RetryPolicy(), 1, jitter) == pytest.approx(10 * (1 + jitter))

    @pytest.mark.parametrize('jitter', [0.0, BACKOFF_JITTER])
    def test_the_maximum_is_never_exceeded(self, jitter: float):
        policy = RetryPolicy(initial_backoff=timedelta(seconds=10), max_backoff=timedelta(seconds=60))

        assert max(backoff_delay(policy, failures, jitter) for failures in range(1, 12)) <= 60

    def test_sampled_jitter_is_within_bounds_and_varies(self):
        rng = random.Random(1)
        samples = [sample_jitter(rng) for _ in range(200)]

        assert all(-BACKOFF_JITTER <= sample <= BACKOFF_JITTER for sample in samples)
        assert len(set(samples)) > 100


class TestReasons:
    @pytest.mark.parametrize(
        ('reason', 'failure'),
        [
            ('File not shared.', F.FILE_NOT_SHARED),
            ('file not shared', F.FILE_NOT_SHARED),
            (' File not shared. ', F.FILE_NOT_SHARED),
            ('File read error.', F.REMOTE_READ_ERROR),
            ('Cancelled', F.REMOTE_REJECTED),
            ('Banned', F.REMOTE_REJECTED),
            ('Pending shutdown.', F.REMOTE_REJECTED),
            ('', F.REMOTE_REJECTED),
        ],
    )
    def test_what_the_peer_says(self, reason: str, failure: TransferFailure):
        assert failure_for_reason(reason) is failure


def at(seconds: float) -> datetime:
    return datetime.fromtimestamp(NOW + seconds, tz=timezone.utc)


class TestDecideFailure:
    @pytest.mark.parametrize(
        ('failure', 'before', 'progressed', 'attempts'),
        [
            (F.CONNECTION_FAILED, 0, False, 1),
            (F.CONNECTION_FAILED, 1, False, 2),
            (F.INTERRUPTED, 4, False, 5),
            (F.INTERRUPTED, 4, True, 0),
            (F.CONNECTION_FAILED, 99, True, 0),
        ],
    )
    def test_a_failure_that_can_pass_is_retried(
        self, failure: TransferFailure, before: int, progressed: bool, attempts: int
    ):
        decision = decide_failure(RetryPolicy(), RetryInfo(attempts=before), failure, now=NOW, progressed=progressed)

        assert decision == Retrying(
            RetryInfo(attempts, at(backoff_delay(RetryPolicy(), attempts)), failure),
            backoff_delay(RetryPolicy(), attempts),
        )

    def test_the_jitter_goes_into_the_deadline(self):
        decision = decide_failure(RetryPolicy(), RetryInfo(attempts=0), F.CONNECTION_FAILED, now=NOW, jitter=0.2)

        assert isinstance(decision, Retrying)
        assert decision.delay == pytest.approx(12.0)
        assert decision.retry.next_attempt_at == at(12.0)

    @pytest.mark.parametrize(
        'failure',
        [F.REMOTE_REJECTED, F.FILE_NOT_SHARED, F.REMOTE_READ_ERROR, F.LOCAL_IO_ERROR, F.INSUFFICIENT_SPACE, F.BLOCKED],
    )
    def test_a_failure_that_cannot_pass_ends_the_transfer(self, failure: TransferFailure):
        before = RetryInfo(2, at(5.0), F.INTERRUPTED)

        decision = decide_failure(RetryPolicy(), before, failure, 'why', remote_reason='Banned', now=NOW)

        assert decision == GivingUp(FailureInfo(failure, 'Banned', 'why'), RetryInfo(2, None, F.INTERRUPTED))

    @pytest.mark.parametrize(
        ('limit', 'before', 'progressed', 'gives_up'),
        [
            (None, 1000, False, False),
            (3, 0, False, False),
            (3, 1, False, False),
            (3, 2, False, True),
            (3, 7, False, True),
            (3, 2, True, False),
            (1, 0, False, True),
            (1, 0, True, False),
        ],
    )
    def test_the_cap_counts_failures_without_progress(
        self, limit: int | None, before: int, progressed: bool, gives_up: bool
    ):
        policy = RetryPolicy(max_failures_without_progress=limit)

        decision = decide_failure(
            policy, RetryInfo(attempts=before), F.CONNECTION_FAILED, now=NOW, progressed=progressed
        )

        assert isinstance(decision, GivingUp) is gives_up
        if isinstance(decision, GivingUp):
            assert decision.failure.reason is F.ATTEMPTS_EXHAUSTED
            assert F.CONNECTION_FAILED.value in decision.failure.message
            assert decision.retry == RetryInfo(before + 1, None, F.CONNECTION_FAILED)
