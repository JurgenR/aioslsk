"""Where the shared directories are for others: the names of their roots

Every file that others see has a path that starts with the root of its share.
The name of a root is the alias in the configuration, or the name of the
directory. That name is chosen once and kept, because the paths that others
have queued start with it

A directory inside another shared one stays where it is, so its root is a
folder of the other one, unless it has an alias

:class:`SharePlan` has everything that follows from one configuration, so that
it is worked out once and not every time that something is looked up
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
from types import MappingProxyType

from ..._model.config import DownloadConfig, ExcludeRules, SharedDirectoryConfig, SharesConfig, incomplete_directory
from ..._model.errors import ShareError
from ..._store.shares_index import SharesIndex, StoredFile
from .exclude import Exclusions

__all__ = [
    'ScanTarget',
    'SharePlan',
    'SharedRoot',
    'local_path',
    'login_name',
    'plan_layout',
    'remote_name',
    'scan_target',
]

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


def login_name() -> str | None:
    """The name of the user of this computer"""
    try:
        return getpass.getuser()

    except (OSError, KeyError, ImportError):
        # There is none, as in some containers. What is raised depends on the
        # version of Python
        return None


def _parent(path: Path, paths: Collection[Path]) -> Path | None:
    return next((parent for parent in path.parents if parent in paths), None)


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


@dataclass(frozen=True, slots=True)
class ScanTarget:
    """A share and everything that decides which files of it are shared

    :param exclude: directories inside it that are not shared
    :param others: the other shared directories
    :param incomplete: the directory of the unfinished downloads
    :param data_directory: where the database is
    :param install_id: the start of the names of our unfinished downloads
    """

    share_id: int
    path: Path
    exclude: tuple[Path, ...]
    rules: ExcludeRules
    follow_symlinks: bool
    others: frozenset[Path]
    incomplete: Path | None
    data_directory: Path | None = None
    install_id: str | None = None

    @property
    def fingerprint(self) -> str:
        """The same for the same rules, to compare with an earlier scan"""
        rules = self.rules
        return json.dumps(
            [
                sorted(map(str, self.exclude)),
                rules.hidden,
                sorted(rules.names),
                sorted([isinstance(path, Path), str(path)] for path in rules.paths),
                self.follow_symlinks,
                sorted(map(str, self.others)),
                None if self.incomplete is None else str(self.incomplete),
                None if self.data_directory is None else str(self.data_directory),
            ]
        )

    def is_stricter(self, before: ScanTarget) -> bool:
        """Whether the path of a file can be excluded now and was not before"""
        now, then = self.rules, before.rules
        return (
            not set(self.exclude) <= set(before.exclude)
            or not set(now.names) <= set(then.names)
            or not set(now.paths) <= set(then.paths)
            or (now.hidden and not then.hidden)
            or self.incomplete not in (None, before.incomplete)
        )

    def exclusions(self, *, follow: bool = True) -> Exclusions:
        """The rules, made in a thread because it looks at the disk

        :param follow: ``False`` does not look at the disk, and leaves out the
            places that excluded links lead to
        """
        internal = [] if self.incomplete is None else [self.incomplete]
        directory = SharedDirectoryConfig(self.path, exclude=self.exclude)
        return Exclusions(
            self.rules,
            directory,
            internal,
            data_directory=self.data_directory,
            install_id=self.install_id,
            follow=follow,
        )


def scan_target(
    share_id: int,
    directory: SharedDirectoryConfig,
    paths: Iterable[Path],
    config: SharesConfig,
    downloads: DownloadConfig,
    index: SharesIndex,
) -> ScanTarget:
    """How a shared directory is scanned with a configuration

    :param paths: all shared directories
    """
    path = Path(directory.path)
    # A link can lead to any of the others
    others = frozenset(
        other for other in paths if other != path and (config.follow_symlinks or other.is_relative_to(path))
    )
    return ScanTarget(
        share_id,
        path,
        tuple(Path(excluded) for excluded in directory.exclude),
        config.exclude,
        config.follow_symlinks,
        others,
        incomplete_directory(downloads),
        index.data_directory,
        index.install_id,
    )


@dataclass(frozen=True, slots=True)
class SharePlan:
    """What is shared with one configuration

    It does not change: who keeps one while they wait for something still has the
    names and ids that belong together
    """

    roots: tuple[SharedRoot, ...]
    """In the order of the configuration, also the ones that are not in the
    index yet
    """
    by_path: Mapping[Path, SharedRoot]
    by_prefix: Mapping[str, SharedRoot]
    _longest_prefix: int
    children: Mapping[Path, frozenset[str]]
    """The folders in a shared directory that are shared directories
    themselves
    """
    ids: Mapping[Path, int]
    """Only of the ones that are in the index, as the next two"""
    targets: Mapping[int, ScanTarget]
    prefixes: Mapping[int, str]

    @classmethod
    def build(
        cls,
        roots: tuple[SharedRoot, ...],
        ids: Mapping[Path, int],
        config: SharesConfig,
        downloads: DownloadConfig,
        index: SharesIndex,
    ) -> SharePlan:
        paths = {root.path: root for root in roots}
        prefixes: dict[str, SharedRoot] = {}
        children: dict[Path, set[str]] = {}
        targets: dict[int, ScanTarget] = {}
        bound: dict[Path, int] = {}
        for root in roots:
            prefixes.setdefault(root.prefix, root)
            if root.parent is not None:
                children.setdefault(root.parent, set()).add(root.folder)

            if root.path in ids:
                share_id = bound[root.path] = ids[root.path]
                targets[share_id] = scan_target(share_id, root.directory, paths, config, downloads, index)

        return cls(
            roots,
            MappingProxyType(paths),
            MappingProxyType(prefixes),
            max(map(len, prefixes), default=0),
            MappingProxyType({path: frozenset(names) for path, names in children.items()}),
            MappingProxyType(bound),
            MappingProxyType(targets),
            MappingProxyType({share_id: paths[path].prefix for path, share_id in bound.items()}),
        )

    def owner(self, path: Path) -> ScanTarget | None:
        """The shared directory that a local path belongs to, which is the
        deepest one around it. ``None`` when that one is not in the index yet
        """
        root = path if path in self.by_path else _parent(path, self.by_path)
        if root is None or root not in self.ids:
            return None

        return self.targets[self.ids[root]]

    def remote_root(self, remote_path: str) -> SharedRoot | None:
        """The shared directory that a path of others is in, the deepest one

        ``None`` for a path in a directory that has another name for others: it
        is not in the one around it any more
        """
        end = remote_path.rfind(SEPARATOR, 0, self._longest_prefix)
        while end >= 0:
            prefix = remote_path[: end + 1]
            root = self.by_prefix.get(prefix)
            if root is not None:
                inside = remote_path[end + 1 :]
                if any(inside.startswith(name + SEPARATOR) for name in self.children.get(root.path, ())):
                    return None

                return root

            end = remote_path.rfind(SEPARATOR, 0, end)

        return None

    def places(self, paths: Iterable[Path]) -> tuple[set[int], dict[int, set[tuple[str, ...]]]]:
        """The shares that paths are or contain, and what they are in others"""
        shares: set[int] = set()
        parts: dict[int, set[tuple[str, ...]]] = {}
        for path in paths:
            shares.update(share_id for root, share_id in self.ids.items() if root.is_relative_to(path))
            # A shared directory in another one is not a part of that one
            target = self.owner(path)
            if target is not None and path != target.path:
                parts.setdefault(target.share_id, set()).add(path.relative_to(target.path).parts)

        return shares, parts
