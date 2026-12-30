"""Where a download goes: the folder a layout or a policy gives, the name,
and the check that nothing leaves the download directory

Nothing here touches the disk. What is stored with a transfer when it is
queued is a :class:`PlannedDestination`, and the path is made from it when the
download finishes, from the download directory as it is then
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import errno
import os
from pathlib import Path, PurePath
import re
import sys
from typing import TYPE_CHECKING
import unicodedata

from ...._model.config import INCOMPLETE_DIRECTORY, DownloadConfig
from ...._model.errors import UnsafeDownloadPathError
from ...._model.hooks import Destination, DestinationPolicy, DestinationRequest
from ...._model.paths import StrPath, sanitize_path_component, split_remote_path, to_path
from ...._util.config_view import ConfigView

if TYPE_CHECKING:
    from ..record import TransferRecord

__all__ = [
    'NAME_RESERVE',
    'DestinationPlanner',
    'PlannedDestination',
    'is_inside',
]

NAME_RESERVE: int = 8
"""Bytes that a name leaves free for `` (n)``, which a finished download
can get when the name is taken
"""
SHARE_ROOT_PREFIX: str = '@@'
LAYOUT_SEPARATOR: str = '/'
NUMBERED: re.Pattern[str] = re.compile(r' \([1-9][0-9]*\)$')


@dataclass(frozen=True, slots=True)
class PlannedDestination:
    """What is stored of the destination of a download

    The overrides are as the caller gave them. ``layout_dir`` is where the
    layout or the policy put the download, below the download directory and
    with ``/`` between the folders
    """

    layout_dir: str
    directory_override: str | None = None
    filename_override: str | None = None


def is_inside(path: PurePath, root: PurePath) -> bool:
    """Whether a path stays in ``root``, by its name alone: nothing is looked
    up on the disk, ``..`` is resolved and links are not followed
    """
    path_text = os.path.normcase(os.path.abspath(path))
    root_text = os.path.normcase(os.path.abspath(root))
    try:
        return os.path.commonpath([path_text, root_text]) == root_text
    except ValueError:  # another drive
        return False


def _relative_parts(text: str, what: str) -> list[str]:
    """The folders of a relative path that the application wrote, refusing
    one that leaves its start
    """
    parts = [part for part in text.replace('\\', '/').split('/') if part not in ('', '.')]
    if '..' in parts:
        raise UnsafeDownloadPathError(text, f"the {what} goes above the download directory")

    if any('\0' in part for part in parts):
        raise UnsafeDownloadPathError(text, f"the {what} has a NUL in a name")

    if any(os.path.splitdrive(part)[0] for part in parts):
        raise UnsafeDownloadPathError(text, f"the {what} has a drive in it")

    return parts


class _FolderNames:
    """The local names of the folders of a user: in the same local folder two
    of them have different names
    """

    def __init__(self, portable: bool) -> None:
        self._portable: bool = portable
        # Where capitals make no difference for the disk they make none here
        self._fold: bool = portable or sys.platform in ('win32', 'darwin')
        self._used: dict[tuple[str, ...], dict[tuple[str, ...], str]] = {}
        """By local folder, the remote folders in it with the name they have"""

    def _key(self, name: str) -> str:
        return unicodedata.normalize('NFC', name).casefold() if self._fold else name

    def use(self, local: tuple[str, ...], remote: tuple[str, ...]) -> None:
        """Files of a remote folder go to a local one. So do the folders that
        it is in, as far up as the names are the same. A folder that somebody
        chose another name for says nothing
        """
        while local and remote and _is_name_of(local[-1], remote[-1], portable=self._portable):
            names = self._used.setdefault(tuple(map(self._key, local[:-1])), {})
            if remote in names:
                return

            names[remote] = local[-1]
            local, remote = local[:-1], remote[:-1]

    def choose(self, paths: Iterable[tuple[str, ...]], depth: int, base: tuple[str, ...]) -> dict[tuple[str, ...], str]:
        """Name folders, by their whole remote path

        :param paths: the ones that they are in are named too
        :param depth: how many of the first folders are left out
        :param base: the local folder that they are put in
        """
        inside: dict[tuple[str, ...], dict[str, None]] = {}
        for path in dict.fromkeys(paths):
            for end in range(depth, len(path)):
                inside.setdefault(path[:end], {})[path[end]] = None

        # A folder comes after the one that it is in
        found: dict[tuple[str, ...], str] = {}
        places: dict[tuple[str, ...], tuple[str, ...]] = {}
        for parent, folders in inside.items():
            place = places.setdefault(parent, tuple(map(self._key, base)))
            for folder, name in self._distinct(parent, folders, self._used.get(place, {})).items():
                found[*parent, folder] = name
                places[*parent, folder] = (*place, self._key(name))

        return found

    def _distinct(
        self, parent: tuple[str, ...], folders: Iterable[str], used: dict[tuple[str, ...], str]
    ) -> dict[str, str]:
        """Make the names of folders safe, with a number where that gives a
        name that another one has

        :param used: the names that remote folders have in the same place
        """
        names: dict[str, str] = {}
        taken = set(map(self._key, used.values()))
        changed: list[tuple[str, str]] = []
        for folder in folders:
            name = sanitize_path_component(folder, portable=self._portable)
            if (own := used.get((*parent, folder))) is not None:
                names[folder] = own
            elif name == folder and self._key(name) not in taken:
                names[folder] = name
                taken.add(self._key(name))
            else:
                changed.append((folder, name))

        # After the names that are good as they are, so that those stay
        numbers: dict[str, int] = {}
        for folder, safe in changed:
            name, number = safe, numbers.get(self._key(safe), 0)
            while self._key(name) in taken:
                number += 1
                name = _numbered_folder(folder, f' ({number})', portable=self._portable)

            numbers[self._key(safe)] = number
            names[folder] = name
            taken.add(self._key(name))

        return names


class DestinationPlanner:
    """Works out where downloads go

    :param config: the download settings, read when they are used
    :param policy: replaces the layout when it is set
    """

    def __init__(self, config: ConfigView[DownloadConfig], policy: DestinationPolicy | None = None) -> None:
        self._config: ConfigView[DownloadConfig] = config
        self._policy: DestinationPolicy | None = policy

    # When it is queued

    def plan(
        self,
        username: str,
        remote_path: str,
        *,
        size: int | None = None,
        directory: StrPath | None = None,
        filename: str | None = None,
    ) -> PlannedDestination:
        """Decide where a download goes, with what the caller asked for

        :param directory: absolute, or relative to the download directory
        :param filename: replaces the remote name, it is made safe like any
            name
        :raise UnsafeDownloadPathError: a path of the application, the
            ``directory`` or the result of the policy, leaves the download
            directory or cannot be used
        """
        layout_dir, policy_filename = self._layout(username, remote_path, size)
        override = None if directory is None else self._directory(directory)
        name_override = filename if filename is not None else policy_filename
        planned = PlannedDestination(layout_dir, override, name_override)
        self._check_inside(planned)
        return planned

    def plan_below(
        self,
        directories: Iterable[str],
        depth: int,
        base: str | None = None,
        existing: Iterable[tuple[str, PlannedDestination]] = (),
    ) -> dict[str, PlannedDestination]:
        """Decide where the files of a folder download go: they keep the
        folders that they are in, the layout and the policy have no say in it

        Two folders of the user stay two folders, also when their names are
        the same after they were made safe, and when one of them was downloaded
        before

        This can take long for many directories, nothing of the planner is
        changed so it can run in a thread

        :param directories: all remote directories that have a file
        :param depth: how many of the first folders are left out
        :param base: what the folders are put in, from :meth:`override`.
            Without it that is the download directory
        :param existing: where the files of remote directories of this user go
            already. A folder keeps the name that it has there
        :return: by remote directory
        """
        folders = {directory: tuple(split_remote_path(directory)) for directory in directories}
        names = _FolderNames(self._config().portable_filenames)
        for directory, plan in existing:
            names.use(self._local_parts(plan), tuple(split_remote_path(directory)))

        found = names.choose(folders.values(), depth, self._local_parts(self._plan_in(base, [])))
        return {
            directory: self._plan_in(base, [found[path[: end + 1]] for end in range(depth, len(path))])
            for directory, path in folders.items()
        }

    def _local_parts(self, plan: PlannedDestination) -> tuple[str, ...]:
        """The folders of a plan from the root of the disk on, to compare it
        with another one
        """
        relative = plan.directory_override if plan.directory_override is not None else plan.layout_dir
        return Path(os.path.abspath(Path(self._config().directory or '', relative))).parts

    @staticmethod
    def _plan_in(base: str | None, names: list[str]) -> PlannedDestination:
        if base is None:
            return PlannedDestination(LAYOUT_SEPARATOR.join(names))

        if Path(base).is_absolute():
            return PlannedDestination('', str(Path(base, *names)))

        return PlannedDestination('', LAYOUT_SEPARATOR.join([base, *names] if base else names))

    def override(self, directory: StrPath) -> str:
        """The directory that a caller chose, as it is stored

        :param directory: absolute, or relative to the download directory
        :raise UnsafeDownloadPathError: it leaves the download directory or
            cannot be used
        """
        override = self._directory(directory)
        self._check_inside(PlannedDestination('', override))
        return override

    def _check_inside(self, plan: PlannedDestination) -> None:
        """Refuse a directory that leaves the download directory as it is now,
        so that the caller hears of it when the download is queued and not
        after the whole file came in. Names only, nothing is looked up
        """
        try:
            self._directory_of(plan)
        except OSError:
            return  # there is nothing to compare with yet, ``target()`` asks again

    def _directory(self, directory: StrPath) -> str:
        path = _as_path(directory, "directory")
        if path.is_absolute():
            return str(path)

        parts = _relative_parts(os.fspath(directory), "directory")
        return LAYOUT_SEPARATOR.join(parts)

    def _layout(self, username: str, remote_path: str, size: int | None) -> tuple[str, str | None]:
        if self._policy is not None:
            return self._from_policy(self._policy, DestinationRequest(username, remote_path, size))

        return self._from_template(self._config().layout, username, remote_path), None

    def _from_policy(self, policy: DestinationPolicy, request: DestinationRequest) -> tuple[str, str | None]:
        result: Destination = policy(request)
        path = _as_path(result.directory, "directory of the policy")
        if path.is_absolute():
            raise UnsafeDownloadPathError(str(path), "a policy gives a directory below the download directory")

        parts = _relative_parts(os.fspath(result.directory), "directory of the policy")
        filename = result.filename
        if filename is not None and (filename in ('', '.', '..') or any(c in filename for c in '/\\\0')):
            raise UnsafeDownloadPathError(filename, "the file name of the policy is not one name")

        return LAYOUT_SEPARATOR.join(parts), filename

    def _from_template(self, template: str, username: str, remote_path: str) -> str:
        config = self._config()
        folders = split_remote_path(remote_path)[:-1]
        if folders and folders[0].startswith(SHARE_ROOT_PREFIX):
            folders = folders[1:]

        def clean(name: str) -> str:
            return sanitize_path_component(name, portable=config.portable_filenames)

        values = {
            'username': clean(username),
            'parent': clean(folders[-1]) if folders else '',
            'path': LAYOUT_SEPARATOR.join(clean(folder) for folder in folders),
        }

        parts: list[str] = []
        for segment in template.replace('\\', LAYOUT_SEPARATOR).split(LAYOUT_SEPARATOR):
            for part in segment.format(**values).split(LAYOUT_SEPARATOR):
                if part in ('', '.'):
                    continue

                if part == '..':
                    raise UnsafeDownloadPathError(template, "the layout goes above the download directory")

                parts.append(clean(part))

        return LAYOUT_SEPARATOR.join(parts)

    # When it finishes

    def download_directory(self) -> Path:
        """Where finished downloads go now

        :raise OSError: there is none set
        """
        directory = self._config().directory
        if directory is None:
            raise OSError(errno.ENOENT, "no download directory is set")

        return Path(directory)

    def incomplete_directory(self) -> Path:
        """Where unfinished downloads are kept now

        :raise OSError: there is none set
        """
        config = self._config()
        if config.incomplete_directory is not None:
            return Path(config.incomplete_directory)

        return self.download_directory() / INCOMPLETE_DIRECTORY

    def _directory_of(self, plan: PlannedDestination) -> Path:
        override = None if plan.directory_override is None else Path(plan.directory_override)
        if override is not None and override.is_absolute():
            return override  # the application chose it, it is not inside anything

        root = self.download_directory()
        relative = plan.directory_override if plan.directory_override is not None else plan.layout_dir
        names = [part for part in relative.split(LAYOUT_SEPARATOR) if part]
        if any(os.path.splitdrive(name)[0] for name in names):
            raise UnsafeDownloadPathError(relative, "the directory has a drive in it")

        directory = root.joinpath(*names)
        if not is_inside(directory, root):
            raise UnsafeDownloadPathError(str(directory), "the directory is not inside the download directory")

        return directory

    def target_of(self, record: TransferRecord) -> Path:
        """The path the download of a stored transfer is put at

        :raise OSError: see :meth:`target`
        :raise UnsafeDownloadPathError: see :meth:`target`
        """
        data = record.data
        plan = PlannedDestination(data.layout_dir or '', data.directory_override, data.filename_override)
        return self.target(plan, record.remote_path)

    def target(self, plan: PlannedDestination, remote_path: str) -> Path:
        """The path a download is put at, before a number is added when the
        name is taken

        :raise OSError: the plan is relative and there is no download directory
        :raise UnsafeDownloadPathError: the result leaves the download
            directory, which a stored plan cannot do unless the file was
            changed
        """
        config = self._config()
        directory = self._directory_of(plan)
        if plan.filename_override is not None:
            name = plan.filename_override
        else:
            remote_parts = split_remote_path(remote_path)
            name = remote_parts[-1] if remote_parts else ''

        return directory / sanitize_path_component(name, portable=config.portable_filenames, reserve=NAME_RESERVE)


def _as_path(value: StrPath, what: str) -> Path:
    """The path of a directory that a caller or a policy gave

    :raise UnsafeDownloadPathError: it cannot be a path, it has a NUL in it
    """
    if '\0' in os.fspath(value):
        raise UnsafeDownloadPathError(os.fspath(value), f"the {what} has a NUL in it")

    return to_path(value)


def _numbered_folder(folder: str, suffix: str, *, portable: bool) -> str:
    return sanitize_path_component(folder, portable=portable, reserve=len(suffix)) + suffix


def _is_name_of(name: str, folder: str, *, portable: bool) -> bool:
    """Whether a folder of a user can have got this local name"""
    if name == sanitize_path_component(folder, portable=portable):
        return True

    numbered = NUMBERED.search(name)
    return numbered is not None and name == _numbered_folder(folder, numbered[0], portable=portable)
