"""Values about the shared files"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

__all__ = ['AudioAttributes', 'ScanIssue']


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
