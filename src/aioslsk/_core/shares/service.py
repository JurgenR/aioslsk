"""The shared directories: which ones there are, who may see them and what the
server is told about them

The configuration says what is shared and the index holds the files. A change
of the configuration counts at once for who may see what. Bringing the index up
to date takes longer and happens in a task, one change after the other. A
directory that is new is not visible until it is in the index, and one that is
removed is gone at once

When a directory inside a shared one gets its own entry, the files that the
outer one has of it are taken out of the index. Until that is done nobody sees
the outer one: its access would be used for files that have another one
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from dataclasses import dataclass
import logging
import os
from pathlib import Path

from ..._model.config import Config, SharedDirectoryConfig, SharesConfig, UsersConfig
from ..._model.enums import BlockFlag, ShareAccess
from ..._store.shares_index import ShareCounts, SharesIndex, StoredFile
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope
from ...protocol import messages as m
from ..ask import ServerSender, send_if_connected
from ..session import SessionInfo
from .layout import SEPARATOR, SharedRoot, login_name, plan_layout

__all__ = ['LocatedFile', 'Shares', 'VisibleShares']

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class VisibleShares:
    """The ids of the shares that a user sees"""

    open: frozenset[int] = frozenset()
    """With the files in them"""
    locked: frozenset[int] = frozenset()
    """Only that they are there, the user has no access"""


@dataclass(frozen=True, slots=True)
class LocatedFile:
    """A shared file and where it is on disk"""

    file: StoredFile
    remote_path: str
    local_path: Path


class Shares:
    """The shared directories of the configuration

    :param config: the part of the configuration with the shares
    :param users: the part with the friends and the blocked users
    :param login: the name of the user of this computer, for the tests
    """

    def __init__(
        self,
        index: SharesIndex,
        link: ServerSender,
        config: ConfigView[SharesConfig],
        users: ConfigView[UsersConfig],
        scope: TaskScope,
        *,
        login: str | None = None,
    ) -> None:
        self._index: SharesIndex = index
        self._link: ServerSender = link
        self._config: ConfigView[SharesConfig] = config
        self._users: ConfigView[UsersConfig] = users
        self._scope: TaskScope = scope
        self._login: str | None = login_name() if login is None else login

        self._layout: tuple[SharedRoot, ...] = ()
        self._names: dict[Path, str] = {}
        """The names that were chosen, of the directories in the configuration"""
        self._ids: dict[Path, int] = {}
        """The shares that are in the index and in the configuration"""
        self._separated: set[tuple[Path, Path]] = set()
        """Directories with one inside it, whose files the index does not have
        for the outer one any more
        """
        self._counts: dict[int, ShareCounts] = {}

        self._open: bool = False
        self._online: bool = False
        self._announced: m.SharedFoldersFiles.Request | None = None
        """What the server was told in this session"""
        self._revision: int = 0
        self._stale: bool = False
        """The index is behind the configuration"""
        self._updating: asyncio.Lock = asyncio.Lock()
        self._worker: asyncio.Task[None] | None = None

    @property
    def roots(self) -> tuple[SharedRoot, ...]:
        """The shared directories and their place for others"""
        return self._layout

    @property
    def revision(self) -> int:
        """Goes up when it changes what somebody sees. A reply that was made for
        another revision must not be sent
        """
        return self._revision

    async def open(self) -> None:
        """Bring the index up to date with the configuration, before anything
        else is asked. What was removed from the configuration is not visible
        and is cleaned up later

        :raise ShareError: an alias is in use by another directory
        """
        complete = await self._index.open()
        stored = await self._index.shares()

        # Nothing waits between reading the configuration and being open for
        # its changes
        self._names = {Path(share.path): share.default_name for share in stored if share.default_name is not None}
        self._plan(self._config().directories)
        self._open = True

        async with self._updating:
            await self._bring_up()

        self._update()
        if not complete:
            self._scope.spawn(self._index.rebuild(), name='rebuild the search terms')

    # The session and the configuration

    def session_started(self, info: SessionInfo) -> None:
        self._online = True
        self._announced = None
        self._announce()

    def session_ended(self) -> None:
        self._online = False

    def check_config(self, config: Config) -> None:
        """Refuse a configuration that is not valid with the names that were
        chosen for the shares

        :raise ShareError: an alias is in use by another directory
        """
        plan_layout(config.shares.directories, self._names, self._login)

    def config_changed(self, old: Config, new: Config) -> None:
        if not self._open or self._scope.closing:
            return

        if old.shares == new.shares and old.users == new.users:
            return

        self._revision += 1
        if old.shares.directories != new.shares.directories:
            self._plan(new.shares.directories)
            self._update()

        self._announce()

    def _plan(self, directories: Collection[SharedDirectoryConfig]) -> None:
        self._layout = plan_layout(directories, self._names, self._login)
        paths = {root.path for root in self._layout}
        # Kept when it is not in use: the directory gets it again when its
        # alias goes
        self._names = {path: name for path, name in self._names.items() if path in paths}
        self._names.update({root.path: root.default_name for root in self._layout if root.default_name is not None})
        self._ids = {path: share_id for path, share_id in self._ids.items() if path in paths}
        self._separated.intersection_update(_nested(self._layout))

    # The index

    def _update(self) -> None:
        self._stale = True
        if self._worker is None:
            self._worker = self._scope.spawn(self._work(), name='update the shares')

    async def _work(self) -> None:
        try:
            while self._stale:
                self._stale = False
                async with self._updating:
                    await self._bring_up()
                    await self._clean_up()

        finally:
            self._worker = None

    async def _bring_up(self) -> None:
        """Put the directories of the configuration in the index"""
        layout = self._layout
        for root in layout:
            if root.path not in self._ids:
                share_id = await self._index.add_share(str(root.path))
                if self._layout is not layout:
                    return

                self._ids[root.path] = share_id

        ids = dict(self._ids)
        stored = {share.id: share.default_name for share in await self._index.shares()}
        changed = {
            ids[path]: name for path, name in self._names.items() if path in ids and stored.get(ids[path]) != name
        }
        if changed:
            await self._index.set_default_names(changed)

        for outer, inner in _nested(layout) - self._separated:
            folder = next(root.folder for root in layout if root.path == inner)
            if self._layout is not layout:
                return

            await self._index.remove_folder(ids[outer], folder)
            if self._layout is layout:
                self._separated.add((outer, inner))

        await self.refresh_counts()

    async def _clean_up(self) -> None:
        """Take the directories out of the index that are not shared any more"""
        for share in await self._index.shares():
            # Looked at again for each one, it can be back
            if all(root.path != Path(share.path) for root in self._layout):
                await self._index.remove_share(share.id)

    async def refresh_counts(self) -> None:
        """Count the files again, after the index changed"""
        self._counts = await self._index.counts()
        self._revision += 1
        self._announce()

    # Who may see what

    def visible(self, username: str | None) -> VisibleShares:
        """The shares that a user sees, ``None`` is somebody unknown"""
        if username is not None and BlockFlag.SHARES in self._users().blocked.get(username, BlockFlag.NONE):
            return VisibleShares()

        reveal = self._config().reveal_locked
        incomplete = {outer for outer, _ in _nested(self._layout) - self._separated}
        allowed: set[int] = set()
        locked: set[int] = set()
        for root in self._layout:
            share_id = self._ids.get(root.path)
            if share_id is None or root.path in incomplete:
                continue

            if self._has_access(root, username):
                allowed.add(share_id)

            elif reveal:
                locked.add(share_id)

        return VisibleShares(frozenset(allowed), frozenset(locked))

    def _has_access(self, root: SharedRoot, username: str | None) -> bool:
        match root.directory.access:
            case ShareAccess.EVERYONE:
                return True

            case ShareAccess.FRIENDS:
                return username in self._users().friends

            case ShareAccess.USERS:
                return username in root.directory.users

    def resolve(self, remote_path: str, username: str) -> LocatedFile | None:
        """The file that a user asks for, ``None`` when it is not shared with
        them. Whether they may download is not looked at. This is a read on the
        event loop
        """
        # The deepest one: a directory inside a shared one has its own access
        roots = [root for root in self._layout if remote_path.startswith(root.prefix)]
        root = max(roots, key=lambda root: len(root.name), default=None)
        if root is None or not self._has_access(root, username):
            return None

        share_id = self._ids.get(root.path)
        if share_id is None:
            return None

        file = self._index.find(share_id, remote_path[len(root.prefix) :])
        return None if file is None else LocatedFile(file, remote_path, _local_path(root.path, file))

    # What the server is told

    def counts(self) -> ShareCounts:
        """What somebody unknown sees, which is what the server is told"""
        visible = self.visible(None)
        counts = [self._counts[share_id] for share_id in visible.open | visible.locked if share_id in self._counts]
        return ShareCounts(
            sum(count.folders for count in counts),
            sum(count.files for count in counts),
            sum(count.size for count in counts),
        )

    def _announce(self) -> None:
        if not self._online:
            return

        counts = self.counts()
        message = m.SharedFoldersFiles.Request(counts.folders, counts.files)
        if message != self._announced:
            self._announced = message
            send_if_connected(self._link, message, what="the number of shared files")


def _nested(layout: Collection[SharedRoot]) -> set[tuple[Path, Path]]:
    """The directories that are in another one, each with the one around it"""
    return {(root.parent, root.path) for root in layout if root.parent is not None}


def _local_path(directory: Path, file: StoredFile) -> Path:
    # The local one is a path of this system, where a backslash can be a part of
    # a name
    folder = file.folder.replace(SEPARATOR, os.sep) if file.local_folder is None else file.local_folder
    return directory.joinpath(folder, file.name if file.local_name is None else file.local_name)
