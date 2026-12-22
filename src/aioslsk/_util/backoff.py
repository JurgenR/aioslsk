"""The wait that grows with every failure in a row"""

from __future__ import annotations

__all__ = [
    'BACKOFF_JITTER',
    'backoff',
]

BACKOFF_JITTER: float = 0.2
"""The wait varies by this fraction, either way"""
BACKOFF_FACTOR: float = 2.0
BACKOFF_MAX_DOUBLINGS: int = 32
"""The wait stops doubling after this many failures, whatever the maximum is"""


def backoff(initial: float, maximum: float, failures: int, jitter: float = 0.0) -> float:
    """Seconds to wait after ``failures`` failures before the current one

    The wait doubles with every failure, from ``initial`` up to ``maximum``

    :param failures: how many failures came before this one, 0 for the first
        wait
    :param jitter: the fraction that the wait is changed by, between
        ``-BACKOFF_JITTER`` and ``BACKOFF_JITTER``. The wait is never longer
        than ``maximum``, also not with the jitter
    """
    doublings = min(max(failures, 0), BACKOFF_MAX_DOUBLINGS)
    wait = min(initial * BACKOFF_FACTOR**doublings, maximum)
    return min(float(wait * (1 + jitter)), maximum)
