"""Which directories are shared, who may see them, and keeping the index up to
date with that

The configuration says what is shared and the index holds the files. A change
of the configuration makes a new :class:`.SharePlan`, which counts at once for
who may see what. Bringing the index up to date takes longer and happens in a
task, one change after the other. A directory that is new is not visible until
it is in the index, and one that is removed is gone at once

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
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from ..._model.config import (
    Config,
    DownloadConfig,
    SharedDirectoryConfig,
    SharesConfig,
    UsersConfig,
    incomplete_directory,
)
from ..._model.enums import BlockFlag, ShareAccess, ShareStatus
from ..._model.errors import ClientStoppedError
from ..._store.shares_index import ShareCounts, SharesIndex, StoredFile
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope, run_to_completion, run_uninterruptible
from .exclude import Exclusions
from .layout import ScanTarget, SharePlan, SharedRoot, local_path, login_name, plan_layout
from .source import NotSharedError, open_shared

__all__ = ['Catalog', 'LocatedFile', 'ScanState', 'VisibleShares']

EMPTY_COUNTS: ShareCounts = ShareCounts(0, 0, 0)
REMOVE_FILES: int = 500
"""Files that are taken out of the index in one go"""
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


@dataclass(slots=True)
class ScanState:
    """What is known about the scans of a shared directory

    A directory that is removed and added again gets a new one, also when the
    index still has it with the same id
    """

    active: bool = False
    """Whether the scan that is running is not done with it"""
    scanned_at: float | None = None
    """When a scan got to the end of it"""
    error: str | None = None
    """Why the last scan could not read it, ``None`` when it could"""

    @property
    def status(self) -> ShareStatus:
        if self.active:
            return ShareStatus.SCANNING

        if self.error is not None:
            return ShareStatus.UNAVAILABLE

        return ShareStatus.PENDING_SCAN if self.scanned_at is None else ShareStatus.READY


@dataclass(slots=True)
class _RootState:
    """A shared directory that is in the index, and how far the index is"""

    root: SharedRoot
    children: frozenset[str] = frozenset()
    """The folders in it that are shared directories themselves"""
    separated: set[str] = field(default_factory=set)
    """The ones of ``children`` that the index has no files of for this one"""
    applied: ScanTarget | None = None
    """How it was to be scanned when that was last told, ``None`` before the
    first time
    """
    unchecked: bool = True
    """Whether it can have files that the rules exclude. Others do not see it
    until it is checked
    """
    exclusions: Exclusions | None = None
    """The rules by the paths of files, made when they are needed"""
    counts: ShareCounts = EMPTY_COUNTS
    scan: ScanState = field(default_factory=ScanState)

    @property
    def is_separated(self) -> bool:
        """Whether the index has only files of it that are not in one of
        ``children``
        """
        return self.separated == self.children


class Catalog:
    """The shared directories of the configuration

    :param config: the part of the configuration with the shares
    :param users: the part with the friends and the blocked users
    :param downloads: the part with the directory of the unfinished downloads,
        which is never shared
    :param announce: called when the server may have to be told other counts
    :param login: the name of the user of this computer, for the tests
    """

    def __init__(
        self,
        index: SharesIndex,
        config: ConfigView[SharesConfig],
        users: ConfigView[UsersConfig],
        downloads: ConfigView[DownloadConfig],
        scope: TaskScope,
        announce: Callable[[], None],
        *,
        login: str | None = None,
    ) -> None:
        self._index: SharesIndex = index
        self._config: ConfigView[SharesConfig] = config
        self._users: ConfigView[UsersConfig] = users
        self._downloads: ConfigView[DownloadConfig] = downloads
        self._scope: TaskScope = scope
        self._announce: Callable[[], None] = announce
        self._login: str | None = login_name() if login is None else login

        self._names: dict[Path, str] = {}
        """The names that were chosen, of the directories in the configuration"""
        self._left: set[Path] = set()
        """The directories that went out of the configuration, until they are
        gone from the index or are back
        """
        self._plan: SharePlan = SharePlan.build((), {}, config(), downloads(), index)
        self._state: dict[int, _RootState] = {}
        """The shares of the plan that are in the index"""
        self._on_rescan: Callable[[frozenset[int]], None] = lambda share_ids: None
        self._on_update: Callable[[], None] = lambda: None

        self._open: bool = False
        self._revision: int = 0
        self._replaced: int = 0
        self._rules: int = 0
        self._stale: bool = False
        """The index is behind the configuration"""
        self._updating: asyncio.Lock = asyncio.Lock()
        self._worker: asyncio.Task[None] | None = None

    @property
    def plan(self) -> SharePlan:
        """What is shared now, another change of the configuration makes a new
        one
        """
        return self._plan

    @property
    def targets(self) -> Mapping[int, ScanTarget]:
        """What a scan has to read, by the id of the share"""
        return self.plan.targets

    def scan_state(self, share_id: int) -> ScanState | None:
        """``None`` when it is not shared any more"""
        state = self._state.get(share_id)
        return state.scan if state is not None else None

    async def ready_target(self, share_id: int) -> ScanTarget | None:
        """What a scan of a share has to read, ``None`` when it is not shared
        any more

        After a change of the rules this waits until the index is up to date.
        Before that, the index would refuse what the scan finds
        """
        state = self._state.get(share_id)
        if state is not None and state.applied != self.targets[share_id]:
            await self.updated()

        return self.targets.get(share_id)

    @property
    def rules(self) -> int:
        """Goes up when the configuration of the shares changes. What was read
        before that can belong to another share now
        """
        return self._rules

    @property
    def replaced(self) -> int:
        """Goes up when a reply with all shares of before cannot be used"""
        return self._replaced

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

    def counts_of(self, share_id: int) -> ShareCounts:
        """What is in the index of one share"""
        return self._state[share_id].counts

    async def updated(self) -> None:
        """Wait until the index is up to date with the configuration

        :raise ClientStoppedError: the client was stopped meanwhile
        """
        while (worker := self._worker) is not None:
            await asyncio.wait([worker])
            if worker.cancelled():
                raise ClientStoppedError("the client was stopped before the shares were updated")

            worker.result()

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
        self._configure(self._config().directories)
        self._open = True

        async with self._updating:
            while not await self._bring_up():
                # The configuration changed meanwhile
                pass

        rules = {share.id: share.scanned_with for share in stored}
        for share in stored:
            if share.id in self._state:
                self._state[share.id].scan.scanned_at = share.scanned_at

        for share_id, target in self.plan.targets.items():
            state = self._state[share_id]
            state.applied = target
            state.unchecked = rules.get(share_id) != target.fingerprint

        self._update()
        if not complete:
            self._scope.spawn(self._index.rebuild(), name='rebuild the search terms', owning=True)

        return frozenset(
            share_id
            for share_id, target in self.plan.targets.items()
            if share_id not in rules or rules[share_id] not in (None, target.fingerprint)
        )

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
            self._configure(new.shares.directories)
            return

        moved = incomplete_directory(old.transfers.download) != incomplete_directory(new.transfers.download)
        if old.shares == new.shares and old.users == new.users and not moved:
            return

        self._revision += 1
        if (
            moved
            or old.shares.directories != new.shares.directories
            or old.shares.exclude != new.shares.exclude
            or old.shares.follow_symlinks != new.shares.follow_symlinks
        ):
            self._configure(new.shares.directories)
            self._update()

        self._announce()

    def _configure(self, directories: Collection[SharedDirectoryConfig]) -> None:
        roots = plan_layout(directories, self._names, self._login)
        self._rules += 1
        self._replaced += 1
        paths = {root.path for root in roots}
        self._left.update(self.plan.by_path.keys() - paths)
        # Kept when it is not in use: the directory gets it again when its
        # alias goes
        self._names = {path: name for path, name in self._names.items() if path in paths}
        self._names.update({root.path: root.default_name for root in roots if root.default_name is not None})
        self._publish(roots, self.plan.ids)

    def _publish(self, roots: tuple[SharedRoot, ...], ids: Mapping[Path, int]) -> None:
        plan = SharePlan.build(roots, ids, self._config(), self._downloads(), self._index)
        states: dict[int, _RootState] = {}
        for share_id, target in plan.targets.items():
            root = plan.by_path[target.path]
            state = self._state.get(share_id) or _RootState(root)
            state.root = root
            state.children = plan.children.get(target.path, frozenset())
            state.separated &= state.children
            state.exclusions = None
            # Before anything else runs: the index has the files of before
            if state.applied is None or target.is_stricter(state.applied):
                state.unchecked = True

            states[share_id] = state

        self._plan, self._state = plan, states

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
                    if not await self._bring_up():
                        continue

                    if not await self._tell_what_to_scan():
                        continue

                    self._on_update()
                    await self._apply_rules()
                    await self._clean_up()

        finally:
            self._worker = None

    async def _bring_up(self) -> bool:
        """Put the directories of the configuration in the index

        :return: ``False`` when the configuration changed meanwhile, there is
            more to do then
        """
        plan = self.plan
        ids = dict(plan.ids)
        for root in plan.roots:
            if root.path in ids:
                continue

            share_id = await self._index.add_share(str(root.path))
            if root.path in self._left:
                # Who adds it again says that its files are where they have to
                # be, also when that is not the disk of before
                await self._index.set_mount(share_id, None)

            if self.plan is not plan:
                return False

            ids[root.path] = share_id

        if len(ids) != len(plan.ids):
            self._left.difference_update(ids)
            self._publish(plan.roots, ids)
            plan = self.plan

        stored = {share.id: share.default_name for share in await self._index.shares()}
        if self.plan is not plan:
            return False

        changed = {ids[path]: name for path, name in self._names.items() if stored.get(ids[path]) != name}
        if changed:
            await self._index.set_default_names(changed)

        for share_id, state in self._state.items():
            for folder in state.children - state.separated:
                await self._index.remove_folder(share_id, folder)
                if self.plan is not plan:
                    return False

                state.separated.add(folder)

        await self.refresh_counts()
        return self.plan is plan

    async def _tell_what_to_scan(self) -> bool:
        """:return: ``False`` when the configuration changed meanwhile"""
        plan = self.plan
        changed = frozenset(key for key, target in plan.targets.items() if self._state[key].applied != target)
        for share_id in changed:
            # What a scan that is running found before the change is dropped
            await self._index.next_generation(share_id)
            if self.plan is not plan:
                return False

        for share_id in changed:
            self._state[share_id].applied = plan.targets[share_id]

        if changed:
            self._on_rescan(changed)

        return True

    async def _apply_rules(self) -> None:
        """Take out what the rules exclude, by the paths in the index"""
        plan = self.plan
        for share_id in plan.targets:
            if self._state[share_id].unchecked and not await self._apply_rules_to(plan, share_id):
                return

        self._announce()

    async def _apply_rules_to(self, plan: SharePlan, share_id: int) -> bool:
        """:return: whether it got to the end, and the configuration did not
        change again
        """
        target = plan.targets[share_id]
        exclusions = await run_uninterruptible(None, target.exclusions)
        after = 0
        removed: list[int] = []

        async def remove(chunk: list[int]) -> None:
            removed.append(await self._index.remove_files(share_id, None, chunk) or 0)

        try:
            while files := await self._index.files(share_id, after=after, limit=CHECK_FILES):
                after = files[-1].id
                excluded = await run_uninterruptible(None, excluded_files, exclusions, target.path, files)
                if self.plan is not plan:
                    return False

                for start in range(0, len(excluded), REMOVE_FILES):
                    # Also counted when this is cancelled meanwhile
                    await run_to_completion(remove(excluded[start : start + REMOVE_FILES]))

        finally:
            if any(removed):
                # What was read before this can have them
                self._rules += 1
                await run_to_completion(self.refresh_counts())

        if self.plan is not plan:
            # It was checked with the rules of before
            return False

        self._state[share_id].unchecked = False
        return True

    async def _clean_up(self) -> None:
        """Take the directories out of the index that are not shared any more"""
        for share in await self._index.shares():
            # Looked at again for each one, it can be back
            if Path(share.path) not in self.plan.by_path:
                await self._index.remove_share(share.id)
                self._left.discard(Path(share.path))

    async def refresh_counts(self, *, may_wait: bool = False) -> None:
        """Count the files again, after the index changed

        :param may_wait: others do not have to see the change right away, see
            :data:`.MAX_REPLY_AGE`
        """
        counts = await self._index.counts()
        for share_id, state in self._state.items():
            state.counts = counts.get(share_id, EMPTY_COUNTS)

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

    def owner_view(self) -> VisibleShares:
        """What the user of this client sees, which is all of it"""
        return VisibleShares(frozenset(share_id for share_id, state in self._state.items() if state.is_separated))

    def anonymous_view(self) -> VisibleShares:
        """What somebody unknown sees"""
        return self._visible(None)

    def view_for(self, username: str) -> VisibleShares:
        """The shares that a user sees"""
        return VisibleShares() if self.is_blocked(username) else self._visible(username)

    def is_blocked(self, username: str) -> bool:
        return BlockFlag.SHARES in self._users().blocked.get(username, BlockFlag.NONE)

    def _visible(self, username: str | None) -> VisibleShares:
        reveal = self._config().reveal_locked
        allowed: set[int] = set()
        locked: set[int] = set()
        for share_id, state in self._state.items():
            if state.unchecked or not state.is_separated:
                continue

            if self._has_access(state.root, username):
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

        The index can be behind the configuration, so the file has to be shared
        by the configuration as well
        """
        root = self.plan.remote_root(remote_path)
        if root is None or not self._has_access(root, username):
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
        target = self.plan.targets.get(share_id)
        if target is None or self.plan.owner(located.local_path) != target:
            raise NotSharedError(f"{located.local_path} is not in a shared directory")

        return await run_uninterruptible(None, open_shared, target, located.local_path)

    def _is_excluded(self, root: SharedRoot, path: Path) -> bool:
        share_id = self.plan.ids[root.path]
        state = self._state[share_id]
        if state.exclusions is None:
            state.exclusions = self.plan.targets[share_id].exclusions(follow=False)

        return state.exclusions.why(path.relative_to(root.path).parts) is not None

    def locate(self, remote_path: str) -> LocatedFile | None:
        """A file by the path that others see, whoever may see it"""
        root = self.plan.remote_root(remote_path)
        return None if root is None else self._find(root, remote_path)

    def _find(self, root: SharedRoot, remote_path: str) -> LocatedFile | None:
        share_id = self.plan.ids.get(root.path)
        if share_id is None:
            return None

        file = self._index.find(share_id, remote_path[len(root.prefix) :])
        return None if file is None else LocatedFile(file, remote_path, local_path(root.path, file))

    # What the server is told

    def counts(self) -> ShareCounts:
        """What somebody unknown sees, which is what the server is told"""
        visible = self.anonymous_view()
        counts = [self._state[share_id].counts for share_id in visible.open | visible.locked]
        return ShareCounts(
            sum(count.folders for count in counts),
            sum(count.files for count in counts),
            sum(count.size for count in counts),
        )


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
