"""Opening a shared file to send it

The index says what was there during the last scan. What is on that place now
can be something else, such as a link to a file that is not shared, so what a
scan looks at is looked at again for the file that was opened
"""

from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
from typing import BinaryIO

from .scanner import ScanTarget
from .walk import is_link

__all__ = ['NotSharedError', 'open_shared']

if sys.platform == 'win32':
    OPEN_FLAGS: int = os.O_RDONLY | os.O_BINARY

else:
    # Without waiting for the other side of a pipe
    OPEN_FLAGS: int = os.O_RDONLY | os.O_NONBLOCK


class NotSharedError(Exception):
    """What is on the place of a shared file is not shared"""


def open_shared(target: ScanTarget, path: Path) -> BinaryIO:
    """Open a file of a share, to run in a thread

    :raise NotSharedError: a scan would not share it
    :raise OSError: it is not there, or cannot be read
    """
    file = os.fdopen(os.open(path, OPEN_FLAGS), 'rb')
    try:
        _check(target, path, os.fstat(file.fileno()))

    except BaseException:
        file.close()
        raise

    return file


def _check(target: ScanTarget, path: Path, opened: os.stat_result) -> None:
    """Look at the place after the file is opened: whatever is put there later
    is not what is sent
    """
    if not stat.S_ISREG(opened.st_mode):
        raise NotSharedError(f"{path} is not a file")

    exclusions = target.exclusions()
    parts = path.relative_to(target.path).parts
    reason = exclusions.why(parts)
    real = path
    if any(is_link(target.path.joinpath(*parts[:length]).lstat()) for length in range(1, len(parts) + 1)):
        if not target.follow_symlinks:
            raise NotSharedError(f"{path} is behind a link")

        real = path.resolve(strict=True)
        reason = reason or exclusions.why_place(real) or _in_another_share(target, real)

    if reason is not None:
        raise NotSharedError(f"{path} is not shared : {reason}")

    if not os.path.samestat(real.lstat(), opened):
        raise NotSharedError(f"{path} was replaced while it was opened")


def _in_another_share(target: ScanTarget, real: Path) -> str | None:
    """Why a file that a link leads to is not shared here"""
    own = target.path.stat()
    others = []
    for other in target.others:
        try:
            others.append((other, other.stat()))

        except OSError:
            # It is not there, so nothing of it can be found either
            continue

    for folder in real.parents:
        info = folder.stat()
        if os.path.samestat(info, own):
            return None

        for other, identity in others:
            if os.path.samestat(info, identity):
                return f"it is in {other}, which is shared itself"

    return None
