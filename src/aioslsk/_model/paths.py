"""Local paths: ``str`` or ``pathlib`` in, ``Path`` out"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TypeAlias

StrPath: TypeAlias = str | os.PathLike[str]
"""A local filesystem path as the caller writes it

Remote Soulseek paths are plain ``str`` and never go through this
"""


def to_path(value: StrPath, *, absolute: bool = False) -> Path:
    """Convert a :data:`StrPath` to a ``Path``, expanding ``~``

    :param absolute: also make the path absolute without resolving symbolic
        links, as is done for the paths in a ``Config``
    :raise TypeError: ``bytes`` and ``os.PathLike[bytes]`` are not accepted
    """
    raw = os.fspath(value)
    if not isinstance(raw, str):
        raise TypeError(f"paths must be str or os.PathLike[str], not {type(value).__name__}")

    path = Path(raw).expanduser()
    return Path(os.path.abspath(path)) if absolute else path
