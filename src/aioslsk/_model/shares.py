"""Values about the shared files"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .enums import ShareStatus
from .types import ShareId

__all__ = ['AudioAttributes', 'ScanIssue', 'ScanResult', 'ShareScanResult']


@dataclass(frozen=True, slots=True)
class AudioAttributes:
    """What is known about an audio file, ``None`` for what is not"""

    bitrate: int | None = None
    """In kbit/s"""
    duration: int | None = None
    """In seconds"""
    vbr: bool | None = None
    """Whether the bitrate is variable"""
    sample_rate: int | None = None
    """In Hz"""
    bit_depth: int | None = None


@dataclass(frozen=True, slots=True)
class ScanIssue:
    """Something that a scan could not share, and why"""

    path: Path
    reason: str


@dataclass(frozen=True, slots=True)
class ShareScanResult:
    """What a scan found in one shared directory

    :param status: ``PENDING_SCAN`` when the scan did not get to the end of it
    """

    share_id: ShareId
    path: Path
    status: ShareStatus
    added: int
    updated: int
    removed: int
    unchanged: int


@dataclass(frozen=True, slots=True)
class ScanResult:
    """What a scan did

    :param metadata_read: files whose attributes were read
    :param metadata_failed: files whose attributes could not be read, they are
        shared without
    :param excluded: files and directories that a rule excludes
    :param skipped: files and directories that could not be shared
    :param errors: what was skipped and why, the first 1000
    :param cancelled: it was stopped before the end. What was found until then
        is shared
    """

    started_at: datetime
    duration: timedelta
    shares: tuple[ShareScanResult, ...]
    metadata_read: int
    metadata_failed: int
    excluded: int
    skipped: int
    errors: tuple[ScanIssue, ...]
    cancelled: bool
