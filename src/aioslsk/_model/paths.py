"""Local paths: ``str`` or ``pathlib`` in, ``Path`` out"""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys
from typing import TypeAlias

__all__ = [
    'MAX_NAME_BYTES',
    'StrPath',
    'sanitize_path_component',
    'split_remote_path',
    'to_path',
]

MAX_NAME_BYTES: int = 255
"""The longest file name that the library makes, in UTF-8 bytes. 255 bytes are
never more than 255 UTF-16 units, so the same rule fits NTFS
"""
MAX_EXTENSION_BYTES: int = 32
"""Longer than this, the end of a name is not an extension that is kept"""
MIN_NAME_BYTES: int = 8
REPLACEMENT: str = '_'
REMOTE_SEPARATOR: str = '\\'

# What Windows does not allow in a name, besides the control characters
_PORTABLE_FORBIDDEN = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*\ud800-\udfff]')
_POSIX_FORBIDDEN = re.compile(r'[\x00/\ud800-\udfff]')
_RESERVED = re.compile(
    r'^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9\u00b9\u00b2\u00b3]|LPT[0-9\u00b9\u00b2\u00b3])$',
    re.IGNORECASE,
)

StrPath: TypeAlias = str | os.PathLike[str]
"""A local filesystem path as the caller writes it

Remote Soulseek paths are plain ``str`` and never go through this
"""


def to_path(value: StrPath, *, absolute: bool = False) -> Path:
    """Convert a :data:`StrPath` to a ``Path``, expanding ``~`` where it can
    be expanded

    :param absolute: also make the path absolute without resolving symbolic
        links, as is done for the paths in a ``Config``
    :raise TypeError: ``bytes`` and ``os.PathLike[bytes]`` are not accepted
    """
    raw = os.fspath(value)
    if not isinstance(raw, str):
        raise TypeError(f"paths must be str or os.PathLike[str], not {type(value).__name__}")

    path = Path(raw)
    try:
        path = path.expanduser()

    except RuntimeError:
        # ``~name`` of a user that does not exist, or no home directory: the
        # path is what it says
        pass

    return Path(os.path.abspath(path)) if absolute else path


def split_remote_path(path: str) -> list[str]:
    """The parts of a path as a peer writes it, which is separated by ``\\``

    Empty parts are dropped
    """
    return [part for part in path.split(REMOTE_SEPARATOR) if part]


def sanitize_path_component(
    name: str,
    *,
    portable: bool = True,
    max_bytes: int = MAX_NAME_BYTES,
    reserve: int = 0,
) -> str:
    """Make a name that a peer chose into one file or folder name

    The result is never empty, is not ``.`` or ``..`` and has no separator in
    it. A name that is too long is cut at a character, and the extension is
    kept

    :param portable: use the rules of Windows on every system: the characters
        ``< > : " | ? *`` and the control characters are replaced, so are the
        dots and spaces at the end, and the names of devices (``CON``, ``NUL``,
        ``COM1``...) get a ``_`` in front. Without it only ``/`` and the NUL
        character are replaced. On Windows the rules always apply
    :param max_bytes: the most UTF-8 bytes in the result
    :param reserve: bytes that something added later, such as a number in
        brackets, will take out of ``max_bytes``
    """
    portable = portable or sys.platform == 'win32'
    forbidden = _PORTABLE_FORBIDDEN if portable else _POSIX_FORBIDDEN
    result = forbidden.sub(REPLACEMENT, name)

    if portable:
        result = _fix_end(result)
        if _RESERVED.match(result.split('.', 1)[0].rstrip(' ')):
            result = REPLACEMENT + result

    limit = max(max_bytes - reserve, MIN_NAME_BYTES)
    if len(result.encode('utf-8')) > limit:
        result = _truncate(result, limit)
        if portable:
            result = _fix_end(result)

    if result in ('', '.', '..'):
        return REPLACEMENT

    return result


def _fix_end(name: str) -> str:
    """Windows does not keep the dots and spaces at the end of a name"""
    stripped = name.rstrip('. ')
    return stripped + REPLACEMENT * (len(name) - len(stripped))


def _truncate(name: str, limit: int) -> str:
    """Cut ``name`` to ``limit`` bytes at a character, keeping the extension"""
    stem, dot, extension = name.rpartition('.')
    if not dot or not stem or len(extension.encode('utf-8')) + 1 > MAX_EXTENSION_BYTES:
        stem, extension = name, ''
    else:
        extension = dot + extension

    room = limit - len(extension.encode('utf-8'))
    if room < 1:
        stem, extension, room = name, '', limit

    return stem.encode('utf-8')[:room].decode('utf-8', 'ignore') + extension
