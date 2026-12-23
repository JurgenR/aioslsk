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
from .walk import is_hidden, is_link

__all__ = ['NotSharedError', 'open_shared', 'why_excluded']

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
    opened = os.open(path, OPEN_FLAGS)
    try:
        # Before there is a file object: making one of a directory fails, and
        # that does not close it
        _check(target, path, os.fstat(opened))
        return os.fdopen(opened, 'rb')

    except BaseException:
        os.close(opened)
        raise


def why_excluded(target: ScanTarget, path: Path) -> str | None:
    """Why nothing is shared from a place inside a share, to run in a thread.
    It does not have to exist

    :return: ``None`` when nothing excludes it
    """
    return _look(target, path, strict=False)[0]


def _check(target: ScanTarget, path: Path, opened: os.stat_result) -> None:
    """Look at the place after the file is opened: whatever is put there later
    is not what is sent
    """
    if not stat.S_ISREG(opened.st_mode):
        raise NotSharedError(f"{path} is not a file")

    reason, real = _look(target, path, strict=True)
    if reason is not None:
        raise NotSharedError(f"{path} is not shared : {reason}")

    if not os.path.samestat(real.lstat(), opened):
        raise NotSharedError(f"{path} was replaced while it was opened")


def _look(target: ScanTarget, path: Path, *, strict: bool) -> tuple[str | None, Path]:
    """Why a place is not shared, and where it is when no link is followed

    :param strict: everything on the way has to be there, for a file that is
        sent. Otherwise the rules say something about what is not there as well
    :raise OSError: something is not there, only when it is strict
    """
    exclusions = target.exclusions()
    parts = path.relative_to(target.path).parts
    linked = False
    for length in range(1, len(parts) + 1):
        place = target.path.joinpath(*parts[:length])
        hidden = False
        try:
            info = place.lstat()
            hidden = is_hidden(info)
            linked = linked or is_link(info)

        except OSError:
            if strict:
                raise

        reason = exclusions.why_entry(parts[:length], place, hidden=hidden)
        if reason is not None:
            return reason, path

    if not linked:
        return None, path

    if not target.follow_symlinks:
        return "it is behind a link, and links are not followed", path

    try:
        real = path.resolve(strict=strict)
        reason = exclusions.why_place(real)
        there = real
        while not strict and not there.exists():
            there = there.parent

        return reason or _in_another_share(target, there), real

    except (OSError, RuntimeError):
        if strict:
            raise

        # Links that lead to each other are an error until Python 3.13
        return "it is behind a link that leads nowhere", path


def _in_another_share(target: ScanTarget, real: Path) -> str | None:
    """Why what a link leads to is not shared here"""
    own = target.path.stat()
    others = []
    for other in target.others:
        try:
            others.append((other, other.stat()))

        except OSError:
            # It is not there, so nothing of it can be found either
            continue

    for folder in (real, *real.parents):
        info = folder.stat()
        if os.path.samestat(info, own):
            return None

        for other, identity in others:
            if os.path.samestat(info, identity):
                return f"it is in {other}, which is shared itself"

    return None
