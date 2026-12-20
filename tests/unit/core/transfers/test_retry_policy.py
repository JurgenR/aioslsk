"""The retry policy and where it sits in the config"""

from datetime import timedelta

import pytest

from aioslsk.config import Config, Credentials, RetryPolicy, TransferConfig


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
