"""What is in a shared directory and is not shared"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
import re
import sys

from ..._model.config import ExcludeRules, SharedDirectoryConfig
from ..._store.db import DATABASE_NAME
from ..._store.lock import LOCK_NAME
from ..._store.remote_shares import DIRECTORY_NAME

__all__ = ['Exclusions']

# What a finished download is copied to, next to where it goes
STAGING_FILE: re.Pattern[str] = re.compile(r'\.[a-z0-9]{6}-\d+\.tmp')
DATA_NAMES: tuple[str, ...] = (
    DATABASE_NAME,
    *(DATABASE_NAME + suffix for suffix in ('-wal', '-shm', '-journal')),
    LOCK_NAME,
    DIRECTORY_NAME,
)
"""What the library itself puts in the data directory"""


class Exclusions:
    """The rules for one shared directory

    :param internal: directories of the library itself, that are never shared
    :param data_directory: where the library keeps its database. Nothing of it
        is shared, unless the shared directory is in it: then only the files of
        the library are left out
    :param install_id: the start of the names of our partial downloads. They
        can be in any directory, the setting for it can have been another one
    :param follow: also look on the disk where the excluded places lead to
    """

    def __init__(
        self,
        rules: ExcludeRules,
        directory: SharedDirectoryConfig,
        internal: Iterable[Path] = (),
        *,
        data_directory: Path | None = None,
        install_id: str | None = None,
        follow: bool = True,
    ) -> None:
        self._dot_is_hidden: bool = rules.hidden and sys.platform != 'win32'
        self._hidden: bool = rules.hidden
        self._names: list[tuple[str, re.Pattern[str]]] = [(name, _pattern(name)) for name in rules.names]
        self._patterns: list[tuple[str, re.Pattern[str]]] = [
            (path, _pattern(path)) for path in rules.paths if isinstance(path, str)
        ]
        self._partial: re.Pattern[str] | None = None
        if install_id is not None:
            self._partial = re.compile(rf'{re.escape(install_id)}-\d+-.*', re.IGNORECASE | re.DOTALL)

        self._directory: Path = Path(directory.path)
        excluded = [Path(path) for path in directory.exclude]
        excluded += [path for path in rules.paths if isinstance(path, Path)]
        own = [(path, "it is in the directory of the incomplete downloads") for path in internal]
        if data_directory is not None:
            places = _private_places(data_directory, self._directory, follow=follow)
            own += [(path, "it is where the client keeps its own data") for path in places]

        own_places = list(_places(own, follow=follow))
        if follow and own_places:
            own_places += _through_link(own_places, self._directory)

        named = [(path, f"it is in {path}, which is excluded") for path in excluded]
        self._places: list[tuple[tuple[str, ...], str]] = [*_places(named, follow=follow), *own_places]
        """Directories and files, also under the path that links lead to"""

    def why(self, parts: Sequence[str]) -> str | None:
        """Why a path inside the directory is not shared, because of itself or
        of a directory it is in. ``None`` when it is, as far as its name says
        """
        for length in range(1, len(parts) + 1):
            reason = self.why_entry(parts[:length], self._directory.joinpath(*parts[:length]))
            if reason is not None:
                return reason

        return None

    def why_entry(self, parts: Sequence[str], path: Path, *, hidden: bool = False) -> str | None:
        """Why a file or directory is not shared because of itself, when what
        it is in is shared

        :param parts: its path inside the directory
        :param path: where it is on disk
        :param hidden: the system says that it is hidden
        """
        name = parts[-1]
        if (hidden and self._hidden) or (self._dot_is_hidden and name.startswith('.')):
            return "it is hidden"

        if STAGING_FILE.fullmatch(name):
            return "it is a download that is not finished"

        for text, pattern in self._names:
            if pattern.fullmatch(name):
                return f"its name matches {text!r}"

        if self._patterns:
            inside = '/'.join(parts)
            for text, pattern in self._patterns:
                if pattern.fullmatch(inside):
                    return f"its path matches {text!r}"

        return self.why_place(path)

    def why_place(self, path: Path) -> str | None:
        """Why nothing is shared from a place on disk"""
        if self._partial is not None and self._partial.fullmatch(path.name):
            return "it is a download that is not finished"

        if not self._places:
            return None

        parts = _parts(path)
        return next((reason for place, reason in self._places if parts[: len(place)] == place), None)


def _parts(path: Path) -> tuple[str, ...]:
    return tuple(part.casefold() for part in path.parts)


def _places(reasons: Iterable[tuple[Path, str]], *, follow: bool) -> Iterator[tuple[tuple[str, ...], str]]:
    for path, reason in reasons:
        for place in dict.fromkeys((path, path.resolve()) if follow else (path,)):
            yield _parts(place), reason


def _through_link(places: Iterable[tuple[tuple[str, ...], str]], share: Path) -> list[tuple[tuple[str, ...], str]]:
    """The places by the path that they have in a shared directory that is
    itself behind a link. Everything in it is looked at by that path
    """
    own, real = _parts(share), _parts(share.resolve())
    if own == real:
        return []

    found: list[tuple[tuple[str, ...], str]] = []
    for place, reason in places:
        if place[: len(real)] == real:
            found.append((own + place[len(real) :], reason))

        elif real[: len(place)] == place:
            # The whole directory is in it
            found.append((own, reason))

    return found


def _private_places(data: Path, share: Path, *, follow: bool) -> list[Path]:
    """What is not shared of the data directory"""
    if share.is_relative_to(data) or (follow and share.resolve().is_relative_to(data.resolve())):
        # Leaving out all of it would leave nothing of the share
        return [data / name for name in DATA_NAMES]

    return [data]


def _pattern(glob: str) -> re.Pattern[str]:
    """The expression for a pattern, in which ``*`` stays inside a name"""
    result = ''
    position = 0
    while position < len(glob):
        if glob.startswith('**/', position):
            result += '(?:.*/)?'
            position += 3
            continue

        if glob.startswith('**', position):
            result += '.*'
            position += 2
            continue

        char = glob[position]
        position += 1
        if char == '*':
            result += '[^/]*'

        elif char == '?':
            result += '[^/]'

        elif char == '[' and (end := glob.find(']', position + (2 if glob[position : position + 1] == '!' else 1))) > 0:
            content = glob[position:end]
            negated = content.startswith('!')
            # Only the range has a meaning in it
            content = re.sub(r'([\\\[\]^&~|])', r'\\\1', content.removeprefix('!'))
            result += f"(?!/)[{'^' if negated else ''}{content}]"
            position = end + 1

        else:
            result += re.escape(char)

    try:
        return re.compile(result, re.IGNORECASE | re.DOTALL)

    except re.error:
        # A range that goes backwards: then it is only text
        return re.compile(re.escape(glob), re.IGNORECASE)
