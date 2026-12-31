"""Download storage on the file system

Unfinished downloads live in an incomplete folder, in files that are named
``<install>-<transfer id>-<name>``. The install id and the transfer id make a
name unique, also between two installations that share a folder. The name that
the peer chose keeps the file recognisable. Nothing is written to the final
path until the download is whole: then :mod:`.finaliser` puts it there
"""

from __future__ import annotations

from collections.abc import Collection, Sequence, Set
from concurrent.futures import ThreadPoolExecutor
import errno
import os
from pathlib import Path
import re
import sys
from typing import Callable, TypeVar, TypeVarTuple

from ..._model.config import INCOMPLETE_DIRECTORY, DownloadConfig
from ..._model.enums import OnExists, TransferState
from ..._model.paths import sanitize_path_component, split_remote_path
from ..._model.storage import FinalisationLog, PartialWriter, Recovery, StoredBytes
from ..._model.transfers import TransferSnapshot
from ..._model.types import TransferId
from ..._util.config_view import ConfigView
from ..._util.log import FieldLogger
from ..._util.turns import Turns
from ..._util.tasks import run_to_completion, run_uninterruptible
from ..._util.text import on_one_line
from ..._util.fileops import FileOps
from .finaliser import Finaliser, FinalisationRecord, Phase, existing_file

__all__ = ['FileSystemDownloadStorage', 'partial_name']

logger = FieldLogger(__name__)

T = TypeVar('T')
Ts = TypeVarTuple('Ts')

IO_THREADS: int = 4
READ_TRIES: int = 3
"""How often a finished file is read again that is written to meanwhile"""
READ_THREADS: int = 2
"""Of their own, so that readers do not keep a download from being written"""
WRITE_SIZE: int = 1024 * 1024


class _Writer:
    """The partial file of one transfer, appended to in threads"""

    def __init__(
        self, storage: FileSystemDownloadStorage, transfer_id: int, fd: int, path: Path, offset: int, size: int
    ) -> None:
        self._storage: FileSystemDownloadStorage = storage
        self._id: int = transfer_id
        self._fd: int | None = fd
        self.incomplete_path: Path | None = path
        self.offset: int = offset
        self.size: int = size
        self.position: int = offset
        """The bytes that are in the file"""

    @property
    def remaining(self) -> int:
        return max(self.size - self.position, 0)

    async def write(self, data: bytes) -> None:
        if self._fd is None:
            raise ValueError("the partial data is closed")

        await self._storage._io(self._write, data)

    def _write(self, data: bytes) -> None:
        """All of the chunk, or none of it: a chunk that stops half way is cut
        off again, so the size of the file stays the bytes that were received
        """
        fd = self._fd
        assert fd is not None
        ops = self._storage._ops
        view = memoryview(data)
        written = 0
        try:
            while written < len(view):
                written += ops.write(fd, view[written : written + WRITE_SIZE])
        except BaseException:
            self._cut(fd, self.position)
            raise

        self.position += len(data)

    async def flush(self) -> None:
        """The writes go to the file as they come, readers see them at once"""

    def abandon(self) -> None:
        """Close a file that nobody was given, because the caller was
        cancelled while it was opened. The descriptor of a new file is closed
        at once, nothing is written to it yet
        """
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                self._storage._ops.close(fd)
            except OSError:
                logger.warning("failed to close %s", self.incomplete_path, exc_info=True)

    async def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return

        self._storage._writers.pop(self._id, None)
        await self._storage._io(self._close, fd)

    def _close(self, fd: int) -> None:
        """Synced, so that what stops here is not lost with the power

        Some disks tell only now that they refuse what was written, and they
        tell it once. Nobody knows which bytes are there then, so what this
        writer added is cut off again
        """
        ops = self._storage._ops
        try:
            ops.fsync(fd)

        except OSError:
            self._cut(fd, self.offset)
            raise

        finally:
            try:
                ops.close(fd)

            except OSError:
                # Everything is on the disk by now, or it was refused already
                logger.warning("failed to close %s", self.incomplete_path, exc_info=True)

    def _cut(self, fd: int, size: int) -> None:
        try:
            self._storage._ops.truncate(fd, size)

        except OSError:
            logger.warning("failed to truncate %s to %d bytes", self.incomplete_path, size, exc_info=True)


class FileSystemDownloadStorage:
    """The default storage: files in a folder

    :param config: the download settings, read when they are used
    :param install_id: the id of this installation, the start of the names of
        the files that it owns
    :param ops: the calls that touch the disk, replaced in tests
    :param platform: ``sys.platform`` unless it is given, changed by tests
    """

    resumable: bool = True
    """Partial data survives a pause and a retry"""
    persistent: bool = True
    """Partial data survives a restart"""

    def __init__(
        self,
        config: ConfigView[DownloadConfig],
        install_id: str,
        *,
        ops: FileOps | None = None,
        platform: str | None = None,
        use_links: bool = True,
    ) -> None:
        self._config: ConfigView[DownloadConfig] = config
        self._install_id: str = install_id
        self._ops: FileOps = ops if ops is not None else FileOps()
        self.unsettled: Callable[[], Sequence[tuple[TransferId, str]]] = tuple
        """Set by the transfers: what this storage has stored of the
        finalisations that are not settled, with the transfer of each. Their
        files can still be thrown away
        """
        self._executor: ThreadPoolExecutor | None = None
        self._read_executor: ThreadPoolExecutor | None = None
        self._writers: dict[int, _Writer] = {}
        self._turns: Turns[int] = Turns()
        """Who moves, removes or reads the file of a transfer, one at a time:
        Windows does not move a file that is open
        """
        self._opening: dict[int, tuple[Path, int]] = {}
        """The downloads that are being opened: the folder and what they will
        need, so that two that start together do not both count on the same
        free space
        """
        self._finaliser: Finaliser = Finaliser(
            self._ops, self._io, self._turns.take, install_id, platform=platform or sys.platform, use_links=use_links
        )
        escaped = re.escape(install_id)
        self._partial = re.compile(rf'^{escaped}-(\d+)-')
        self._staging = re.compile(rf'^\.{escaped}-(\d+)\.tmp$')
        self._reserved = re.compile(rf'^\.?{escaped}-\d+[-.]', re.IGNORECASE)
        """The names that this installation gives and removes again"""
        self._foreign = re.compile(r'^[A-Za-z0-9]{6}-\d+-')

    def __len__(self) -> int:
        """The partial files that are open"""
        return len(self._writers)

    async def close(self) -> None:
        """Release the threads, after every writer is closed"""
        executors = self._executor, self._read_executor
        self._executor = self._read_executor = None
        for executor in executors:
            if executor is not None:
                executor.shutdown(wait=True)

    async def _io(self, fn: Callable[[*Ts], T], /, *args: *Ts) -> T:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=IO_THREADS, thread_name_prefix='aioslsk-files')

        return await run_uninterruptible(self._executor, fn, *args)

    # Where things are

    def incomplete_directory(self) -> Path:
        config = self._config()
        if config.incomplete_directory is not None:
            return Path(config.incomplete_directory)

        if config.directory is None:
            raise OSError(errno.ENOENT, "no download directory is set")

        return Path(config.directory) / INCOMPLETE_DIRECTORY

    def _incomplete_directory_of(self, transfer: TransferSnapshot) -> Path:
        """Where the partial file of a download goes: the folder of the
        settings, or when there is no download directory, a folder next to
        where the file is going
        """
        try:
            return self.incomplete_directory()

        except OSError:
            if transfer.destination is None:
                raise

            return transfer.destination.parent / INCOMPLETE_DIRECTORY

    def _name(self, transfer: TransferSnapshot) -> str:
        portable = self._config().portable_filenames
        return partial_name(self._install_id, transfer.id, transfer.remote_path, portable=portable)

    # Partial data

    async def open_partial(self, transfer: TransferSnapshot, size: int, *, resume: bool) -> PartialWriter:
        directory = self._incomplete_directory_of(transfer)
        stored = transfer.incomplete_path
        path = stored if resume and stored is not None else directory / self._name(transfer)
        minimum = self._config().min_free_space
        # What the other downloads still need, taken on the loop: the thread
        # does not look at what the loop changes
        others = [
            (w.incomplete_path.parent, w.remaining)
            for other_id, w in self._writers.items()
            if other_id != transfer.id and w.incomplete_path is not None
        ]
        others.extend(entry for other_id, entry in self._opening.items() if other_id != transfer.id)

        # Registered before anything is awaited, so the next one sees it. The
        # whole file is counted, which is the most it can need
        self._opening[transfer.id] = (path.parent, size)
        made: list[_Writer] = []
        try:
            async with self._turns.take(transfer.id):
                await self._io(self._open, made, transfer, directory, path, stored, size, resume, minimum, others)

        except BaseException:
            # A cancel waits for the thread and then leaves, and the file
            # that it opened has no owner: it is closed here
            for writer in made:
                writer.abandon()

            raise

        finally:
            self._opening.pop(transfer.id, None)

        writer = made[0]
        self._writers[transfer.id] = writer
        return writer

    def _open(
        self,
        made: list[_Writer],
        transfer: TransferSnapshot,
        directory: Path,
        path: Path,
        stored: Path | None,
        size: int,
        resume: bool,
        minimum: int,
        others: list[tuple[Path, int]],
    ) -> None:
        """Open the partial file and put the writer in ``made``"""
        ops = self._ops
        ops.makedirs(path.parent)
        if path.parent == directory:
            ops.hide(directory)

        if not resume and stored is not None and stored != path:
            self._remove(stored)

        existing = ops.stat_size(path) if resume else None
        if existing is not None and existing > size:
            # Longer than the file is going to be: it was changed outside of
            # the library, so it is not ours to continue with and is started
            # again like any file that is in the way
            existing = None

        if existing is not None and existing < size and ops.links(path) > 1:
            # It has another name, so somebody has it as a file that is whole
            existing = None

        offset = existing if existing is not None else 0
        self._check_space(path.parent, size - min(offset, size), minimum, others)

        if existing is not None:
            fd = ops.open_append(path)
        else:
            # What is there is not to be continued. It is not emptied: a file
            # with a second name would lose its content under both
            self._remove(path)
            fd = ops.open_new(path)

        made.append(_Writer(self, transfer.id, fd, path, offset, size))

    def _check_space(self, directory: Path, remaining: int, minimum: int, others: list[tuple[Path, int]]) -> None:
        """Whether the disk has room for this download and the others that
        are running on it. It is advice: the disk can still fill up
        """
        device = self._ops.device(directory)
        busy = sum(need for folder, need in others if self._ops.device(folder) == device)
        free = self._ops.free_space(directory)
        if free < remaining + busy + minimum:
            raise OSError(
                errno.ENOSPC,
                f"{free} bytes are free, {remaining} are needed, {busy} for the other downloads and {minimum} are to"
                " stay free",
            )

    async def discard(self, transfer: TransferSnapshot, log: FinalisationLog) -> None:
        writer = self._writers.get(transfer.id)
        if writer is not None:
            await writer.close()

        record = None if log.data is None else _record_or_none(log.data)
        async with self._turns.take(transfer.id):
            await self._io(self._discard, transfer, record)

        if log.data is not None:
            await log.store(None)

    def _discard(self, transfer: TransferSnapshot, record: FinalisationRecord | None) -> None:
        if record is not None:
            self._finaliser.discard(record)

        self._remove_partial(transfer)

    def _remove_partial(self, transfer: TransferSnapshot) -> None:
        paths = [transfer.incomplete_path]
        try:
            paths.append(self._incomplete_directory_of(transfer) / self._name(transfer))
        except OSError:
            pass

        for path in paths:
            if path is not None:
                self._remove(path)

    def _remove(self, path: Path) -> None:
        try:
            self._ops.unlink(path)

        except FileNotFoundError:
            pass

    # Reading

    async def stored_size(self, transfer: TransferSnapshot) -> int:
        path = transfer.incomplete_path
        return 0 if path is None else await self._io(self._ops.stat_size, path) or 0

    async def read_at(self, transfer: TransferSnapshot, offset: int, size: int) -> StoredBytes:
        finished = transfer.state is TransferState.COMPLETE
        path = transfer.local_path if finished else transfer.incomplete_path
        if path is None:
            raise FileNotFoundError(errno.ENOENT, f"there is no file of transfer {transfer.id}")

        async with self._turns.take(transfer.id):
            if self._read_executor is None:
                self._read_executor = ThreadPoolExecutor(READ_THREADS, thread_name_prefix='aioslsk-read')

            total = transfer.size if finished else None
            return await run_uninterruptible(self._read_executor, self._read, path, offset, size, total)

    def _read(self, path: Path, offset: int, size: int, total: int | None) -> StoredBytes:
        """
        :param total: the size that a finished file has to have. A partial one
            is written to while it is read
        :raise FileNotFoundError: there is a file of another size, so it is
            not the one that was downloaded
        :raise OSError: somebody keeps on writing to a finished file
        """
        for _ in range(READ_TRIES):
            data, before, after = self._ops.read_at(path, offset, size)
            if total is None:
                return StoredBytes(data)

            if before[0] != total:
                raise FileNotFoundError(
                    errno.ENOENT, f"the finished file is gone, {path} is one of {before[0]} bytes and not of {total}"
                )

            if before == after:
                return StoredBytes(data, after)

        raise OSError(errno.EBUSY, f"{path} is being written to")

    # Finishing

    async def finalise(
        self,
        transfer: TransferSnapshot,
        size: int,
        target: Path | None,
        on_exists: OnExists,
        log: FinalisationLog,
    ) -> Path | None:
        if target is None:
            raise ValueError("files need a target")

        if transfer.incomplete_path is None:
            raise FileNotFoundError(errno.ENOENT, "there is no partial file")

        writer = self._writers.get(transfer.id)
        if writer is not None:
            await writer.close()

        target = self._free_to_use(target)
        return await self._finaliser.finalise(transfer.id, transfer.incomplete_path, size, target, on_exists, log)

    def _free_to_use(self, target: Path) -> Path:
        """A finished file does not get a name that marks a partial one: that
        would be removed with the partial files
        """
        return target.with_name(f'_{target.name}') if self._reserved.match(target.name) else target

    async def recover(self, transfer: TransferSnapshot, size: int | None, log: FinalisationLog) -> Recovery:
        return await self._finaliser.recover(transfer.id, transfer.incomplete_path, size, log)

    async def undo_finalise(self, transfer: TransferSnapshot, log: FinalisationLog) -> bool:
        return await self._finaliser.undo(transfer.id, transfer.incomplete_path, log)

    async def adopt_existing(self, transfer: TransferSnapshot, size: int, target: Path, log: FinalisationLog) -> bool:
        # Taken before the commit, which drops what is stored
        record = None if log.data is None else _record_or_none(log.data)
        others = self._unsettled_others(transfer)
        try:
            while True:
                found = await self._io(self._find_existing, transfer, record, others, self._free_to_use(target), size)
                # Whoever has put a file there has told so before
                unsettled = self._unsettled_others(transfer)
                if found is None or unsettled == others:
                    break

                others = unsettled

        except OSError:
            # Not a reason to do without the file: it is received like any other
            path = on_one_line(transfer.remote_path)
            logger.warning(
                "failed to look up existing file for %s from %s",
                path,
                transfer.username,
                exc_info=True,
                extra={'username': transfer.username},
            )
            return False

        if found is None:
            return False

        return await run_to_completion(self._adopt(transfer, record, *found, log))

    def _unsettled_others(self, transfer: TransferSnapshot) -> list[str]:
        return [data for transfer_id, data in self.unsettled() if transfer_id != transfer.id]

    async def _adopt(
        self,
        transfer: TransferSnapshot,
        record: FinalisationRecord | None,
        found: Path,
        version: list[int],
        log: FinalisationLog,
    ) -> bool:
        """
        :return: whether the file was still there. One that a download began
            and threw away during the search is gone, and nothing tells of it
            any more. One that is there now is nobody's who can remove it: a
            download is settled only after its file was removed
        """
        async with self._turns.take(transfer.id):
            if not await self._io(self._is_there, found, version):
                return False

            await log.commit(found, version)
            await self._io(self._remove_unused, transfer, record)
            return True

    def _is_there(self, path: Path, version: list[int]) -> bool:
        try:
            return self._ops.stamp(path) == version

        except OSError:
            logger.warning("failed to access %s", path, exc_info=True)
            return False

    def _find_existing(
        self,
        transfer: TransferSnapshot,
        record: FinalisationRecord | None,
        others: Collection[str],
        target: Path,
        size: int,
    ) -> tuple[Path, list[int]] | None:
        """A file that stays when what the download has is removed, and its
        version

        :param others: what is stored for other downloads that are not
            settled. The file that one of them may have put in its place is
            removed when that download is thrown away
        """
        paths = [transfer.incomplete_path]
        own: list[list[int] | None] = []
        if record is not None:
            paths.append(Path(record.staging) if record.staging is not None else None)
            own.append(record.target_identity)

        for other in filter(None, map(_record_or_none, others)):
            if other.phase in (Phase.TARGET_RESERVED, Phase.MOVED) and other.target is not None:
                paths.append(Path(other.target))

        own.extend(self._ops.identity(path) for path in paths if path is not None)
        found = existing_file(self._ops, target, size, [identity for identity in own if identity is not None])
        version = None if found is None else self._ops.stamp(found)
        return None if found is None or version is None or version[0] != size else (found, version)

    def _remove_unused(self, transfer: TransferSnapshot, record: FinalisationRecord | None) -> None:
        """What an earlier try received and made is not needed any more"""
        if record is not None:
            self._finaliser.discard_unused(record)

        self._remove_partial(transfer)

    async def cleanup(
        self,
        live: Set[TransferId],
        directories: Collection[Path],
        target_directories: Collection[Path] = (),
    ) -> None:
        partial_folders = set(directories)
        try:
            partial_folders.add(self.incomplete_directory())
        except OSError:
            pass

        await self._io(self._cleanup, live, sorted(partial_folders), sorted(set(target_directories) - partial_folders))

    def _cleanup(self, live: Set[TransferId], partial_folders: list[Path], target_folders: list[Path]) -> None:
        """Delete what this installation left of downloads that are over

        Files that start with another installation's id are not ours, they
        are only counted. The folders of finished downloads are searched for
        the copies of this installation only, as any other name there may be
        somebody's own file
        """
        foreign = 0
        for folders, patterns in (
            (partial_folders, (self._partial, self._staging)),
            (target_folders, (self._staging,)),
        ):
            for folder in folders:
                try:
                    entries = list(os.scandir(folder))
                except OSError:
                    continue

                for entry in entries:
                    match = next((m for pattern in patterns if (m := pattern.match(entry.name))), None)
                    if match is not None:
                        if TransferId(int(match.group(1))) not in live:
                            self._remove_leftover(entry)

                    elif patterns[0] is self._partial and self._foreign.match(entry.name):
                        foreign += 1

        if foreign:
            logger.info("ignored %d incomplete files that belong to another installation", foreign)

    def _remove_leftover(self, entry: os.DirEntry[str]) -> None:
        try:
            if entry.is_file(follow_symlinks=False):
                logger.info("removing leftover file %s", entry.path)
                self._remove(Path(entry.path))

        except OSError as exc:
            # The next start tries again
            logger.warning("failed to remove %s : %s", entry.path, exc)


def partial_name(install_id: str, transfer_id: int, remote_path: str, *, portable: bool) -> str:
    """The name of the partial file of a download"""
    prefix = f"{install_id}-{transfer_id}-"
    parts = split_remote_path(remote_path)
    return prefix + sanitize_path_component(
        parts[-1] if parts else '', portable=portable, reserve=len(prefix.encode('utf-8'))
    )


def _record_or_none(data: str) -> FinalisationRecord | None:
    try:
        return FinalisationRecord.loads(data)
    except ValueError:
        return None
