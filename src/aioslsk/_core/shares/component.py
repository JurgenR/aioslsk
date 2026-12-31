"""The shared directories and their scans, as one part of the client

Wires the directories to the scanner: a change of the configuration asks for
the scans that it needs. Tells the application what happens to a directory
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Iterable
from dataclasses import replace
from pathlib import Path

from ..._model.config import Config, DownloadConfig, SearchConfig, SharesConfig, UsersConfig, incomplete_directory
from ..._model.enums import ShareStatus
from ..._model.errors import ClientStoppedError, ShareError
from ..._model.events import (
    Event,
    SharedDirectoryAdded,
    SharedDirectoryRemoved,
    SharedDirectoryStatusChanged,
    SharedDirectoryUpdated,
)
from ..._model.hooks import AttributeExtractor
from ..._model.shares import (
    DirectoryListing,
    ScanResult,
    SearchMatches,
    SharedDirectorySnapshot,
    SharedFile,
    ShareStats,
)
from ..._model.types import ShareId
from ..._store.shares_index import SharesIndex
from ..._util.clock import Clock, TimerHandle, epoch_to_datetime
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope, run_uninterruptible
from ...protocol import messages as m
from ..ask import ServerSender, send_if_connected
from ..remote_files import extension_of
from ..session import SessionInfo
from .catalog import Catalog, VisibleShares
from .layout import SharedRoot
from .metadata import decode_attributes
from .queries import ShareQueries
from .scanner import Scanner
from .source import why_excluded

__all__ = ['SharedDirectories']


class SharedDirectories:
    """The shared directories

    :param config: the part of the configuration with the shares
    :param users: the part with the friends and the blocked users
    :param downloads: the part with the directory of the unfinished downloads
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
        extractor: AttributeExtractor,
        publish: Callable[[Event], None],
        scope: TaskScope,
        clock: Clock,
        *,
        login: str | None = None,
    ) -> None:
        self._link: ServerSender = link
        self._config: ConfigView[SharesConfig] = config
        self._downloads: ConfigView[DownloadConfig] = downloads
        self._publish: Callable[[Event], None] = publish
        self._clock: Clock = clock
        self._told: dict[ShareId, SharedDirectorySnapshot] = {}
        """The directories as the application knows them from the events"""
        self._not_scanned: set[Path] = set()
        """Directories that are being added and not to be scanned"""
        self._finished: list[Path] = []
        """Files that came in before the index was open"""
        self._timer: TimerHandle | None = None
        self._open: bool = False
        self._closing: bool = False
        self._online: bool = False
        self._announced: m.SharedFoldersFiles.Request | None = None
        """What the server was told in this session"""

        self.catalog: Catalog = Catalog(index, config, users, downloads, scope, self._announce, login=login)
        self.queries: ShareQueries = ShareQueries(self.catalog, index, search, scope, clock)
        self.scanner: Scanner = Scanner(
            index,
            self.catalog,
            extractor,
            publish,
            scope,
            clock,
        )
        self.catalog.set_rescan_listener(self._scan_changed)
        self.catalog.set_update_listener(self._changed)
        self._on_change: Callable[[], None] = lambda: None
        self.scanner.set_status_listener(self._status_changed)

    async def start(self) -> None:
        """Open the index and start the scan of the start

        :raise ShareError: an alias is in use by another directory
        """
        to_scan = await self.catalog.open()
        self._told = {directory.id: directory for directory in self.directories()}
        self._open = True
        if self._config().scan_on_start and self._told:
            self.scanner.request()

        elif to_scan:
            self.scanner.request(to_scan)

        finished, self._finished = self._finished, []
        for path in finished:
            self.file_added(path)

        self._set_timer()

    async def stop(self) -> None:
        """Stop the scan, before the database closes"""
        self._closing = True
        self._cancel_timer()
        await self.scanner.close()

    def session_started(self, info: SessionInfo) -> None:
        self._online = True
        self._announced = None
        self._announce()

    def session_ended(self) -> None:
        self._online = False

    def _announce(self) -> None:
        """Tell the server how much is shared, when that is different"""
        if not self._online:
            return

        counts = self.catalog.counts()
        message = m.SharedFoldersFiles.Request(counts.folders, counts.files)
        if message != self._announced:
            self._announced = message
            send_if_connected(self._link, message, what="shared file count")

    # The configuration

    def check_config(self, config: Config) -> None:
        """Refuse a configuration that is not valid with what is stored

        :raise ShareError: an alias is in use by another directory
        """
        self.catalog.check_config(config)

    def config_changed(self, old: Config, new: Config) -> None:
        self.catalog.config_changed(old, new)
        if self._open and not self._closing and old.shares.rescan_interval != new.shares.rescan_interval:
            self._set_timer()

    async def check_directory(self, path: Path) -> None:
        """Refuse what cannot be shared

        :raise ShareError: it is not a directory or it is in the one of the
            unfinished downloads
        """
        incomplete = incomplete_directory(self._downloads())

        def check() -> str | None:
            if not path.is_dir():
                return "it is not a directory that can be read"

            if incomplete is not None and (
                path.is_relative_to(incomplete) or path.resolve().is_relative_to(incomplete.resolve())
            ):
                return "it is in the directory of the incomplete downloads"

            return None

        reason = await run_uninterruptible(None, check)
        if reason is not None:
            raise ShareError(path, reason)

    def leave_unscanned(self, path: Path) -> None:
        """Do not scan a directory when it is added, until
        :meth:`end_unscanned`
        """
        self._not_scanned.add(path)

    def end_unscanned(self, path: Path) -> None:
        self._not_scanned.discard(path)

    async def updated(self) -> None:
        """Wait until the index is up to date with the configuration

        :raise ClientStoppedError: the client was stopped meanwhile
        """
        await self.catalog.updated()

    # Scanning

    @property
    def scan_running(self) -> bool:
        return self.scanner.running

    async def scan(self, share_ids: Collection[int] | None, *, full: bool) -> ScanResult:
        if self._closing:
            raise ClientStoppedError("the client is stopping")

        return await self.scanner.scan(share_ids, full=full)

    async def refresh(self, paths: Iterable[Path]) -> ScanResult:
        """Scan only these files and directories. What is not in a shared
        directory is left out
        """
        if self._closing:
            raise ClientStoppedError("the client is stopping")

        shares, parts = self.catalog.plan.places(paths)
        return await asyncio.shield(self.scanner.request(shares, parts=parts))

    def file_added(self, path: Path) -> None:
        """A file came in that can be in a shared directory, such as a download
        that is finished. This does not wait for the scan of it
        """
        if self._closing:
            return

        if not self._open:
            self._finished.append(path)
            return

        shares, parts = self.catalog.plan.places([path])
        if shares or parts:
            self.scanner.request(shares, parts=parts)

    async def cancel_scan(self) -> None:
        await self.scanner.cancel()

    def _scan_changed(self, share_ids: frozenset[int]) -> None:
        skipped = {self.catalog.plan.ids.get(path) for path in self._not_scanned}
        wanted = share_ids - skipped
        if wanted and not self._closing:
            self.scanner.rescan(wanted)

    def _set_timer(self) -> None:
        self._cancel_timer()
        interval = self._config().rescan_interval
        if interval is not None:
            self._timer = self._clock.call_later(interval.total_seconds(), self._rescan)

    def _cancel_timer(self) -> None:
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()

    def _rescan(self) -> None:
        # One that takes longer than the interval is not followed by another
        if self._told and not self.scanner.running:
            self.scanner.request()

        self._set_timer()

    # What is shared

    def directories(self) -> tuple[SharedDirectorySnapshot, ...]:
        """The shared directories, in the order of the configuration. One that
        was just added is in it when it is in the index
        """
        snapshots = []
        for root in self.catalog.plan.roots:
            share_id = self.catalog.plan.ids.get(root.path)
            if share_id is not None:
                snapshots.append(self._snapshot(root, ShareId(share_id)))

        return tuple(snapshots)

    def _snapshot(self, root: SharedRoot, share_id: ShareId) -> SharedDirectorySnapshot:
        directory = root.directory
        counts = self.catalog.counts_of(share_id)
        scan = self.catalog.scan_state(share_id)
        assert scan is not None
        return SharedDirectorySnapshot(
            id=share_id,
            path=root.path,
            alias=root.name,
            alias_is_default=directory.alias is None,
            access=directory.access,
            users=directory.users,
            exclude=tuple(Path(path) for path in directory.exclude),
            status=scan.status,
            folders=counts.folders,
            files=counts.files,
            size=counts.size,
            last_scan=None if scan.scanned_at is None else epoch_to_datetime(scan.scanned_at),
            last_error=scan.error,
        )

    def stats(self) -> ShareStats:
        directories = self.directories()
        public = self.catalog.counts()
        return ShareStats(
            folders=sum(directory.folders for directory in directories),
            files=sum(directory.files for directory in directories),
            size=sum(directory.size for directory in directories),
            public_folders=public.folders,
            public_files=public.files,
        )

    def get_file(self, remote_path: str) -> SharedFile | None:
        found = self.catalog.locate(remote_path)
        if found is None:
            return None

        file = found.file
        return SharedFile(
            remote_path=remote_path,
            local_path=found.local_path,
            share_id=ShareId(file.share_id),
            size=file.size,
            modified=epoch_to_datetime(file.modified / 1e9),
            extension=extension_of(file.name),
            attributes=decode_attributes(file.attributes),
        )

    async def list_directory(self, remote_directory: str, as_user: str | None) -> DirectoryListing:
        return await self.queries.list_directory(remote_directory, self._seen_by(as_user))

    async def search(self, query: str, as_user: str | None, limit: int) -> SearchMatches:
        return await self.queries.search(query, self._seen_by(as_user), limit)

    def _seen_by(self, username: str | None) -> VisibleShares:
        return self.catalog.owner_view() if username is None else self.catalog.view_for(username)

    async def why_excluded(self, path: Path) -> str | None:
        """Why a path is not shared, ``None`` when no rule excludes it"""
        target = self.catalog.plan.owner(path)
        if target is None:
            return "it is not in a shared directory"

        return await run_uninterruptible(None, why_excluded, target, path)

    # What the application is told

    def set_change_listener(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` when what is shared can be different. It is called
        often during a scan and does not raise
        """
        self._on_change = listener

    def _status_changed(self, share_id: int) -> None:
        """Tell what a scan changed of one shared directory"""
        self._on_change()
        key = ShareId(share_id)
        previous = self._told.get(key)
        plan = self.catalog.plan
        if previous is None or key not in plan.targets:
            return

        current = self._snapshot(plan.by_path[previous.path], key)
        if _settings(previous) != _settings(current):
            # The index is not up to date yet, both are told after that
            return

        self._told[key] = current
        if previous.status is not current.status:
            self._publish(SharedDirectoryStatusChanged(current, previous.status))

    def _changed(self) -> None:
        self._on_change()
        self._tell()

    def _tell(self) -> None:
        """Tell what is different from the last time"""
        if not self._open:
            return

        told, self._told = self._told, {directory.id: directory for directory in self.directories()}
        for share_id, before in told.items():
            if share_id not in self._told:
                self._publish(SharedDirectoryRemoved(before))

        for share_id, directory in self._told.items():
            previous = told.get(share_id)
            if previous is None:
                self._publish(SharedDirectoryAdded(directory))
                continue

            if _settings(previous) != _settings(directory):
                self._publish(SharedDirectoryUpdated(directory))

            if previous.status is not directory.status:
                self._publish(SharedDirectoryStatusChanged(directory, previous.status))


def _settings(directory: SharedDirectorySnapshot) -> SharedDirectorySnapshot:
    """A directory without what a scan changes"""
    return replace(directory, status=ShareStatus.READY, folders=0, files=0, size=0, last_scan=None, last_error=None)
