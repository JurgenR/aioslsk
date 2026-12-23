"""What is in a shared directory and is not shared"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path
import re
import sys

from ..._model.config import ExcludeRules, SharedDirectoryConfig

__all__ = ['Exclusions']

# What a finished download is copied to, next to where it goes
STAGING_FILE: re.Pattern[str] = re.compile(r'\.[a-z0-9]{6}-\d+\.tmp')


class Exclusions:
    """The rules for one shared directory

    :param internal: directories of the library itself, that are never shared
    :param follow: also look on the disk where the excluded places lead to
    """

    def __init__(
        self,
        rules: ExcludeRules,
        directory: SharedDirectoryConfig,
        internal: Iterable[Path] = (),
        *,
        follow: bool = True,
    ) -> None:
        self._dot_is_hidden: bool = rules.hidden and sys.platform != 'win32'
        self._hidden: bool = rules.hidden
        self._names: list[tuple[str, re.Pattern[str]]] = [(name, _pattern(name)) for name in rules.names]
        self._patterns: list[tuple[str, re.Pattern[str]]] = [
            (path, _pattern(path)) for path in rules.paths if isinstance(path, str)
        ]
        self._directory: Path = Path(directory.path)
        excluded = [Path(path) for path in directory.exclude]
        excluded += [path for path in rules.paths if isinstance(path, Path)]
        reasons = [(path, f"it is in {path}, which is excluded") for path in excluded]
        reasons += [(path, "it is in the directory of the incomplete downloads") for path in internal]
        self._places: list[tuple[tuple[str, ...], str]] = [
            (_parts(place), reason)
            for path, reason in reasons
            for place in dict.fromkeys((path, path.resolve()) if follow else (path,))
        ]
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
        if not self._places:
            return None

        parts = _parts(path)
        return next((reason for place, reason in self._places if parts[: len(place)] == place), None)


def _parts(path: Path) -> tuple[str, ...]:
    return tuple(part.casefold() for part in path.parts)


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
