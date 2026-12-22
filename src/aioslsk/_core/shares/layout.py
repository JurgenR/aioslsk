"""Where the shared directories are for others: the names of their roots

Every file that others see has a path that starts with the root of its share.
The name of a root is the alias in the configuration, or the name of the
directory. That name is chosen once and kept, because the paths that others
have queued start with it

A directory inside another shared one stays where it is, so its root is a
folder of the other one, unless it has an alias
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
import getpass
import os
from pathlib import Path

from ..._model.config import SharedDirectoryConfig
from ..._model.errors import ShareError
from ..._store.shares_index import StoredFile

__all__ = ['SharedRoot', 'extension_of', 'local_path', 'login_name', 'plan_layout', 'remote_name']

SEPARATOR: str = '\\'
REPLACEMENT: str = '_'
FALLBACK_NAME: str = 'Shared'


@dataclass(frozen=True, slots=True)
class SharedRoot:
    """A shared directory and its place for others"""

    directory: SharedDirectoryConfig
    path: Path
    name: str
    """What the paths of its files start with"""
    default_name: str | None
    """The name when it was chosen, ``None`` when it comes from an alias or from
    the directory around it
    """
    parent: Path | None
    """The shared directory that it is in"""
    folder: str
    """Its folder in the parent"""

    @property
    def prefix(self) -> str:
        return self.name + SEPARATOR


def plan_layout(
    directories: Collection[SharedDirectoryConfig], chosen: Mapping[Path, str], login: str | None
) -> tuple[SharedRoot, ...]:
    """Give every shared directory its place, in the order of the configuration

    :param chosen: the names that were chosen before
    :param login: the name of the user of this computer, which is not told to
        others
    :raise ShareError: an alias is the name that was chosen before for another
        directory. That one is not given another name: what others have queued
        from it would fail
    """
    by_path = {Path(directory.path): directory for directory in directories}
    parents = {path: _parent(path, by_path) for path in by_path}
    own_name = [path for path, directory in by_path.items() if directory.alias is None and parents[path] is None]

    taken = {directory.alias.casefold() for directory in directories if directory.alias is not None}
    names: dict[Path, str] = {}
    for path in own_name:
        name = chosen.get(path)
        if name is None:
            continue

        if name.casefold() in taken:
            for other, directory in by_path.items():
                if directory.alias is not None and directory.alias.casefold() == name.casefold():
                    raise ShareError(other, f"the alias {directory.alias!r} is the name of {path}")

            # Chosen while the other one did not need its name
            continue

        names[path] = name
        taken.add(name.casefold())

    for path in own_name:
        if path not in names:
            names[path] = _free_name(_default_name(path, login), taken)
            taken.add(names[path].casefold())

    roots: dict[Path, SharedRoot] = {}
    # The parents come before what is in them
    for path in sorted(by_path, key=lambda path: len(path.parts)):
        directory, parent = by_path[path], parents[path]
        folder = '' if parent is None else SEPARATOR.join(map(remote_name, path.relative_to(parent).parts))
        if directory.alias is not None:
            name = directory.alias

        elif parent is not None:
            name = roots[parent].prefix + folder

        else:
            name = names[path]

        roots[path] = SharedRoot(directory, path, name, names.get(path), parent, folder)

    return tuple(roots[path] for path in by_path)


def local_path(directory: Path, file: StoredFile) -> Path:
    """Where a file of a shared directory is on disk"""
    # The local one is a path of this system, where a backslash can be a part of
    # a name
    folder = file.folder.replace(SEPARATOR, os.sep) if file.local_folder is None else file.local_folder
    return directory.joinpath(folder, file.name if file.local_name is None else file.local_name)


def extension_of(name: str) -> str:
    """In lower case and without the dot, empty when there is none"""
    return os.path.splitext(name)[1][1:].lower()


def login_name() -> str | None:
    """The name of the user of this computer"""
    try:
        return getpass.getuser()

    except (OSError, KeyError, ImportError):
        # There is none, as in some containers. What is raised depends on the
        # version of Python
        return None


def _parent(path: Path, paths: Collection[Path]) -> Path | None:
    around = [other for other in paths if other != path and path.is_relative_to(other)]
    return max(around, key=lambda other: len(other.parts), default=None)


def remote_name(name: str) -> str:
    """The name of a folder for others, for whom a backslash separates"""
    return name.replace(SEPARATOR, REPLACEMENT)


def _default_name(path: Path, login: str | None) -> str:
    name = remote_name(path.name).strip()
    if not name or (login is not None and name.casefold() == login.casefold()):
        return FALLBACK_NAME

    return name


def _free_name(name: str, taken: Collection[str]) -> str:
    result, number = name, 1
    while result.casefold() in taken:
        number += 1
        result = f'{name}{number}'

    return result
