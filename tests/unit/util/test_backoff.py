"""The wait that grows with every failure in a row"""

import pytest

from aioslsk._util.backoff import BACKOFF_JITTER, backoff


def test_the_wait_doubles_from_the_first_to_the_maximum():
    assert [backoff(10, 100, failures) for failures in range(6)] == [10, 20, 40, 80, 100, 100]


@pytest.mark.parametrize('jitter', [-BACKOFF_JITTER, 0.0, BACKOFF_JITTER])
def test_the_jitter_changes_the_wait_by_its_fraction(jitter: float):
    assert backoff(10, 100, 1, jitter) == pytest.approx(20 * (1 + jitter))


def test_the_maximum_counts_after_the_jitter():
    assert backoff(55, 60, 0, BACKOFF_JITTER) == 60


def test_a_count_that_is_far_too_high_does_not_overflow():
    assert backoff(1, 1e300, 10_000) == 2.0**32
