"""The calls that touch the disk, in one place

Every blocking call that a download makes goes through a :class:`FileOps`, so
a test can make any of them fail, and a crash test can stop the process at a
named point. The methods are plain blocking functions: the caller runs them
in a thread. This is not a public hook
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import shutil
import stat
import sys

__all__ = [
    'COPY_CHUNK',
    'FileOps',
    'long_path',
    'volume_type',
]

COPY_CHUNK: int = 1024 * 1024
LONG_PATH_LIMIT: int = 240
"""Longer than this, Windows needs the ``\\\\?\\`` prefix"""
FILE_ATTRIBUTE_HIDDEN: int = 0x2
VOLUME_NAME_SIZE: int = 261
RENUMBERING: tuple[str, ...] = ('FAT', 'EXFAT')
"""How the names of the file systems begin on which the number of a file
depends on where its name is
"""

_OPEN_FLAGS: int = int(getattr(os, 'O_BINARY', 0)) | int(getattr(os, 'O_NOFOLLOW', 0))


def long_path(path: Path) -> str:
    """The path for a call: on Windows, one that is too long for the usual
    limit gets the prefix that lifts it
    """
    text = os.fspath(path)
    if sys.platform != 'win32' or text.startswith('\\\\?\\') or len(text) < LONG_PATH_LIMIT:
        return text

    absolute = os.path.abspath(text)
    if absolute.startswith('\\\\'):
        return '\\\\?\\UNC\\' + absolute[2:]

    return '\\\\?\\' + absolute


def volume_type(path: Path) -> str:
    """The name of the file system on Windows, such as ``NTFS``. Empty when it
    is not known
    """
    if sys.platform != 'win32':
        return ''

    root = ctypes.create_unicode_buffer(VOLUME_NAME_SIZE)
    name = ctypes.create_unicode_buffer(VOLUME_NAME_SIZE)
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        known = kernel32.GetVolumePathNameW(long_path(path), root, VOLUME_NAME_SIZE) and (
            kernel32.GetVolumeInformationW(root, None, 0, None, None, None, name, VOLUME_NAME_SIZE)
        )
    except (AttributeError, OSError):
        return ''

    return name.value.upper() if known else ''


def _stamp(info: os.stat_result) -> list[int]:
    return [info.st_size, info.st_mtime_ns, info.st_ino]


class FileOps:
    """The blocking calls, as methods that can be replaced

    ``checkpoint`` is called at the named points where a crash is of
    interest, it does nothing here
    """

    moves_open_files: bool = sys.platform != 'win32'
    """Whether a file can get another name while it is open"""

    def checkpoint(self, name: str) -> None:
        """A named point of the finalisation, for tests"""

    def makedirs(self, path: Path) -> None:
        os.makedirs(long_path(path), exist_ok=True)

    def hide(self, path: Path) -> None:
        """Hide a folder on Windows, where a dot does not do it. Best effort"""
        if sys.platform != 'win32':
            return

        try:
            ctypes.windll.kernel32.SetFileAttributesW(long_path(path), FILE_ATTRIBUTE_HIDDEN)  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            pass

    def open_new(self, path: Path) -> int:
        """Create a file that must not be there, for writing and appending"""
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | _OPEN_FLAGS
        return os.open(long_path(path), flags, 0o666)

    def open_append(self, path: Path) -> int:
        """Open a file that is there, for appending. It is not a link"""
        return os.open(long_path(path), os.O_WRONLY | os.O_APPEND | _OPEN_FLAGS)

    def open_read(self, path: Path) -> int:
        return os.open(long_path(path), os.O_RDONLY | _OPEN_FLAGS)

    def stamp_open(self, fd: int) -> list[int]:
        """The :meth:`stamp` of a file that is open, whatever its name is by
        now
        """
        return _stamp(os.fstat(fd))

    def renumbers(self, path: Path) -> bool:
        """Whether the disk is one of Windows that gives a file another number
        when it is moved
        """
        return volume_type(path).startswith(RENUMBERING)

    def read_at(self, path: Path, offset: int, size: int) -> tuple[bytes, list[int], list[int]]:
        """Read from a file that is not kept open. Fewer bytes than ``size``
        when the file ends

        :return: the bytes, and the :meth:`stamp` of the file before and after
            it was read
        """
        with open(long_path(path), 'rb') as file:
            before = os.fstat(file.fileno())
            file.seek(offset)
            data = file.read(size)
            return data, _stamp(before), _stamp(os.fstat(file.fileno()))

    def write(self, fd: int, data: bytes | memoryview) -> int:
        return os.write(fd, data)

    def truncate(self, fd: int, size: int) -> None:
        os.ftruncate(fd, size)

    def fsync(self, fd: int) -> None:
        os.fsync(fd)

    def close(self, fd: int) -> None:
        os.close(fd)

    def fsync_path(self, path: Path) -> None:
        """Make the content of a file that is closed durable"""
        # Windows flushes only a file that is open for writing
        access = os.O_RDWR if sys.platform == 'win32' else os.O_RDONLY
        fd = os.open(long_path(path), access | getattr(os, 'O_BINARY', 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def fsync_dir(self, path: Path) -> None:
        """Make a change of the names in a folder durable, where that is a
        thing: Windows cannot open a folder
        """
        if sys.platform == 'win32':
            return

        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def stat_size(self, path: Path) -> int | None:
        """The size of a regular file, ``None`` when it is not there"""
        try:
            info = os.stat(long_path(path))
        except FileNotFoundError:
            return None

        return info.st_size

    def file_size(self, path: Path) -> int | None:
        """The size of a regular file, ``None`` when there is none or when
        something else has the name, such as a symbolic link
        """
        try:
            info = os.stat(long_path(path), follow_symlinks=False)
        except FileNotFoundError:
            return None

        return info.st_size if stat.S_ISREG(info.st_mode) else None

    def names(self, directory: Path) -> list[str]:
        """The names in a folder, none when it is not there"""
        try:
            return os.listdir(long_path(directory))
        except FileNotFoundError:
            return []

    def stamp(self, path: Path) -> list[int] | None:
        """What identifies the data of a file as it is now: its size, when it
        was last written and which file it is. ``None`` when it is not there
        """
        try:
            info = os.stat(long_path(path))
        except FileNotFoundError:
            return None

        return _stamp(info)

    def identity(self, path: Path) -> list[int] | None:
        """Which file a name is: the device and the number on it. ``None``
        when it is not there
        """
        try:
            info = os.stat(long_path(path), follow_symlinks=False)
        except FileNotFoundError:
            return None

        return [info.st_dev, info.st_ino]

    def links(self, path: Path) -> int:
        """How many names a file has"""
        return os.stat(long_path(path)).st_nlink

    def device(self, path: Path) -> int:
        return os.stat(long_path(path)).st_dev

    def free_space(self, path: Path) -> int:
        return shutil.disk_usage(long_path(path)).free

    def link(self, source: Path, candidate: Path) -> None:
        os.link(long_path(source), long_path(candidate))

    def rename(self, source: Path, candidate: Path) -> None:
        os.rename(long_path(source), long_path(candidate))

    def replace(self, source: Path, candidate: Path) -> None:
        os.replace(long_path(source), long_path(candidate))

    def unlink(self, path: Path) -> None:
        os.unlink(long_path(path))

    def create_placeholder(self, path: Path) -> None:
        """Take a name with an empty file, which fails when it is taken"""
        fd = os.open(long_path(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN_FLAGS, 0o666)
        os.close(fd)

    def copy(self, source: Path, staging: Path) -> None:
        """Copy a file to a file that is made new, in steps so a crash test
        can stop it half way
        """
        with open(long_path(source), 'rb') as reader, open(long_path(staging), 'wb') as writer:
            first = True
            while chunk := reader.read(COPY_CHUNK):
                writer.write(chunk)
                if first:
                    first = False
                    writer.flush()
                    self.checkpoint('during_copy')

            writer.flush()
            os.fsync(writer.fileno())
