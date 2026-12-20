"""What the crash child and the test that runs it have in common"""

import errno
import os
from pathlib import Path
from typing import Any

from aioslsk._core.transfers.fileops import FileOps

INSTALL = 'abc123'
REMOTE = '@@m\\Artist\\Album\\track.flac'
DATA = bytes((i * 31 + i // 256) % 256 for i in range(70_000))

KINDS = ('link', 'placeholder', 'rename')
"""The ways of taking the final name: a hard link, a placeholder file when
links are not available, and a rename as on Windows
"""

POINTS = {
    'link': ['after_link', 'before_commit', 'after_commit'],
    'placeholder': [
        'after_create',
        'after_intent',
        'after_placeholder',
        'after_replace',
        'before_commit',
        'after_commit',
    ],
    'rename': ['after_intent', 'after_rename', 'before_commit', 'after_commit'],
}


def storage_arguments(kind: str) -> dict[str, Any]:
    # The strategy is chosen here, so that it is the same on every system
    if kind == 'placeholder':
        return {'use_links': False, 'platform': 'linux'}

    if kind == 'rename':
        return {'platform': 'win32'}

    return {'platform': 'linux'}


class CrashOps(FileOps):
    """Real file operations that end the process at one named point"""

    def __init__(self, point: str, *, kind: str, across: bool, code: int) -> None:
        self._point = point
        self._kind = kind
        self._across = across
        self._code = code

    def checkpoint(self, name: str) -> None:
        if name == self._point:
            os._exit(self._code)

    def device(self, path: Path) -> int:
        if self._across:
            return 1 if '.incomplete' in str(path) else 2

        return super().device(path)

    def rename(self, source: Path, candidate: Path) -> None:
        # As on Windows: a name that is taken is never replaced
        if self._kind == 'rename' and candidate.exists():
            raise FileExistsError(errno.EEXIST, 'exists', str(candidate))

        super().rename(source, candidate)
