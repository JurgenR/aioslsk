"""What the reasons of a refusal mean"""

import pytest

from aioslsk._core.transfers.reasons import failure_for_reason
from aioslsk._model.enums import TransferFailure


@pytest.mark.parametrize(
    ('reason', 'failure'),
    [
        ('File not shared.', TransferFailure.FILE_NOT_SHARED),
        ('file not shared', TransferFailure.FILE_NOT_SHARED),
        (' File not shared. ', TransferFailure.FILE_NOT_SHARED),
        ('File read error.', TransferFailure.REMOTE_READ_ERROR),
        ('Cancelled', TransferFailure.REMOTE_REJECTED),
        ('Banned', TransferFailure.REMOTE_REJECTED),
        ('Pending shutdown.', TransferFailure.REMOTE_REJECTED),
        ('', TransferFailure.REMOTE_REJECTED),
    ],
)
def test_what_the_peer_says(reason: str, failure: TransferFailure):
    assert failure_for_reason(reason) is failure
