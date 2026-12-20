"""The exclusive lock on a data directory

SQLite coordinates the writes of two clients, not their view of the transfers
nor the files they own, so only one client at a time may use a directory
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import sys
from typing import BinaryIO

from .._model.errors import DataDirLockedError

__all__ = ['LOCK_NAME', 'DataDirLock']

logger = logging.getLogger(__name__)

LOCK_NAME: str = 'lock'


class DataDirLock:
    """Holds ``<directory>/lock`` for as long as it is acquired

    The lock belongs to the open file, so it goes away with the process and
    nothing is left to clean up after a crash. Network filesystems may not
    honour it
    """

    def __init__(self, directory: Path) -> None:
        self.directory: Path = directory
        self._file: BinaryIO | None = None

    @property
    def held(self) -> bool:
        return self._file is not None

    def acquire(self) -> None:
        """Take the lock without waiting

        :raise DataDirLockedError: another client holds it
        """
        if self._file is not None:
            raise RuntimeError("the lock is held already")

        file = open(self.directory / LOCK_NAME, 'a+b')
        try:
            _lock(file)
        except OSError as exc:
            file.close()
            raise DataDirLockedError(self.directory) from exc
        except BaseException:
            file.close()
            raise

        self._file = file

    def release(self) -> None:
        file, self._file = self._file, None
        if file is None:
            return

        try:
            _unlock(file)
        except OSError:
            logger.debug("unlocking %s failed", self.directory, exc_info=True)
        finally:
            file.close()


if sys.platform == 'win32':
    import msvcrt

    def _lock(file: BinaryIO) -> None:
        # One byte at the start of the file, written first so there is one to lock
        file.seek(0, os.SEEK_END)
        if file.tell() == 0:
            file.write(b'\0')
            file.flush()
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(file: BinaryIO) -> None:
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(file: BinaryIO) -> None:
        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(file: BinaryIO) -> None:
        fcntl.flock(file.fileno(), fcntl.LOCK_UN)
