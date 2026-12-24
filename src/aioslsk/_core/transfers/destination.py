"""Where a download goes: the folder a layout or a policy gives, the name,
and the check that nothing leaves the download directory

Nothing here touches the disk. What is stored with a transfer when it is
queued is a :class:`PlannedDestination`, and the path is made from it when the
download finishes, from the download directory as it is then
"""

from __future__ import annotations

from dataclasses import dataclass
import errno
import os
from pathlib import Path, PurePath
from typing import TYPE_CHECKING

from ..._model.config import INCOMPLETE_DIRECTORY, DownloadConfig
from ..._model.errors import UnsafeDownloadPathError
from ..._model.hooks import Destination, DestinationPolicy, DestinationRequest
from ..._model.paths import StrPath, sanitize_path_component, split_remote_path, to_path
from ..._util.config_view import ConfigView

if TYPE_CHECKING:
    from .record import TransferRecord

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

    def plan_below(self, remote_path: str, depth: int, base: str | None = None) -> PlannedDestination:
        """Decide where a file of a folder download goes: it keeps the folders
        that it is in, the layout and the policy have no say in it

        :param depth: how many of the first folders are left out
        :param base: what the folders are put in, from :meth:`override`.
            Without it that is the download directory
        """
        portable = self._config().portable_filenames
        folders = split_remote_path(remote_path)[depth:-1]
        names = [sanitize_path_component(folder, portable=portable) for folder in folders]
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
