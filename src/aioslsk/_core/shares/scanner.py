"""Bringing the index up to date with the disk

One scan runs at a time. What is asked while it runs is done by one scan after
it, together: a file that was there when somebody asked is always found. The
scan goes on when whoever waits for it is cancelled

A scan has two stages. The walk stores the files of all shares, a part at a
time, and takes out what is gone from every folder that it read. Then the
attributes are read of all files that have none yet, also the ones that an
earlier scan did not get to. That takes by far the longest, and by then others
can find every file. Everything that is stored stays when the scan is stopped

A share that changes while it is scanned, because it has other rules for
example, refuses what was found before and is read again
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
import threading
from typing import Protocol, TypeVar

from ..._model.enums import ShareStatus
from ..._model.events import Event, ScanFinished, ScanProgressed, ScanStarted
from ..._model.hooks import AttributeExtractor
from ..._model.shares import ScanIssue, ScanResult, ShareScanResult
from ..._model.types import ShareId
from ..._store.shares_index import FileAttributes, ScannedFile, SharesIndex, StoredFile
from ..._util.clock import Clock, epoch_to_datetime
from ..._util.log import FieldLogger
from ..._util.tasks import TaskScope, run_to_completion, run_uninterruptible
from ..._util.text import on_one_line
from .catalog import ScanState
from .exclude import Exclusions
from .layout import SEPARATOR, ScanTarget, local_path, remote_name
from .metadata import encode_attributes
from .walk import WalkedFolder, is_unmounted, mount_of, name_key, walk

__all__ = ['ScanCatalog', 'Scanner']

logger = FieldLogger(__name__)

T = TypeVar('T')
Parts = tuple[str, ...]

STORE_FILES: int = 500
"""Files that are stored in one go"""
READ_FOLDERS: int = 200
"""Folders that are read from disk in one go, when they have few files"""
READ_ATTRIBUTES: int = 50
"""Files whose attributes are read in one go"""
MAX_ISSUES: int = 1000
PROGRESS_INTERVAL: float = 1


class _ChangedError(Exception):
    """The share is another than when its scan began"""


class _UnavailableError(Exception):
    """The shared directory itself cannot be read, or its disk is not there"""


@dataclass(slots=True)
class _Request:
    """What one scan has to do. ``None`` is all shares

    :param full: the shares whose attributes are all read again
    :param parts: files and folders to look at in other shares, as the names on
        the way to them
    """

    shares: frozenset[int] | None
    full: frozenset[int] | None
    done: asyncio.Future[ScanResult]
    parts: dict[int, set[Parts]] = field(default_factory=dict)

    def add(self, shares: frozenset[int] | None, full: frozenset[int] | None) -> None:
        self.shares = _union(self.shares, shares)
        self.full = _union(self.full, full)

    def only(self, share_id: int) -> frozenset[Parts] | None:
        """The part of a share to look at, ``None`` is all of it"""
        if self.shares is None or share_id in self.shares:
            return None

        # What is in another part is looked at with that one
        wanted = self.parts.get(share_id, set())
        return frozenset(path for path in wanted if not any(path[:i] in wanted for i in range(1, len(path))))


@dataclass(slots=True)
class _Tally:
    """What the scan of one share found until now"""

    target: ScanTarget
    state: ScanState
    """Of the shared directory when the scan began. Another one means that it
    was removed and added again
    """
    only: frozenset[Parts] | None
    """The part of the share to look at, ``None`` is all of it"""
    generation: int | None = None
    """Of the share when its files were stored, ``None`` when they were not"""
    status: ShareStatus = ShareStatus.PENDING_SCAN
    added: int = 0
    updated: int = 0
    removed: int = 0
    unchanged: int = 0
    folders: int = 0
    files: int = 0
    pending: int = 0
    to_read: list[int] = field(default_factory=list)
    """The files of a part whose attributes are still to be read"""
    read: int = 0
    failed: int = 0
    excluded: int = 0
    skipped: int = 0
    issues: list[ScanIssue] = field(default_factory=list)

    def restart(self) -> None:
        """Forget what the next walk finds again"""
        self.unchanged = self.folders = self.files = self.pending = self.excluded = self.skipped = 0
        self.issues.clear()
        self.to_read.clear()

    def add_issues(self, issues: Collection[ScanIssue]) -> None:
        self.skipped += len(issues)
        told = list(issues)[: MAX_ISSUES - len(self.issues)]
        self.issues.extend(told)
        for issue in told:
            logger.debug("skipped %s : %s", on_one_line(str(issue.path)), issue.reason)

    def result(self) -> ShareScanResult:
        return ShareScanResult(
            ShareId(self.target.share_id),
            self.target.path,
            self.status,
            self.added,
            self.updated,
            self.removed,
            self.unchanged,
        )


class ScanCatalog(Protocol):
    """What the scanner needs from :class:`.Catalog`"""

    @property
    def targets(self) -> Mapping[int, ScanTarget]: ...
    def scan_state(self, share_id: int) -> ScanState | None: ...
    async def ready_target(self, share_id: int) -> ScanTarget | None: ...
    async def refresh_counts(self, *, may_wait: bool) -> None: ...
    def attributes_changed(self) -> None: ...


class Scanner:
    """Scans the shared directories. The files of all of them are found before
    the attributes of any are read

    :param extractor: reads the attributes of a file, in a thread
    """

    def __init__(
        self,
        index: SharesIndex,
        catalog: ScanCatalog,
        extractor: AttributeExtractor,
        publish: Callable[[Event], None],
        scope: TaskScope,
        clock: Clock,
    ) -> None:
        self._index: SharesIndex = index
        self._catalog: ScanCatalog = catalog
        self._extractor: AttributeExtractor = extractor
        self._publish: Callable[[Event], None] = publish
        self._scope: TaskScope = scope
        self._clock: Clock = clock

        self._waiting: _Request | None = None
        self._changed: set[int] = set()
        """The shares that are to be scanned again because their rules changed"""
        self._taken: set[int] = set()
        """The ones of those that the scan that is running does as well"""
        self._worker: asyncio.Task[None] | None = None
        self._stop: threading.Event = threading.Event()
        """Tells the thread of the scan that is running to stop"""
        self._executor: ThreadPoolExecutor | None = None
        self._on_status: Callable[[int], None] = lambda share_id: None
        self._told_at: float = -PROGRESS_INTERVAL

    @property
    def running(self) -> bool:
        return self._worker is not None

    def set_status_listener(self, listener: Callable[[int], None]) -> None:
        """Set what is told that a share is being scanned, or not any more"""
        self._on_status = listener

    def rescan(self, share_ids: Iterable[int]) -> None:
        """Scan shares again because their rules changed. A scan that is running
        does it when it still has to begin with them or starts over, otherwise
        there is another one after it
        """
        self._changed.update(share_ids)
        self._start()

    def request(
        self,
        share_ids: Iterable[int] | None = None,
        *,
        full: bool = False,
        parts: Mapping[int, Iterable[Parts]] | None = None,
    ) -> asyncio.Future[ScanResult]:
        """Ask for a scan, which starts now or after the one that is running

        :param share_ids: the shares to scan, ``None`` is all of them
        :param full: read the attributes of every file again
        :param parts: files and folders of other shares to scan as well, as the
            names on the way to them
        :return: the result, or why it failed. It does not have to be awaited
        """
        shares = None if share_ids is None else frozenset(share_ids)
        whole: frozenset[int] | None = shares if full else frozenset()
        if self._waiting is None:
            self._waiting = _Request(shares, whole, asyncio.get_running_loop().create_future())
            self._waiting.done.add_done_callback(_retrieved)

        else:
            self._waiting.add(shares, whole)

        request = self._waiting
        for share_id, wanted in (parts or {}).items():
            request.parts.setdefault(share_id, set()).update(wanted)

        self._start()
        return request.done

    async def scan(self, share_ids: Iterable[int] | None = None, *, full: bool = False) -> ScanResult:
        """Scan and wait for the result, see :meth:`request`. A caller that is
        cancelled only stops waiting
        """
        return await asyncio.shield(self.request(share_ids, full=full))

    async def cancel(self) -> None:
        """Stop the scan and drop the one after it. Whoever waits for them gets
        a result that says so
        """
        self._drop_waiting()
        worker = self._worker
        if worker is not None:
            self._stop.set()
            worker.cancel()
            await asyncio.wait([worker])
            if self._worker is worker:
                # It was cancelled before it began
                self._ended()

    async def close(self) -> None:
        """Stop for good, after nothing can ask for a scan any more"""
        await self.cancel()
        executor, self._executor = self._executor, None
        if executor is not None:
            await run_uninterruptible(None, executor.shutdown)

    # The scan

    def _start(self) -> None:
        if self._worker is None and (self._waiting is not None or self._changed):
            self._worker = self._scope.spawn(self._work(), name='scan the shares', owning=True)

    async def _work(self) -> None:
        try:
            while True:
                if self._changed:
                    self.request(self._changed)
                    self._changed.clear()

                if self._waiting is None:
                    return

                request, self._waiting = self._waiting, None
                await self._run(request)

        finally:
            self._ended()

    def _ended(self) -> None:
        self._worker = None
        if self._scope.closing:
            self._drop_waiting()

        else:
            # Asked for while this one was being cancelled
            self._start()

    def _drop_waiting(self) -> None:
        self._changed.clear()
        waiting, self._waiting = self._waiting, None
        if waiting is not None:
            waiting.done.set_result(self._result([], self._clock.monotonic(), cancelled=True))

    async def _run(self, request: _Request) -> None:
        """Do one scan and give its result to whoever asked"""
        self._stop = threading.Event()
        self._taken.clear()
        targets = self._catalog.targets
        wanted = [
            share_id
            for share_id in targets
            if request.shares is None or share_id in request.shares or share_id in request.parts
        ]
        tallies: list[_Tally] = []
        started = self._clock.monotonic()
        self._told_at = started - PROGRESS_INTERVAL
        logger.info("share scan started : %d directories", len(wanted))
        self._publish(ScanStarted(tuple(ShareId(share_id) for share_id in wanted)))
        try:
            version = getattr(self._extractor, 'version', None)
            if isinstance(version, str) and await self._index.use_extractor(version):
                self._catalog.attributes_changed()

            for share_id in wanted:
                state = self._catalog.scan_state(share_id)
                if state is None:
                    # Not shared any more
                    continue

                tally = _Tally(targets[share_id], state, request.only(share_id))
                tallies.append(tally)
                if tally.only is None:
                    self._set_scanning(tally, True)
                    if request.full is None or share_id in request.full:
                        try:
                            await self._index.forget_attributes(share_id)

                        finally:
                            self._catalog.attributes_changed()

                await self._walk_share(tally)
                if tally.generation is None:
                    self._set_scanning(tally, False)

            for tally in tallies:
                if tally.generation is not None:
                    await self._read_share(tally)
                    self._set_scanning(tally, False)

            await self._index.tidy()

        except asyncio.CancelledError:
            self._stop_scanning(tallies)
            self._finish(request, self._result(tallies, started, cancelled=True))
            raise

        except Exception as exc:
            self._stop_scanning(tallies)
            # Nothing else asks for these
            self._changed |= self._taken
            logger.warning("share scan failed", exc_info=exc)
            self._publish(ScanFinished(self._result(tallies, started, cancelled=True)))
            request.done.set_exception(exc)

        else:
            self._finish(request, self._result(tallies, started, cancelled=False))

    def _stop_scanning(self, tallies: list[_Tally]) -> None:
        for tally in tallies:
            if tally.state.active:
                self._set_scanning(tally, False)

    def _set_scanning(self, tally: _Tally, scanning: bool) -> None:
        tally.state.active = scanning
        self._on_status(tally.target.share_id)

    def _finish(self, request: _Request, result: ScanResult) -> None:
        logger.info(
            "share scan %s in %.1f seconds : %d files added, %d updated, %d removed, %d unchanged, %d skipped",
            "cancelled" if result.cancelled else "completed",
            result.duration.total_seconds(),
            sum(share.added for share in result.shares),
            sum(share.updated for share in result.shares),
            sum(share.removed for share in result.shares),
            sum(share.unchanged for share in result.shares),
            result.skipped,
        )
        self._publish(ScanFinished(result))
        request.done.set_result(result)

    def _result(self, tallies: list[_Tally], started: float, *, cancelled: bool) -> ScanResult:
        duration = self._clock.monotonic() - started
        issues = [issue for tally in tallies for issue in tally.issues]
        return ScanResult(
            started_at=epoch_to_datetime(self._clock.time() - duration),
            duration=timedelta(seconds=duration),
            shares=tuple(tally.result() for tally in tallies),
            metadata_read=sum(tally.read for tally in tallies),
            metadata_failed=sum(tally.failed for tally in tallies),
            excluded=sum(tally.excluded for tally in tallies),
            skipped=sum(tally.skipped for tally in tallies),
            errors=tuple(issues[:MAX_ISSUES]),
            cancelled=cancelled,
        )

    def _current(self, tally: _Tally) -> bool:
        """Whether a share is still the one that is scanned, with the same rules"""
        share_id = tally.target.share_id
        return self._catalog.scan_state(share_id) is tally.state and self._catalog.targets.get(share_id) == tally.target

    async def _walk_share(self, tally: _Tally) -> None:
        """The first stage for one share. ``tally.generation`` is ``None`` after
        it when there is nothing to go on with
        """
        share_id = tally.target.share_id
        while True:
            tally.generation = None
            target = await self._catalog.ready_target(share_id)
            if target is None or self._catalog.scan_state(share_id) is not tally.state:
                # Not shared any more, or added again and scanned for that
                return

            tally.target = target
            generation = await self._index.next_generation(share_id)
            if generation is None:
                return

            if not self._current(tally):
                continue

            if tally.only is None and share_id in self._changed:
                self._changed.discard(share_id)
                self._taken.add(share_id)

            try:
                await self._store_share(tally, generation)

            except _ChangedError:
                logger.debug("%s changed during the scan, restarting it", target.path)
                tally.restart()
                continue

            except _UnavailableError as exc:
                logger.warning("shared directory %s is unavailable : %s", target.path, exc)
                tally.state.error = str(exc)
                tally.status = ShareStatus.UNAVAILABLE
                tally.add_issues([ScanIssue(target.path, str(exc))])
                return

            tally.state.error = None
            tally.generation = generation
            return

    async def _store_share(self, tally: _Tally, generation: int) -> None:
        target = tally.target
        exclusions = await self._in_thread(target.exclusions)
        before = tally.added + tally.updated + tally.removed
        removed = tally.removed
        try:
            await self._store_walk(tally, generation, exclusions, tally.only)

        finally:
            if tally.added + tally.updated + tally.removed != before:
                may_wait = tally.only is not None and tally.removed == removed
                await run_to_completion(self._catalog.refresh_counts(may_wait=may_wait))

    async def _read_share(self, tally: _Tally) -> None:
        """The second stage for one share, with the first one again when the
        share changed since
        """
        share_id = tally.target.share_id
        while tally.generation is not None:
            read = tally.read + tally.failed
            try:
                await self._read_new(tally, tally.generation, tally.only)
                if not self._current(tally):
                    raise _ChangedError

                if tally.only is None:
                    moment = self._clock.time()
                    stored = await self._index.set_scanned(share_id, tally.generation, moment, tally.target.fingerprint)
                    if not stored or not self._current(tally):
                        raise _ChangedError

                    tally.state.scanned_at = moment

            except _ChangedError:
                logger.debug("%s changed during the scan, restarting it", tally.target.path)
                tally.restart()
                await self._walk_share(tally)
                continue

            finally:
                if tally.read + tally.failed != read:
                    self._catalog.attributes_changed()

            # After the scan of a part, nothing is known about the rest of it
            tally.status = ShareStatus.PENDING_SCAN if tally.state.scanned_at is None else ShareStatus.READY
            return

    async def _read_new(self, tally: _Tally, generation: int, only: frozenset[Parts] | None) -> None:
        if only is None:
            await self._read_attributes(tally, generation)

        else:
            for start in range(0, len(tally.to_read), READ_ATTRIBUTES):
                files = await self._index.files_by_id(tally.to_read[start : start + READ_ATTRIBUTES])
                await self._read_files(tally, generation, files)

    # The files

    async def _store_walk(
        self, tally: _Tally, generation: int, exclusions: Exclusions, only: frozenset[Parts] | None
    ) -> None:
        target = tally.target
        folders = walk(
            target.path,
            target.others,
            exclusions,
            follow_symlinks=target.follow_symlinks,
            stopped=self._stop.is_set,
            only=only,
        )
        seen: set[str] = set()
        unknown: set[str] = set()
        while batch := await self._in_thread(_next_folders, folders):
            if not batch[0].folder:
                await self._check_mount(target, batch[0].empty)

            readable = [folder for folder in batch if folder.readable]
            seen.update(folder.folder for folder in batch)
            unknown.update(folder.folder for folder in batch if not folder.readable)
            unknown.update(path for folder in batch for path in folder.unknown)
            for folder in batch:
                tally.excluded += folder.excluded
                tally.add_issues(folder.issues)

            files = [file for folder in readable for file in folder.files]
            for start in range(0, len(files), STORE_FILES):
                await run_to_completion(self._store_files(tally, generation, files[start : start + STORE_FILES]))

            await self._remove_gone(tally, generation, readable, unknown)
            tally.folders += len(batch)
            tally.files += len(files)
            self._tell(tally)

        if self._stop.is_set():
            # The walk ends early then, and what it did not get to is not gone
            raise asyncio.CancelledError

        gone = [
            folder
            for folder in await self._index.folders(target.share_id)
            if folder not in seen and not _is_unknown(folder, unknown) and (only is None or _is_in(folder, only))
        ]
        for start in range(0, len(gone), READ_FOLDERS):
            known = await self._index.files_in(target.share_id, gone[start : start + READ_FOLDERS])
            await self._remove(tally, generation, [file_id for files in known.values() for file_id in files.values()])

        if only is not None:
            # A file of which the folder is gone too: the walk did not get there
            lost: dict[str, set[str]] = {}
            for path in only:
                lost.setdefault(SEPARATOR.join(map(remote_name, path[:-1])), set()).add(name_key(path[-1]))

            missed = [
                WalkedFolder(folder, only=frozenset(names))
                for folder, names in lost.items()
                if folder not in seen and not _is_unknown(folder, unknown)
            ]
            await self._remove_gone(tally, generation, missed, unknown)

    async def _check_mount(self, target: ScanTarget, empty: bool) -> None:
        """A disk that is not mounted leaves the folder behind that it was
        mounted on, which can have files of its own. Only a disk that is known
        to be gone counts: a directory that is empty is just that

        :raise _UnavailableError: it is gone
        """
        known = await self._index.mount(target.share_id)
        if known is not None and await self._in_thread(is_unmounted, target.path, known):
            raise _UnavailableError(
                f"nothing is mounted at {known} any more. "
                "Remove the directory and add it again when it is not on that disk any more"
            )

        if empty:
            return

        mount = await self._in_thread(mount_of, target.path)
        if mount != known:
            await self._index.set_mount(target.share_id, mount)

    # What is stored is stored, also when the scan is cancelled meanwhile. These
    # run to their end, so that what they did is always counted

    async def _store_files(self, tally: _Tally, generation: int, files: list[ScannedFile]) -> None:
        stored = await self._index.store_files(tally.target.share_id, generation, files)
        if stored is None:
            raise _ChangedError

        tally.added += stored.added
        tally.updated += stored.updated
        tally.unchanged += stored.unchanged
        tally.pending += len(stored.to_read)
        if tally.only is not None:
            tally.to_read.extend(stored.to_read)

    async def _remove_files(self, tally: _Tally, generation: int, file_ids: list[int]) -> None:
        removed = await self._index.remove_files(tally.target.share_id, generation, file_ids)
        if removed is None:
            raise _ChangedError

        tally.removed += removed

    async def _store_attributes(self, tally: _Tally, generation: int, read: list[FileAttributes], failed: int) -> None:
        if await self._index.store_attributes(tally.target.share_id, generation, read) is None:
            raise _ChangedError

        tally.read += len(read) - failed
        tally.failed += failed

    async def _remove_gone(
        self, tally: _Tally, generation: int, folders: Collection[WalkedFolder], unknown: Collection[str]
    ) -> None:
        """Take out the files that are not in their folder any more"""
        known = await self._index.files_in(tally.target.share_id, [folder.folder for folder in folders])
        gone: list[int] = []
        for folder in folders:
            there = {file.name for file in folder.files}
            gone += [
                file_id
                for name, file_id in known[folder.folder].items()
                if name not in there
                and (folder.only is None or name_key(name) in folder.only)
                and (f'{folder.folder}{SEPARATOR}{name}' if folder.folder else name) not in unknown
            ]

        await self._remove(tally, generation, gone)

    async def _remove(self, tally: _Tally, generation: int, file_ids: list[int]) -> None:
        for start in range(0, len(file_ids), STORE_FILES):
            await run_to_completion(self._remove_files(tally, generation, file_ids[start : start + STORE_FILES]))

    # The attributes

    async def _read_attributes(self, tally: _Tally, generation: int) -> None:
        target = tally.target
        after: StoredFile | None = None
        while files := await self._index.unread_files(target.share_id, after=after, limit=READ_ATTRIBUTES):
            after = files[-1]
            await self._read_files(tally, generation, files)

    async def _read_files(self, tally: _Tally, generation: int, files: list[StoredFile]) -> None:
        target = tally.target
        read, failed = await self._in_thread(_extract, self._extractor, target.path, files, self._stop)
        await run_to_completion(self._store_attributes(tally, generation, read, failed))
        tally.pending = max(tally.pending - len(files), 0)
        self._tell(tally)

    # The rest

    def _tell(self, tally: _Tally) -> None:
        now = self._clock.monotonic()
        if now - self._told_at >= PROGRESS_INTERVAL:
            self._told_at = now
            self._publish(ScanProgressed(ShareId(tally.target.share_id), tally.folders, tally.files, tally.pending))

    async def _in_thread(self, fn: Callable[..., T], *args: object) -> T:
        """Run something in the thread of the scans, there is one: the next part
        only starts after the one before it
        """
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='aioslsk-scan')

        return await run_uninterruptible(self._executor, lambda: fn(*args))


def _union(one: frozenset[int] | None, other: frozenset[int] | None) -> frozenset[int] | None:
    return None if one is None or other is None else one | other


def _retrieved(future: asyncio.Future[ScanResult]) -> None:
    """Nobody has to wait for a scan, its failure is in the log"""
    if not future.cancelled():
        future.exception()


def _is_unknown(folder: str, unknown: Collection[str]) -> bool:
    """Whether a folder is, or is in, something that could not be read"""
    if not unknown:
        return False

    parts = folder.split(SEPARATOR)
    return any(SEPARATOR.join(parts[:length]) in unknown for length in range(1, len(parts) + 1))


def _is_in(folder: str, wanted: Collection[Parts]) -> bool:
    """Whether a folder is, or is in, one of these"""
    parts = tuple(map(name_key, folder.split(SEPARATOR)))
    return any(parts[: len(path)] == tuple(map(name_key, path)) for path in wanted)


def _next_folders(folders: Iterator[WalkedFolder]) -> list[WalkedFolder]:
    """The next part of the walk, empty at the end of it"""
    batch: list[WalkedFolder] = []
    files = 0
    try:
        for folder in folders:
            batch.append(folder)
            files += len(folder.files)
            if files >= STORE_FILES or len(batch) >= READ_FOLDERS:
                break

    except OSError as exc:
        raise _UnavailableError(exc.strerror or str(exc)) from exc

    return batch


def _extract(
    extractor: AttributeExtractor, directory: Path, files: list[StoredFile], stop: threading.Event
) -> tuple[list[FileAttributes], int]:
    """Read the attributes of files, except of the ones that are not the same any
    more as in the index: the next scan finds those

    :return: what was read, and how many of them have no attributes because
        reading failed
    """
    read: list[FileAttributes] = []
    failed = 0
    for file in files:
        if stop.is_set():
            break

        path = local_path(directory, file)
        attributes = b''
        broken = False
        try:
            if not _is_same(path, file):
                continue

            try:
                attributes = encode_attributes(extractor(path))

            except Exception as exc:
                logger.debug("failed to read attributes of %s : %r", on_one_line(str(path)), exc)
                broken = True

            # It can change while it is read
            if not _is_same(path, file):
                continue

        except OSError:
            continue

        failed += broken
        read.append(FileAttributes(file.id, file.size, file.modified, attributes, file.local_folder, file.local_name))

    return read, failed


def _is_same(path: Path, file: StoredFile) -> bool:
    info = path.stat()
    return (info.st_size, info.st_mtime_ns) == (file.size, file.modified)
