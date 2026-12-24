"""The shares and transfers of version 1 in the database of this version

Everything of version 1 is read before the database is touched, so a file that
cannot be read changes nothing. Then every transfer and every share is added
that is not there yet

A download that was not finished has its bytes under its final name. Others
would see that as a file that is whole when the directory is shared, so it is
moved to where the unfinished downloads are. The row is stored before that and
has the old place, so when the import stops in between nothing is lost
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
import errno
import math
import os
from pathlib import Path
import stat

from .._core.remote_files import audio_attributes
from .._core.shares.layout import SEPARATOR, remote_name
from .._core.shares.metadata import EXTRACTOR_VERSION, encode_attributes
from .._core.shares.walk import is_hidden, mount_of, scanned_file
from .._core.storage.filesystem import partial_name
from .._core.transfers.retry import failure_for_reason
from .._model.config import Config, incomplete_directory
from .._model.enums import TransferDirection, TransferFailure, TransferState
from .._model.errors import StoreError
from .._model.paths import StrPath, to_path
from .._store.db import Database
from .._store.shares_index import FileAttributes, ScannedFile, SharesIndex
from .._store.transfer_store import StoredTransfer, TransferStore
from .._util.clock import Clock, SystemClock
from .._util.config_view import ConfigView
from .._util.fileops import FileOps
from ..protocol.primitives import AttributeKey
from ._caches import V1Direction, V1File, V1Share, V1State, V1Transfer, read_shares, read_transfers

__all__ = ['ImportReport', 'import_v1_data']

ALIAS_PREFIX: str = '@@'
"""What version 1 put before an alias, others have it in their queues"""
CHUNK: int = 500
"""Files, or transfers, that are stored in one go"""
SAME_MOMENT: float = 1e-6
"""Version 1 kept seconds, which have less digits than what the disk tells"""

OVER: dict[V1State, TransferState] = {
    V1State.COMPLETE: TransferState.COMPLETE,
    V1State.FAILED: TransferState.FAILED,
    V1State.ABORTED: TransferState.ABORTED,
}
WAITING: dict[V1State, TransferState] = {
    V1State.VIRGIN: TransferState.QUEUED,
    V1State.QUEUED: TransferState.QUEUED,
    V1State.INITIALIZING: TransferState.QUEUED,
    V1State.INCOMPLETE: TransferState.QUEUED,
    V1State.DOWNLOADING: TransferState.QUEUED,
    V1State.UPLOADING: TransferState.QUEUED,
    V1State.PAUSED: TransferState.PAUSED,
}
READ_WELL: frozenset[int] = frozenset(
    {AttributeKey.VBR.value, AttributeKey.SAMPLE_RATE.value, AttributeKey.BIT_DEPTH.value}
)
"""Attributes with one of these are the same as this version reads. The others
can be of a version 1 that did not read them right, which the file does not tell
"""


@dataclass(frozen=True, slots=True)
class ImportReport:
    """What :func:`import_v1_data` did"""

    shares: int
    files: int
    attributes: int
    """The files whose attributes do not have to be read again"""
    transfers: int
    resumed: int
    """The downloads that go on with the part of the file that they had"""
    skipped: tuple[str, ...]
    """What was not taken over, or only in part, and why"""


class _Import:
    def __init__(self, database: Database, config: Config, clock: Clock, ops: FileOps, skipped: list[str]) -> None:
        self.index: SharesIndex = SharesIndex(database)
        self.store: TransferStore = TransferStore(database)
        self._install_id: str = database.install_id
        self._config: Config = config
        self._clock: Clock = clock
        self._ops: FileOps = ops
        self._skipped: list[str] = skipped
        self._shares: int = 0
        self._files: int = 0
        self._attributes: int = 0
        self._transfers: int = 0
        self._resumed: int = 0

    def report(self) -> ImportReport:
        return ImportReport(
            self._shares, self._files, self._attributes, self._transfers, self._resumed, tuple(self._skipped)
        )

    # The transfers

    async def add_transfers(self, transfers: Sequence[V1Transfer]) -> None:
        there = {(row.direction, row.username, row.remote_path) for row in await self.store.load()}
        now = self._clock.time()
        rows: list[StoredTransfer] = []
        for transfer in transfers:
            row, problem = self._row(transfer, now)
            if row is not None and (row.direction, row.username, row.remote_path) in there:
                row, problem = None, "it is there already"

            if problem is not None:
                self._skipped.append(f"{_describe(transfer)} : {problem}")

            if row is not None:
                rows.append(row)

        # The order in the file means nothing, the one of the ids does
        rows.sort(key=lambda row: row.created_at)
        for start in range(0, len(rows), CHUNK):
            await self._insert(rows[start : start + CHUNK])

    async def _insert(self, rows: Sequence[StoredTransfer]) -> None:
        # What is asked together is committed together
        outcomes = await asyncio.gather(*map(self.store.insert, rows), return_exceptions=True)
        for row, outcome in zip(rows, outcomes, strict=True):
            if isinstance(outcome, ValueError):
                self._skipped.append(f"{row.direction.value} of {row.remote_path!r} : {outcome}")

            elif isinstance(outcome, BaseException):
                raise outcome

            else:
                self._transfers += 1
                if outcome.incomplete_path is not None:
                    await self._move_partial(outcome, Path(outcome.incomplete_path))

    def _row(self, transfer: V1Transfer, now: float) -> tuple[StoredTransfer | None, str | None]:
        """The row of a transfer, ``None`` when there cannot be one, and what is
        to be told about it
        """
        upload = transfer.direction is V1Direction.UPLOAD
        path = transfer.local_path if transfer.local_path is not None and transfer.local_path.is_absolute() else None
        row = StoredTransfer(
            0,
            TransferDirection.UPLOAD if upload else TransferDirection.DOWNLOAD,
            transfer.username,
            transfer.remote_path,
            now if transfer.started_at is None else transfer.started_at,
            size=transfer.size,
            started_at=transfer.started_at,
        )
        # Version 1 tried a download again that failed without a reason
        again = not upload and transfer.state is V1State.FAILED and transfer.fail_reason is None
        state = TransferState.QUEUED if again else WAITING.get(transfer.state)
        problem: str | None = None
        if state is not None:
            if upload and (path is None or transfer.size is None):
                return None, "it is not known which file it is"

            if not upload and path is not None:
                row, problem = self._with_partial(row, path)

            complete = row.state is TransferState.COMPLETE or _is_transferred(transfer)
            if row.incomplete_path is not None or not complete:
                return replace(row, state=state, local_path=str(path) if upload else None), problem

            state = TransferState.COMPLETE

        else:
            state = OVER.get(transfer.state)

        if state is None:
            return None, "it has no state"

        row = replace(
            row, state=state, finished_at=transfer.finished_at, local_path=None if path is None else str(path)
        )
        return _with_failure(row, transfer.fail_reason) if state is TransferState.FAILED else row, None

    def _with_partial(self, row: StoredTransfer, path: Path) -> tuple[StoredTransfer, str | None]:
        """Look at what there is of a download that was not finished"""
        try:
            found = self._ops.file_size(path)

        except OSError as exc:
            return row, f"it starts again, {path} cannot be read : {exc}"

        if found is None:
            return row, None

        if found == row.size:
            # It finished and that was not stored any more
            return replace(row, state=TransferState.COMPLETE), None

        if row.size is None or found > row.size:
            return row, f"it starts again, {path} does not belong to a file of {row.size} bytes and is left there"

        if incomplete_directory(self._config.transfers.download) is None:
            return row, f"it starts again, there is no directory for unfinished downloads and {path} is left there"

        return replace(row, incomplete_path=str(path), partial_size=row.size), None

    async def _move_partial(self, row: StoredTransfer, source: Path) -> None:
        downloads = self._config.transfers.download
        directory = incomplete_directory(downloads)
        assert directory is not None
        name = partial_name(self._install_id, row.id, row.remote_path, portable=downloads.portable_filenames)
        try:
            self._ops.makedirs(directory)
            self._ops.hide(directory)
            self._move(source, directory / name)

        except OSError as exc:
            self._skipped.append(f"download of {row.remote_path!r} : it starts again, {source} cannot be moved : {exc}")
            await self.store.write_through(replace(row, incomplete_path=None, partial_size=None))

        else:
            await self.store.write_through(replace(row, incomplete_path=str(directory / name)))
            self._resumed += 1

    def _move(self, source: Path, target: Path) -> None:
        try:
            self._ops.replace(source, target)

        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise

            # Another disk
            try:
                self._ops.copy(source, target)

            except OSError:
                with suppress(OSError):
                    self._ops.unlink(target)

                raise

            self._ops.unlink(source)

    # The shares

    async def add_shares(self, shares: Sequence[V1Share]) -> None:
        stored = await self.index.shares()
        there = {Path(share.path) for share in stored}
        names = {share.default_name.casefold() for share in stored if share.default_name is not None}
        configured = {Path(directory.path) for directory in self._config.shares.directories}
        with_attributes = await self._use_attributes()
        for share in shares:
            if share.path not in configured:
                self._skipped.append(f"share {share.path} : it is not in the configuration")
                continue

            if share.path in there:
                self._skipped.append(f"share {share.path} : it is there already")
                continue

            there.add(share.path)
            share_id = await self.index.add_share(str(share.path))
            self._shares += 1
            name = ALIAS_PREFIX + share.alias
            if not _is_name(share.alias) or name.casefold() in names:
                self._skipped.append(f"share {share.path} : it gets another name, {name!r} cannot be used")

            else:
                names.add(name.casefold())
                await self.index.set_default_names({share_id: name})

            if share.broken:
                self._skipped.append(f"share {share.path} : {share.broken} files are not stored as version 1 does")

            await self._add_files(share_id, share, with_attributes)

    async def _use_attributes(self) -> bool:
        version = await self.index.extractor_version()
        if version is None:
            await self.index.use_extractor(EXTRACTOR_VERSION)

        elif version != EXTRACTOR_VERSION:
            self._skipped.append("the attributes of all files : the application reads them in its own way")
            return False

        return True

    async def _add_files(self, share_id: int, share: V1Share, with_attributes: bool) -> None:
        if not share.path.is_dir():
            self._skipped.append(f"share {share.path} : its files, the directory cannot be read")
            return

        generation = await self.index.next_generation(share_id)
        assert generation is not None
        # Files of one folder together, as a scan finds them
        files = sorted(share.files, key=lambda file: (file.folder, file.name))
        found_any = False
        for start in range(0, len(files), CHUNK):
            found = list(self._look_at(share.path, files[start : start + CHUNK]))
            stored = await self.index.store_files(share_id, generation, [scanned for scanned, _ in found])
            assert stored is not None
            found_any = found_any or bool(found)
            self._files += stored.added
            # No file of a new share has attributes, so these are all of them
            # in the same order
            read = [
                FileAttributes(file_id, file.size, file.modified, attributes, file.local_folder, file.local_name)
                for file_id, (file, attributes) in zip(stored.to_read, found, strict=True)
                if attributes is not None
            ]
            if with_attributes and read:
                self._attributes += await self.index.store_attributes(share_id, generation, read) or 0

        if found_any:
            # An empty directory is not taken for the share when its disk is gone
            await self.index.set_mount(share_id, mount_of(share.path))

    def _look_at(self, directory: Path, files: Sequence[V1File]) -> Iterator[tuple[ScannedFile, bytes | None]]:
        """The files that are still there, with their attributes when they are
        known. Links are left to the scan, which looks at where they lead
        """
        for file in files:
            parts = Path(file.folder).parts
            path = directory.joinpath(*parts, file.name)
            if not _is_inside(file):
                self._skipped.append(f"file {str(path)!r} : it is not in the shared directory")
                continue

            try:
                info = os.lstat(path)

            except (OSError, ValueError):
                self._skipped.append(f"file {str(path)!r} : it is not there any more")
                continue

            if not stat.S_ISREG(info.st_mode):
                self._skipped.append(f"file {str(path)!r} : it is not a regular file, a scan looks at it")
                continue

            if is_hidden(info) and self._config.shares.exclude.hidden:
                continue

            same = math.isclose(info.st_mtime, file.modified, rel_tol=0, abs_tol=SAME_MOMENT)
            folder = SEPARATOR.join(map(remote_name, parts))
            yield scanned_file(parts, folder, file.name, info), _attributes(file) if same else None


def import_v1_data(
    config: Config,
    *,
    shares_cache: StrPath | None = None,
    transfers_cache: StrPath | None = None,
    force: bool = False,
) -> ImportReport:
    """Take over the shares and the transfers that version 1 stored

    The files of version 1 are only read. The files of downloads that are not
    finished are moved to the directory for those, and go on where they were.
    No client may be running with either version. This takes a while for many
    shared files, and it cannot be called in an event loop: use
    ``asyncio.to_thread()`` there

    Only shares that are in the configuration are taken over. They keep the
    names that others have in their queues, unless they have an alias

    :param config: the configuration that the client is going to use
    :param shares_cache: the file ``shares_index`` in the data directory of
        version 1
    :param transfers_cache: the file ``transfers`` in the same directory
    :param force: also when there are shares or transfers in the data
        directory. What is there stays as it is, only what is missing is added
    :raise ValueError: no file was given, one was not written by version 1 or
        cannot be read by this Python, or the configuration has no data
        directory
    :raise OSError: a file is not there, or cannot be read
    :raise DataDirLockedError: a client uses the data directory
    :raise StoreError: there are shares or transfers already and ``force`` is
        not set, or the database cannot be used
    """
    if shares_cache is None and transfers_cache is None:
        raise ValueError("there is nothing to import without shares_cache and transfers_cache")

    if config.data_dir is None:
        raise ValueError("the configuration has no data_dir, so nothing would be kept")

    try:
        asyncio.get_running_loop()

    except RuntimeError:
        pass

    else:
        raise RuntimeError("import_v1_data() cannot be called in an event loop, use asyncio.to_thread()")

    shares, skipped = ([], []) if shares_cache is None else read_shares(to_path(shares_cache))
    transfers, more = ([], []) if transfers_cache is None else read_transfers(to_path(transfers_cache))
    return asyncio.run(_import(config, shares, transfers, skipped + more, force=force))


async def _import(
    config: Config,
    shares: Sequence[V1Share],
    transfers: Sequence[V1Transfer],
    skipped: list[str],
    *,
    force: bool,
) -> ImportReport:
    # Nothing else runs in this loop, so the files are looked at in it
    data_dir = None if config.data_dir is None else Path(config.data_dir)
    database = Database(ConfigView.fixed(data_dir))
    await database.open()
    try:
        work = _Import(database, config, SystemClock(), FileOps(), skipped)
        await work.index.open()
        if not force and (await work.index.shares() or await work.store.load()):
            raise StoreError(f"there are shares or transfers in {data_dir} already, force=True adds what is missing")

        await work.add_transfers(transfers)
        await work.add_shares(shares)
        return work.report()

    finally:
        await database.close()


def _describe(transfer: V1Transfer) -> str:
    return f"{transfer.direction.name.lower()} of {transfer.remote_path!r}"


def _is_transferred(transfer: V1Transfer) -> bool:
    """Whether it was at the end of the file when version 1 stopped"""
    busy = transfer.state in (V1State.DOWNLOADING, V1State.UPLOADING)
    return busy and transfer.size is not None and transfer.transferred >= transfer.size


def _with_failure(row: StoredTransfer, reason: str | None) -> StoredTransfer:
    if reason is None:
        return replace(row, failure=TransferFailure.INTERRUPTED)

    failure = failure_for_reason(reason)
    if row.direction is TransferDirection.DOWNLOAD:
        return replace(row, failure=failure, failure_remote_reason=reason)

    # These are our own reasons
    if failure is TransferFailure.REMOTE_READ_ERROR:
        failure = TransferFailure.LOCAL_IO_ERROR

    return replace(row, failure=failure, failure_message=reason)


def _is_name(alias: str) -> bool:
    """Whether an alias can be a part of the paths that others see"""
    return bool(alias) and alias == remote_name(alias) and '/' not in alias and alias.isprintable()


def _is_inside(file: V1File) -> bool:
    folder = Path(file.folder)
    return not folder.anchor and '..' not in folder.parts and Path(file.name).name == file.name


def _attributes(file: V1File) -> bytes | None:
    """The attributes as this version stores them, ``None`` when they have to
    be read again
    """
    if file.attributes is None or READ_WELL.isdisjoint(file.attributes):
        return None

    # Nothing is known when it is 0, except of what is a choice
    known = {key: value for key, value in file.attributes.items() if value or key == AttributeKey.VBR.value}
    return encode_attributes(audio_attributes(known))
