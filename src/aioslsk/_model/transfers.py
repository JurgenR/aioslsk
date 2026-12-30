"""What is known of a transfer, as values

A snapshot is a copy of everything about a transfer at one moment. It is what
handles and events give out, never the record that the service changes
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .enums import AttemptStep, QueueLocation, QueueWait, TransferDirection, TransferFailure, TransferState
from .types import TransferId

__all__ = [
    'FailureInfo',
    'QueueInfo',
    'RetryInfo',
    'TransferSnapshot',
    'TransferStats',
]


@dataclass(frozen=True, slots=True)
class QueueInfo:
    """Where a queued transfer waits, and for what"""

    where: QueueLocation
    position: int | None = None
    """The place in the queue, ``None`` when it is not known"""
    waiting_for: QueueWait | None = None
    remote_reason: str | None = None
    """What the peer said, as it said it, when it refused the file for now"""


@dataclass(frozen=True, slots=True)
class RetryInfo:
    """How often a transfer was tried, and when it is tried next"""

    attempts: int
    next_attempt_at: datetime | None = None
    last_failure: TransferFailure | None = None


@dataclass(frozen=True, slots=True)
class FailureInfo:
    """Why a transfer failed"""

    reason: TransferFailure
    remote_reason: str | None = None
    """What the peer said, as it said it"""
    message: str = ''
    """What went wrong here, for a person to read"""


@dataclass(frozen=True, slots=True)
class TransferSnapshot:
    """Everything about a transfer at one moment"""

    id: TransferId
    direction: TransferDirection
    username: str
    remote_path: str
    state: TransferState
    size: int | None
    """``None`` until the peer tells us"""
    bytes_transferred: int
    speed: float
    """Bytes per second, smoothed"""
    destination: Path | None
    """Downloads: the planned final path, before duplicate numbering"""
    incomplete_path: Path | None
    """Downloads: where the partial data lives, ``None`` for storage without
    files
    """
    local_path: Path | None
    """Downloads: the final path, set when the transfer is ``COMPLETE``.
    Uploads: the shared file
    """
    queue: QueueInfo | None
    retry: RetryInfo | None
    failure: FailureInfo | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    connecting_step: AttemptStep | None
    """The step of the try in progress, while ``CONNECTING`` or
    ``TRANSFERRING``
    """


@dataclass(frozen=True, slots=True)
class TransferStats:
    """What all transfers do together at one moment, speeds are in bytes per
    second

    :param average_upload_speed: of the uploads that were completed, which is
        also what others see with our search results
    :param free_upload_slots: uploads that can start now
    :param queued_uploads: files of ours that others wait for
    """

    download_speed: float
    upload_speed: float
    average_upload_speed: float
    upload_slots: int
    free_upload_slots: int
    queued_uploads: int
