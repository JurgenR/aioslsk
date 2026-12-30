"""The reasons of a refusal: what we say, and what one of a peer means"""

from __future__ import annotations

from ..._model.enums import TransferFailure

__all__ = [
    'REASON_CANCELLED',
    'REASON_COMPLETE',
    'REASON_QUEUED',
    'REASON_READ_ERROR',
    'failure_for_reason',
    'is_temporary',
]

REASON_CANCELLED: str = 'Cancelled'
REASON_COMPLETE: str = 'Complete'
REASON_QUEUED: str = 'Queued'
REASON_READ_ERROR: str = 'File read error.'

# What a peer says when it refuses, compared in lower case and without the
# dot at the end
REASONS: dict[str, TransferFailure] = {
    'file not shared': TransferFailure.FILE_NOT_SHARED,
    'file read error': TransferFailure.REMOTE_READ_ERROR,
}

TEMPORARY_REASONS: frozenset[str] = frozenset({'too many files', 'too many megabytes', 'pending shutdown'})
"""What a peer says when it can take the file later, compared in the same way"""


def failure_for_reason(reason: str) -> TransferFailure:
    """What kind of failure a reason of the peer is"""
    return REASONS.get(_normalise(reason), TransferFailure.REMOTE_REJECTED)


def is_temporary(reason: str) -> bool:
    """Whether a peer that does not queue a file may do so later"""
    return _normalise(reason) in TEMPORARY_REASONS


def _normalise(reason: str) -> str:
    return reason.strip().rstrip('.').casefold()
