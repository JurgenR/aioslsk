"""``client.shares``: the shared directories and their scans"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import replace
import os
from pathlib import Path
from types import EllipsisType
from typing import Protocol, TypeVar

from .._model.config import Config, SharedDirectoryConfig
from .._model.enums import ShareAccess
from .._model.errors import ShareError
from .._model.paths import StrPath, to_path
from .._model.shares import (
    DirectoryListing,
    ScanResult,
    SearchMatches,
    SharedDirectorySnapshot,
    SharedFile,
    ShareStats,
)
from .._model.types import ShareId
from .run import RunAccess

__all__ = ['Shares']

T = TypeVar('T')


class SharesComponent(Protocol):
    @property
    def scan_running(self) -> bool: ...
    def directories(self) -> tuple[SharedDirectorySnapshot, ...]: ...
    def stats(self) -> ShareStats: ...
    def get_file(self, remote_path: str) -> SharedFile | None: ...
    async def list_directory(self, remote_directory: str, as_user: str | None) -> DirectoryListing: ...
    async def search(self, query: str, as_user: str | None, limit: int) -> SearchMatches: ...
    async def refresh(self, paths: Iterable[Path]) -> ScanResult: ...
    async def check_directory(self, path: Path) -> None: ...
    def leave_unscanned(self, path: Path) -> None: ...
    def end_unscanned(self, path: Path) -> None: ...
    async def updated(self) -> None: ...
    async def scan(self, share_ids: Collection[int] | None, *, full: bool) -> ScanResult: ...
    async def cancel_scan(self) -> None: ...
    async def why_excluded(self, path: Path) -> str | None: ...


class SharesRun(Protocol):
    """What the facade needs of a run"""

    @property
    def shares(self) -> SharesComponent: ...


class Shares:
    """The shared directories are settings: adding, changing and removing one
    changes the configuration. While the client is stopped that is done with
    :meth:`.Client.update_config`

    What is in them is found by a scan. One runs when the client starts and
    when a directory is added, and when the application asks for it. The files
    are not watched

    :param access: gives the run that is current
    :param mutate: changes the configuration, see
        :meth:`.ConfigHolder.mutate_config`
    """

    def __init__(
        self,
        access: RunAccess[SharesRun],
        mutate: Callable[[Callable[[Config], Config]], Awaitable[None]],
    ) -> None:
        self._access: RunAccess[SharesRun] = access
        self._mutate: Callable[[Callable[[Config], Config]], Awaitable[None]] = mutate

    # The directories

    @property
    def directories(self) -> tuple[SharedDirectorySnapshot, ...]:
        """The shared directories, in the order of the configuration. While the
        client is stopped these are the ones of its last run
        """
        return self._access.last().shares.directories()

    def get_directory(self, directory: ShareId | StrPath) -> SharedDirectorySnapshot | None:
        """A shared directory by its id or path, ``None`` when it is not shared.
        A path inside a shared directory does not find that one
        """
        found = self.directories
        if isinstance(directory, int):
            return next((snapshot for snapshot in found if snapshot.id == directory), None)

        path = to_path(directory, absolute=True)
        return next((snapshot for snapshot in found if _is_same(snapshot.path, path)), None)

    async def add_directory(
        self,
        path: StrPath,
        *,
        alias: str | None = None,
        access: ShareAccess = ShareAccess.EVERYONE,
        users: Iterable[str] = (),
        exclude: Iterable[StrPath] = (),
        scan: bool = True,
    ) -> SharedDirectorySnapshot:
        """Share a directory, see :class:`.SharedDirectoryConfig`

        :param scan: start a scan of it. This does not wait for it,
            :meth:`scan` does
        :raise ShareError: it is not a directory, it is shared already, or the
            alias is in use
        :raise ValueError: one of the settings is not valid
        :raise ClientStoppedError: the client is stopped. When it was stopped
            meanwhile the directory can be in the configuration
        """
        directory = SharedDirectoryConfig(
            path, alias, access, frozenset(_collected('users', users)), _collected('exclude', exclude)
        )
        added = Path(directory.path)
        shares = self._access.current().shares
        await shares.check_directory(added)

        def add(config: Config) -> Config:
            others = config.shares.directories
            if any(_is_same(Path(other.path), added) for other in others):
                raise ShareError(added, "it is shared already")

            return _with(config, (*others, directory))

        if not scan:
            shares.leave_unscanned(added)

        try:
            await self._mutate(add)
            await shares.updated()

        finally:
            if not scan:
                shares.end_unscanned(added)

        return _found(shares, added)

    async def update_directory(
        self,
        directory: ShareId | StrPath,
        *,
        alias: str | EllipsisType | None = ...,
        access: ShareAccess | None = None,
        users: Iterable[str] | None = None,
        exclude: Iterable[StrPath] | None = None,
    ) -> SharedDirectorySnapshot:
        """Change the settings of a shared directory. What is not given stays
        as it is

        :param directory: its id or its path
        :param alias: another name for others, ``None`` goes back to the
            default one. What others have queued from the directory fails after
            this, as the paths of all its files change
        :raise ShareError: it is not shared, or the alias is in use
        :raise ValueError: one of the settings is not valid, or there is no
            directory with that id
        :raise ClientStoppedError: the client is stopped. When it was stopped
            meanwhile the change can be in the configuration
        """
        shares = self._access.current().shares
        path = _path_of(shares, directory)
        new_users = None if users is None else frozenset(_collected('users', users))
        new_exclude = None if exclude is None else _collected('exclude', exclude)

        def update(config: Config) -> Config:
            old = _entry(config, path)
            new = SharedDirectoryConfig(
                old.path,
                old.alias if isinstance(alias, EllipsisType) else alias,
                old.access if access is None else access,
                old.users if new_users is None else new_users,
                old.exclude if new_exclude is None else new_exclude,
            )
            return _with(config, tuple(new if entry is old else entry for entry in config.shares.directories))

        await self._mutate(update)
        await shares.updated()
        return _found(shares, path)

    async def remove_directory(self, directory: ShareId | StrPath) -> None:
        """Do not share a directory any more. The files on disk stay

        :param directory: its id or its path
        :raise ShareError: it is not shared
        :raise ValueError: there is no directory with that id
        :raise ClientStoppedError: the client is stopped
        """
        path = _path_of(self._access.current().shares, directory)

        def remove(config: Config) -> Config:
            old = _entry(config, path)
            return _with(config, tuple(entry for entry in config.shares.directories if entry is not old))

        await self._mutate(remove)

    def stats(self) -> ShareStats:
        """How much is shared, and how much of it everybody sees. While the
        client is stopped this is what its last run knew
        """
        return self._access.last().shares.stats()

    async def get_file(self, remote_path: str) -> SharedFile | None:
        """A shared file by the path that others see, whoever has access to it.
        ``None`` when there is no such file

        :raise ClientStoppedError: the client is stopped
        """
        return self._access.current().shares.get_file(remote_path)

    async def list_directory(self, remote_directory: str, *, as_user: str | None = None) -> DirectoryListing:
        """The files directly in one of our own directories, by the path that
        others see

        :param as_user: give what this user would get, ``None`` is all there is
        :raise StoreError: the database failed
        :raise ClientStoppedError: the client is stopped
        """
        return await self._access.current().shares.list_directory(remote_directory, as_user)

    async def search(self, query: str, *, as_user: str | None = None, limit: int = 100) -> SearchMatches:
        """Search in our own files, in the way that a search of somebody else
        is answered

        All words have to be in the path inside the shared directory. ``*word``
        is a word that ends like that and ``-word`` is one that is not in it

        :param as_user: give what this user would get, ``None`` is all there is
        :param limit: how many files to give at most, with the locked ones
        :raise StoreError: the database failed
        :raise ClientStoppedError: the client is stopped
        """
        return await self._access.current().shares.search(query, as_user, limit)

    async def why_excluded(self, path: StrPath) -> str | None:
        """Why a file or directory is not shared, in words. ``None`` when
        nothing excludes it. It does not have to exist. When it is behind a
        link, where that leads to counts as well

        :raise ClientStoppedError: the client is stopped
        """
        return await self._access.current().shares.why_excluded(to_path(path, absolute=True))

    # Scanning

    @property
    def scan_running(self) -> bool:
        """Whether the shared directories are being scanned"""
        return self._access.last().shares.scan_running

    async def scan(self, share_ids: Iterable[ShareId] | None = None, *, full: bool = False) -> ScanResult:
        """Look for new, changed and removed files

        One scan runs at a time. While one runs this waits for the next one,
        which does what everybody asked for meanwhile. The scan goes on when
        this is cancelled, :meth:`cancel_scan` stops it

        :param share_ids: the directories to scan, ``None`` is all of them
        :param full: read the attributes of all files again, not only of the
            ones that changed
        :raise ValueError: there is no directory with one of the ids
        :raise StoreError: the database failed
        :raise ClientStoppedError: the client is stopped
        """
        shares = self._access.current().shares
        wanted = None if share_ids is None else frozenset(share_ids)
        if wanted is not None:
            for share_id in sorted(wanted):
                _path_of(shares, share_id)

        return await shares.scan(wanted, full=full)

    async def refresh(self, paths: StrPath | Iterable[StrPath]) -> ScanResult:
        """Look for changes in some files and directories only, for an
        application that knows what changed. It takes its turn like
        :meth:`scan`

        :param paths: one or more files and directories, a directory with
            everything in it. One that is gone is not shared any more, and what
            is not in a shared directory is left out
        :raise StoreError: the database failed
        :raise ClientStoppedError: the client is stopped
        """
        shares = self._access.current().shares
        several = [paths] if isinstance(paths, (str, os.PathLike)) else paths
        return await shares.refresh([to_path(path, absolute=True) for path in several])

    async def cancel_scan(self) -> None:
        """Stop the scan that runs, and the one that waits for it. Whoever
        waits for them gets a result that is ``cancelled``. What was found
        stays

        :raise ClientStoppedError: the client is stopped
        """
        await self._access.current().shares.cancel_scan()


def _collected(what: str, values: Iterable[T]) -> tuple[T, ...]:
    """The values, which can come from an iterator"""
    if isinstance(values, (str, os.PathLike)):
        raise ValueError(f"{what} must be a collection, not a single value")

    return tuple(values)


def _is_same(one: Path, other: Path) -> bool:
    return os.path.normcase(one) == os.path.normcase(other)


def _with(config: Config, directories: tuple[SharedDirectoryConfig, ...]) -> Config:
    """The configuration with other shared directories

    :raise ShareError: two directories have the same alias
    """
    aliases: set[str] = set()
    for directory in directories:
        if directory.alias is not None:
            if directory.alias.casefold() in aliases:
                raise ShareError(Path(directory.path), f"the alias {directory.alias!r} is in use")

            aliases.add(directory.alias.casefold())

    return replace(config, shares=replace(config.shares, directories=directories))


def _entry(config: Config, path: Path) -> SharedDirectoryConfig:
    for directory in config.shares.directories:
        if _is_same(Path(directory.path), path):
            return directory

    raise ShareError(path, "it is not shared")


def _path_of(shares: SharesComponent, directory: ShareId | StrPath) -> Path:
    if not isinstance(directory, int):
        return to_path(directory, absolute=True)

    for snapshot in shares.directories():
        if snapshot.id == directory:
            return snapshot.path

    raise ValueError(f"there is no shared directory with id {directory}")


def _found(shares: SharesComponent, path: Path) -> SharedDirectorySnapshot:
    for snapshot in shares.directories():
        if _is_same(snapshot.path, path):
            return snapshot

    raise ShareError(path, "it was removed meanwhile")
