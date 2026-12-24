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

What new rules exclude is taken out of the index right away, a scan can be busy
for hours with other shares. Nobody sees a share in a search or a list until
that is done, and a file that is asked for is looked at by itself. Only the scan
knows where links lead, so the name of what is excluded because of that is seen
until then. Its contents are not: a file is looked at again when it is opened
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import partial
import logging
from pathlib import Path
from typing import BinaryIO

from ..._model.config import (
    Config,
    DownloadConfig,
    SearchConfig,
    SharedDirectoryConfig,
    SharesConfig,
    UsersConfig,
    incomplete_directory,
)
from ..._model.enums import BlockFlag, ShareAccess
from ..._model.errors import ClientStoppedError
from ..._model.shares import DirectoryListing, RemoteFile, SearchMatches
from ..._store.search_query import SearchQuery
from ..._store.shares_index import ShareCounts, SharesIndex, StoredFile
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.coalescer import Coalescer
from ..._util.tasks import TaskScope, run_to_completion, run_uninterruptible
from ...protocol import messages as m
from ..ask import ServerSender, send_if_connected
from ..remote_files import extension_of
from ..session import SessionInfo
from .replies import (
    FoundFile,
    FoundFiles,
    Moment,
    Reply,
    ReplyCache,
    UploadLoad,
    encode_directory_reply,
    encode_search_reply,
    encode_shares_reply,
)
from .scanner import STORE_FILES, ScanTarget
from .exclude import Exclusions
from .layout import SEPARATOR, SharedRoot, local_path, login_name, plan_layout
from .metadata import decode_attributes
from .source import NotSharedError, open_shared

__all__ = ['LocatedFile', 'Shares', 'VisibleShares']

logger = logging.getLogger(__name__)

CHECK_FILES: int = 2000
"""Files that are compared with new rules in one go"""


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
    :param downloads: the part with the directory of the unfinished downloads,
        which is never shared
    :param search: the part about searching
    :param login: the name of the user of this computer, for the tests
    """

    def __init__(
        self,
        index: SharesIndex,
        link: ServerSender,
        config: ConfigView[SharesConfig],
        users: ConfigView[UsersConfig],
        downloads: ConfigView[DownloadConfig],
        search: ConfigView[SearchConfig],
        scope: TaskScope,
        clock: Clock,
        *,
        login: str | None = None,
    ) -> None:
        self._index: SharesIndex = index
        self._link: ServerSender = link
        self._config: ConfigView[SharesConfig] = config
        self._users: ConfigView[UsersConfig] = users
        self._downloads: ConfigView[DownloadConfig] = downloads
        self._search: ConfigView[SearchConfig] = search
        self._scope: TaskScope = scope
        self._clock: Clock = clock
        self._login: str | None = login_name() if login is None else login

        self._layout: tuple[SharedRoot, ...] = ()
        self._names: dict[Path, str] = {}
        """The names that were chosen, of the directories in the configuration"""
        self._ids: dict[Path, int] = {}
        """The shares that are in the index and in the configuration"""
        self._left: set[Path] = set()
        """The directories that went out of the configuration, until they are
        gone from the index or are back
        """
        self._separated: set[tuple[Path, Path]] = set()
        """Directories with one inside it, whose files the index does not have
        for the outer one any more
        """
        self._counts: dict[int, ShareCounts] = {}
        self.replies: ReplyCache = ReplyCache()
        self._making: Coalescer[tuple[VisibleShares, int], bytes] = Coalescer(scope)
        self._targets: dict[int, ScanTarget] = {}
        """How the shares were to be scanned when they were last told"""
        self._unchecked: set[int] = set()
        """The shares that can have files that the rules exclude. Others do not
        see them until they are checked
        """
        self._exclusions: dict[int, Exclusions] = {}
        """The rules by the paths of files, as they are in the configuration"""
        self._on_rescan: Callable[[frozenset[int]], None] = lambda share_ids: None
        self._on_update: Callable[[], None] = lambda: None

        self._open: bool = False
        self._online: bool = False
        self._announced: m.SharedFoldersFiles.Request | None = None
        """What the server was told in this session"""
        self._revision: int = 0
        self._replaced: int = 0
        """Goes up when a reply with all shares of before cannot be used"""
        self._rules: int = 0
        """Goes up when the configuration of the shares changes. What was read
        before that can belong to another share now
        """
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
        """Goes up when something that others see changes, also the files"""
        return self._revision

    def set_rescan_listener(self, listener: Callable[[frozenset[int]], None]) -> None:
        """Set what is told that shares have to be scanned, because they are new
        or because other files of them are shared than before. :meth:`open`
        gives the ones of the start
        """
        self._on_rescan = listener

    def set_update_listener(self, listener: Callable[[], None]) -> None:
        """Set what is told that a change of the configuration was dealt with"""
        self._on_update = listener

    def id_of(self, path: Path) -> int | None:
        """The id of a shared directory, ``None`` while it is not in the index"""
        return self._ids.get(path)

    def counts_of(self, share_id: int) -> ShareCounts:
        """What is in the index of one share"""
        return self._counts.get(share_id, ShareCounts(0, 0, 0))

    async def updated(self) -> None:
        """Wait until the index is up to date with the configuration

        :raise ClientStoppedError: the client was stopped meanwhile
        """
        while (worker := self._worker) is not None:
            await asyncio.wait([worker])
            if worker.cancelled():
                raise ClientStoppedError("the client was stopped before the shares were updated")

            worker.result()

    def scan_targets(self) -> dict[int, ScanTarget]:
        """What a scan has to read, by the id of the share"""
        roots = {self._ids[root.path]: root for root in self._layout if root.path in self._ids}
        return {share_id: self._target(share_id, root) for share_id, root in roots.items()}

    def _target(self, share_id: int, root: SharedRoot) -> ScanTarget:
        config = self._config()
        # A link can lead to any of the others
        others = frozenset(
            other.path
            for other in self._layout
            if other.path != root.path and (config.follow_symlinks or other.path.is_relative_to(root.path))
        )
        return ScanTarget(
            share_id,
            root.path,
            tuple(Path(path) for path in root.directory.exclude),
            config.exclude,
            config.follow_symlinks,
            others,
            incomplete_directory(self._downloads()),
            self._index.data_directory,
            self._index.install_id,
        )

    async def open(self) -> frozenset[int]:
        """Bring the index up to date with the configuration, before anything
        else is asked. What was removed from the configuration is not visible
        and is cleaned up later

        :return: the shares that have to be scanned, because they are new or
            were scanned with other rules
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

        self._targets = self.scan_targets()
        rules = {share.id: share.scanned_with for share in stored}
        self._unchecked = {
            share_id for share_id, target in self._targets.items() if rules.get(share_id) != target.fingerprint
        }
        self._update()
        if not complete:
            self._scope.spawn(self._index.rebuild(), name='rebuild the search terms', owning=True)

        return frozenset(
            share_id
            for share_id, target in self._targets.items()
            if share_id not in rules or rules[share_id] not in (None, target.fingerprint)
        )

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
        if not self._open:
            return

        if self._scope.closing:
            # Only for who still looks at what is shared
            self._plan(new.shares.directories)
            return

        moved = incomplete_directory(old.transfers.download) != incomplete_directory(new.transfers.download)
        if old.shares == new.shares and old.users == new.users and not moved:
            return

        self._revision += 1
        if old.shares != new.shares or moved:
            self._plan(new.shares.directories)
            self._update()

        self._announce()

    def _plan(self, directories: Collection[SharedDirectoryConfig]) -> None:
        before = {root.path for root in self._layout}
        self._layout = plan_layout(directories, self._names, self._login)
        self._rules += 1
        self._replaced += 1
        paths = {root.path for root in self._layout}
        self._left |= before - paths
        # Kept when it is not in use: the directory gets it again when its
        # alias goes
        self._names = {path: name for path, name in self._names.items() if path in paths}
        self._names.update({root.path: root.default_name for root in self._layout if root.default_name is not None})
        self._ids = {path: share_id for path, share_id in self._ids.items() if path in paths}
        self._separated.intersection_update(_nested(self._layout))
        self._exclusions.clear()
        # Before anything else runs: the index has the files of before
        self._unchecked.update(
            share_id
            for share_id, target in self.scan_targets().items()
            if (known := self._targets.get(share_id)) is not None and target.is_stricter(known)
        )

    # The index

    def _update(self) -> None:
        self._stale = True
        if self._worker is None:
            self._worker = self._scope.spawn(self._work(), name='update the shares', owning=True)

    async def _work(self) -> None:
        try:
            while self._stale:
                self._stale = False
                async with self._updating:
                    await self._bring_up()
                    await self._tell_what_to_scan()
                    self._on_update()
                    await self._apply_rules()
                    await self._clean_up()

        finally:
            self._worker = None

    async def _bring_up(self) -> None:
        """Put the directories of the configuration in the index"""
        layout = self._layout
        for root in layout:
            if root.path not in self._ids:
                share_id = await self._index.add_share(str(root.path))
                if root.path in self._left:
                    # Who adds it again says that its files are where they
                    # have to be, also when that is not the disk of before
                    await self._index.set_mount(share_id, None)

                if self._layout is not layout:
                    return

                self._ids[root.path] = share_id
                if root.path in self._left:
                    self._left.discard(root.path)
                    # It is scanned like a new one
                    self._targets.pop(share_id, None)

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

    async def _tell_what_to_scan(self) -> None:
        targets = self.scan_targets()
        changed = frozenset(share_id for share_id, target in targets.items() if self._targets.get(share_id) != target)
        for share_id in changed:
            # What a scan that is running found before the change is dropped
            await self._index.next_generation(share_id)

        self._unchecked.update(
            share_id
            for share_id in changed
            if (known := self._targets.get(share_id)) is None or targets[share_id].is_stricter(known)
        )
        self._targets = targets
        if changed:
            self._on_rescan(changed)

    async def _apply_rules(self) -> None:
        """Take out what the rules exclude, by the paths in the index"""
        for share_id, target in self._targets.items():
            if share_id in self._unchecked and not await self._apply_rules_to(share_id, target):
                return

        self._unchecked.intersection_update(self._targets)
        self._announce()

    async def _apply_rules_to(self, share_id: int, target: ScanTarget) -> bool:
        """:return: whether it got to the end, and the configuration did not
        change again
        """
        exclusions = await run_uninterruptible(None, target.exclusions)
        after = 0
        removed: list[int] = []

        async def remove(chunk: list[int]) -> None:
            removed.append(await self._index.remove_files(share_id, None, chunk) or 0)

        try:
            while files := await self._index.files(share_id, after=after, limit=CHECK_FILES):
                after = files[-1].id
                excluded = await run_uninterruptible(None, excluded_files, exclusions, target.path, files)
                if self._stale:
                    return False

                for start in range(0, len(excluded), STORE_FILES):
                    # Also counted when this is cancelled meanwhile
                    await run_to_completion(remove(excluded[start : start + STORE_FILES]))

        finally:
            if any(removed):
                # What was read before this can have them
                self._rules += 1
                await run_to_completion(self.refresh_counts())

        if self._stale:
            # It was checked with the rules of before
            return False

        self._unchecked.discard(share_id)
        return True

    async def _clean_up(self) -> None:
        """Take the directories out of the index that are not shared any more"""
        for share in await self._index.shares():
            # Looked at again for each one, it can be back
            if all(root.path != Path(share.path) for root in self._layout):
                await self._index.remove_share(share.id)
                self._left.discard(Path(share.path))

    async def refresh_counts(self, *, may_wait: bool = False) -> None:
        """Count the files again, after the index changed

        :param may_wait: others do not have to see the change right away, see
            :data:`.MAX_REPLY_AGE`
        """
        self._counts = await self._index.counts()
        self._revision += 1
        if not may_wait:
            self._replaced += 1

        self._announce()

    def attributes_changed(self) -> None:
        """Something else is known about the files, but they are the same.
        Others can see it later
        """
        self._revision += 1

    # Who may see what

    def visible(self, username: str | None) -> VisibleShares:
        """The shares that a user sees, ``None`` is somebody unknown"""
        if username is not None and self._is_blocked(username):
            return VisibleShares()

        reveal = self._config().reveal_locked
        incomplete = self._incomplete()
        allowed: set[int] = set()
        locked: set[int] = set()
        for root in self._layout:
            share_id = self._ids.get(root.path)
            if share_id is None or root.path in incomplete or share_id in self._unchecked:
                continue

            if self._has_access(root, username):
                allowed.add(share_id)

            elif reveal:
                locked.add(share_id)

        return VisibleShares(frozenset(allowed), frozenset(locked))

    def _incomplete(self) -> set[Path]:
        """The directories that still have files of one inside them"""
        return {outer for outer, _ in _nested(self._layout) - self._separated}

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

        The index can be behind the configuration, so the file has to be shared
        by the configuration as well
        """
        root = self._root_of(remote_path)
        if root is None or not self._has_access(root, username) or self._is_of_another(root, remote_path):
            return None

        found = self._find(root, remote_path)
        return None if found is None or self._is_excluded(root, found.local_path) else found

    async def open_file(self, located: LocatedFile) -> BinaryIO:
        """Open a shared file, to send what is there now

        :raise NotSharedError: something else is there, or it is not shared
            any more
        :raise OSError: it is not there, or cannot be read
        """
        share_id = located.file.share_id
        root = next((root for root in self._layout if self._ids.get(root.path) == share_id), None)
        if root is None or not located.local_path.is_relative_to(root.path):
            raise NotSharedError(f"{located.local_path} is not in a shared directory")

        target = self._target(share_id, root)
        return await run_uninterruptible(None, open_shared, target, located.local_path)

    def _is_of_another(self, root: SharedRoot, remote_path: str) -> bool:
        """Whether a path is in a shared directory inside this one, that has
        another name for others
        """
        inside = remote_path[len(root.prefix) :]
        return any(other.parent == root.path and inside.startswith(other.folder + SEPARATOR) for other in self._layout)

    def _is_excluded(self, root: SharedRoot, path: Path) -> bool:
        share_id = self._ids[root.path]
        exclusions = self._exclusions.get(share_id)
        if exclusions is None:
            exclusions = self._exclusions[share_id] = self._target(share_id, root).exclusions(follow=False)

        return exclusions.why(path.relative_to(root.path).parts) is not None

    def locate(self, remote_path: str) -> LocatedFile | None:
        """A file by the path that others see, whoever may see it"""
        root = self._root_of(remote_path)
        return None if root is None else self._find(root, remote_path)

    def everything(self) -> VisibleShares:
        """What the user of this client sees, which is all of it"""
        incomplete = self._incomplete()
        return VisibleShares(frozenset(share_id for path, share_id in self._ids.items() if path not in incomplete))

    async def list_directory(self, remote_directory: str, visible: VisibleShares) -> DirectoryListing:
        """The files directly in a directory

        :param visible: what whoever asks may see. A locked share is not
            listed: a listing cannot say that its files are locked
        """
        directory = remote_directory.rstrip(SEPARATOR)
        root, files = await self._files_in(directory, visible)
        if root is None or files is None:
            return DirectoryListing(directory, ())

        return DirectoryListing(directory, tuple(_remote_file(root.prefix, file) for file in files))

    async def _files_in(
        self, directory: str, visible: VisibleShares
    ) -> tuple[SharedRoot | None, tuple[StoredFile, ...] | None]:
        """The share that a directory is in and the files in it, ``None`` when
        there is no such directory for whoever asks
        """
        root = self._root_of(directory + SEPARATOR)
        share_id = None if root is None else self._ids.get(root.path)
        if root is None or share_id is None or share_id not in visible.open:
            return None, None

        return root, await self._index.list_folder(share_id, directory[len(root.prefix) :])

    # What peers are answered

    async def shares_reply(self, username: str) -> Reply | None:
        """The message with everything that a user sees, ``None`` when they are
        blocked

        :raise StoreError: the database failed
        """
        while not self._is_blocked(username):
            rules, visible = self._rules, self.visible(username)
            now = Moment(self._replaced, self._revision, self._clock.monotonic())
            data = self.replies.get(visible, now)
            if data is None:
                prefixes = {self._ids[root.path]: root.prefix for root in self._layout if root.path in self._ids}
                make = partial(self._make_reply, prefixes, visible, now)
                data = await self._making.run((visible, now.replaced), make)

            # Files that came or went while it was made do not matter
            reply = self._reply(username, data, rules, visible)
            if reply.is_current():
                return reply

        return None

    async def _make_reply(self, prefixes: dict[int, str], visible: VisibleShares, now: Moment) -> bytes:
        reply = await encode_shares_reply(self._index, prefixes, visible.open, visible.locked)
        self.replies.put(visible, now, reply)
        return reply

    async def directory_reply(self, username: str, ticket: int, directory: str) -> Reply | None:
        """The message with the files in a directory, ``None`` when the user is
        blocked

        :raise StoreError: the database failed
        """
        while not self._is_blocked(username):
            rules, visible = self._rules, self.visible(username)
            _, files = await self._files_in(directory.rstrip(SEPARATOR), visible)
            data = await run_uninterruptible(None, encode_directory_reply, ticket, directory, files)
            reply = self._reply(username, data, rules, visible)
            if reply.is_current():
                return reply

        return None

    def _reply(self, username: str, data: bytes, rules: int, visible: VisibleShares) -> Reply:
        """A message that was made for what a user saw"""

        def is_current() -> bool:
            return self._rules == rules and self.visible(username) == visible and not self._is_blocked(username)

        return Reply(data, is_current)

    def _is_blocked(self, username: str) -> bool:
        return BlockFlag.SHARES in self._users().blocked.get(username, BlockFlag.NONE)

    async def search(self, query: str, visible: VisibleShares, limit: int) -> SearchMatches:
        """The files that match a query

        :param visible: what whoever asks may see
        :param limit: how many files to give at most, with the locked ones
        """
        found = (await self.find_files(SearchQuery.parse(query), visible, limit)).files
        return SearchMatches(
            tuple(_remote_file(item.prefix, item.file) for item in found if item.file.share_id in visible.open),
            tuple(_remote_file(item.prefix, item.file) for item in found if item.file.share_id in visible.locked),
        )

    async def find_files(
        self, query: SearchQuery, visible: VisibleShares, limit: int, phrases: Collection[str] = ()
    ) -> FoundFiles:
        """The files that match a query, in no order

        :param phrases: a file with one of these in its path is left out,
            whatever its upper and lower case
        :raise StoreError: the database failed
        """
        # Taken before the search, another configuration can move them
        rules = self._rules
        prefixes = {self._ids[root.path]: root.prefix for root in self._layout if root.path in self._ids}
        unwanted = [phrase.casefold() for phrase in phrases if phrase]

        def accept(file: StoredFile) -> bool:
            path = (prefixes[file.share_id] + file.path).casefold()
            return not any(phrase in path for phrase in unwanted)

        found = await self._index.search(
            query,
            shares=visible.open | visible.locked,
            limit=limit,
            budget=self._search().candidate_budget,
            accept=accept if unwanted else None,
        )
        return FoundFiles(tuple(FoundFile(prefixes[file.share_id], file) for file in found), rules)

    def is_current(self, found: FoundFiles) -> bool:
        """Whether the shares are still the ones of when a search was done. If
        not, a file can have another place, another share with its own access,
        or not be shared any more
        """
        return found.rules == self._rules

    async def search_reply(
        self, username: str, found: FoundFiles, own_name: str, ticket: int, load: UploadLoad
    ) -> Reply | None:
        """The message with what a search found, as far as the user may see it
        now. ``None`` when nothing is left

        :param found: has to be current
        """
        visible = self.visible(username)
        files = [item for item in found.files if item.file.share_id in visible.open]
        locked = [item for item in found.files if item.file.share_id in visible.locked]
        if not files and not locked:
            return None

        data = await run_uninterruptible(None, encode_search_reply, own_name, ticket, load, files, locked)
        return self._reply(username, data, found.rules, visible)

    def _root_of(self, remote_path: str) -> SharedRoot | None:
        # The deepest one: a directory inside a shared one has its own access
        roots = [root for root in self._layout if remote_path.startswith(root.prefix)]
        return max(roots, key=lambda root: len(root.name), default=None)

    def _find(self, root: SharedRoot, remote_path: str) -> LocatedFile | None:
        share_id = self._ids.get(root.path)
        if share_id is None:
            return None

        file = self._index.find(share_id, remote_path[len(root.prefix) :])
        return None if file is None else LocatedFile(file, remote_path, local_path(root.path, file))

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


def _remote_file(prefix: str, file: StoredFile) -> RemoteFile:
    return RemoteFile(prefix + file.path, file.size, extension_of(file.name), decode_attributes(file.attributes))


def excluded_files(exclusions: Exclusions, directory: Path, files: Collection[StoredFile]) -> list[int]:
    """The ids of the files that the rules exclude, by where they are

    :param directory: the shared directory that they are in
    """
    excluded: list[int] = []
    # Files of the same folder come together, the folder is looked at once
    folders: dict[tuple[str, str | None], tuple[str, ...] | None] = {}
    for file in files:
        path = local_path(directory, file)
        key = file.folder, file.local_folder
        if key not in folders:
            folder = path.parent.relative_to(directory).parts
            folders[key] = folder if exclusions.why(folder) is None else None

        parts = folders[key]
        if parts is None or exclusions.why_entry((*parts, path.name), path) is not None:
            excluded.append(file.id)

    return excluded


def _nested(layout: Collection[SharedRoot]) -> set[tuple[Path, Path]]:
    """The directories that are in another one, each with the one around it"""
    return {(root.parent, root.path) for root in layout if root.parent is not None}
