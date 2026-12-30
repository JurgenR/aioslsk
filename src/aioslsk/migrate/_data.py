"""The shares and transfers of version 1 in the database of this version

Everything of version 1 is read before the database is touched, so a file that
cannot be read changes nothing. Then every transfer and every share is added
that is not there yet

A download that was not finished has its bytes under its final name. Others
would see that as a file that is whole when the directory is shared, so it is
moved to where the unfinished downloads are. The import can be stopped at any
moment and done again: a share that was not finished is read again, and where
a part is moved to is noted before it is moved
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
import errno
from itertools import islice
import json
import math
import os
from pathlib import Path

from .._core.remote_files import audio_attributes
from .._core.shares.exclude import Exclusions
from .._core.shares.layout import SEPARATOR, login_name, plan_layout, remote_name
from .._core.shares.metadata import EXTRACTOR_VERSION, encode_attributes
from .._core.shares.scanner import ScanTarget, scan_target
from .._core.shares.walk import mount_of, walk
from .._core.storage.filesystem import partial_name
from .._core.transfers.reasons import failure_for_reason
from .._model.config import Config, incomplete_directory
from .._model.enums import TransferDirection, TransferFailure, TransferState
from .._model.errors import ShareError, StoreError
from .._model.paths import StrPath, to_path
from .._store.db import Database
from .._store.shares_index import FileAttributes, ScannedFile, SharesIndex
from .._store.transfer_store import StoredTransfer, TransferStore
from .._util.clock import Clock, SystemClock
from .._util.config_view import ConfigView
from .._util.fileops import FileOps
from .._util.tasks import run_to_completion
from ..protocol.primitives import AttributeKey
from ._caches import V1Direction, V1File, V1Share, V1State, V1Transfer, read_shares, read_transfers

__all__ = ['ImportReport', 'import_v1_data']

ALIAS_PREFIX: str = '@@'
"""What version 1 put before an alias, others have it in their queues"""
CHUNK: int = 500
"""Files, or transfers, that are stored in one go"""
MAX_TOLD: int = 1000
"""Files of a share that are named when they are not taken over"""
UNFINISHED: str = 'import'
"""Stored instead of the rules that a share was scanned with, until all of its
files are there
"""
MOVING: str = 'import_moving'
"""The note of the part that is being moved"""
NANOSECONDS: int = 10**9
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
class _Move:
    """A part that gets its new place

    :param size: the bytes that there are of it
    """

    transfer_id: int
    source: str
    target: str
    size: int

    def dumps(self) -> str:
        return json.dumps([self.transfer_id, self.source, self.target, self.size])

    @classmethod
    def loads(cls, text: str) -> _Move:
        return cls(*json.loads(text))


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
        self.database: Database = database
        self.index: SharesIndex = SharesIndex(database)
        self.store: TransferStore = TransferStore(database)
        self._install_id: str = database.install_id
        self._config: Config = config
        self._clock: Clock = clock
        self._ops: FileOps = ops
        self._skipped: list[str] = skipped
        self._claimed: dict[Path, tuple[int, int]] = {}
        """Which file on the disk a download has"""
        self._claims: dict[tuple[int, int], set[tuple[str, str]]] = {}
        """The downloads that have a file, by user and path"""
        self._settled: set[int] = set()
        """The rows of which the move was finished"""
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
        await self._settle_move()
        stored = await self.store.load()
        self._find_claims(transfers, stored)
        there = {(row.direction, row.username, row.remote_path): row for row in stored}
        now = self._clock.time()
        rows: list[StoredTransfer] = []
        for transfer in transfers:
            known = there.get((_direction(transfer), transfer.username, transfer.remote_path))
            if known is not None:
                row, problem = None, await self._go_on(known, transfer)

            else:
                row, problem = self._row(transfer, now)

            if problem is not None:
                self._skipped.append(f"{_describe(transfer)} : {problem}")

            if row is not None:
                rows.append(row)

        # The order in the file means nothing, the one of the ids does
        rows.sort(key=lambda row: row.created_at)
        for start in range(0, len(rows), CHUNK):
            await self._insert(rows[start : start + CHUNK])

        await self.database.set_note(MOVING, None)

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
                    await run_to_completion(self._move_partial(outcome, Path(outcome.incomplete_path)))

    def _row(self, transfer: V1Transfer, now: float) -> tuple[StoredTransfer | None, str | None]:
        """The row of a transfer, ``None`` when there cannot be one, and what is
        to be told about it
        """
        upload = transfer.direction is V1Direction.UPLOAD
        path = transfer.local_path if transfer.local_path is not None and transfer.local_path.is_absolute() else None
        row = StoredTransfer(
            0,
            _direction(transfer),
            transfer.username,
            transfer.remote_path,
            now if transfer.started_at is None else transfer.started_at,
            size=transfer.size,
            started_at=transfer.started_at,
        )
        state = WAITING.get(transfer.state, TransferState.QUEUED) if _is_waiting(transfer) else None
        problem: str | None = None
        if state is not None:
            if upload and (path is None or transfer.size is None):
                return None, "it is not known which file it is"

            if not upload and path is not None:
                row, problem = self._with_partial(row, path)

            # The file tells whether a download is whole, what was counted
            # does not
            if not (_is_transferred(transfer) if upload else row.state is TransferState.COMPLETE):
                return replace(row, state=state, local_path=str(path) if upload else None), problem

            state = TransferState.COMPLETE

        else:
            state = OVER.get(transfer.state)

        if state is None:
            return None, "it has no state"

        row = replace(
            row, state=state, finished_at=transfer.finished_at, local_path=None if path is None else str(path)
        )
        if state is TransferState.COMPLETE and row.size is not None:
            row = replace(row, bytes_transferred=row.size)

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

        if self._is_shared(path):
            return row, f"it starts again, {_shared(path)}"

        if incomplete_directory(self._config.transfers.download) is None:
            return row, f"it starts again, there is no directory for unfinished downloads and {path} is left there"

        return replace(row, incomplete_path=str(path), partial_size=row.size, bytes_transferred=found), None

    async def _go_on(self, row: StoredTransfer, transfer: V1Transfer) -> str | None:
        """Finish what an import that was stopped did not get to: a part that
        has its old place in the row

        :return: what is to be told about a transfer that is there already
        """
        there = "it is there already"
        source = transfer.local_path
        if row.id in self._settled:
            return None

        if source is None or row.incomplete_path is None or row.finalisation is not None:
            return there

        try:
            is_there = self._ops.file_size(source) is not None

        except OSError as exc:
            return f"{there}, {source} cannot be read : {exc}"

        if Path(row.incomplete_path) != source:
            # Not removed: only its name says that it is a copy
            return f"{there}, {source} can be an old copy of its part" if is_there else there

        if self._is_shared(source):
            await self._start_again(row, _shared(source))

        else:
            await run_to_completion(self._move_partial(row, source))

        return None

    def _partial_path(self, row: StoredTransfer) -> Path | None:
        downloads = self._config.transfers.download
        directory = incomplete_directory(downloads)
        if directory is None:
            return None

        return directory / partial_name(
            self._install_id, row.id, row.remote_path, portable=downloads.portable_filenames
        )

    def _find_claims(self, transfers: Sequence[V1Transfer], rows: Sequence[StoredTransfer]) -> None:
        """Find out which downloads have the same file on the disk

        Of the ones that are over only a file that is whole counts: the others
        can tell of a file that is gone, whose name was given out again
        """
        whole: list[tuple[Path, int | None, tuple[str, str]]] = []
        for transfer in transfers:
            path = transfer.local_path
            if transfer.direction is V1Direction.UPLOAD or path is None or not path.is_absolute():
                continue

            key = (transfer.username, transfer.remote_path)
            if _is_waiting(transfer):
                self._claim(path, key)
            elif transfer.state is V1State.COMPLETE:
                whole.append((path, transfer.size, key))

        for row in rows:
            key = (row.username, row.remote_path)
            if row.direction is TransferDirection.UPLOAD:
                continue

            if row.incomplete_path is not None:
                self._claim(Path(row.incomplete_path), key)
            elif row.state is TransferState.COMPLETE and row.local_path is not None:
                whole.append((Path(row.local_path), row.size, key))

        # Of these there can be many, and nearly all have another name
        names = {path.name.casefold() for path in self._claimed}
        for path, size, key in whole:
            if path.name.casefold() in names:
                with suppress(OSError):
                    if self._ops.file_size(path) == size:
                        self._claim(path, key)

    def _claim(self, path: Path, key: tuple[str, str]) -> None:
        with suppress(OSError):
            identity = self._ops.identity(path)
            if identity is not None:
                self._claimed[path] = (identity[0], identity[1])
                self._claims.setdefault(self._claimed[path], set()).add(key)

    def _is_shared(self, path: Path) -> bool:
        """Whether more than one download has this file"""
        identity = self._claimed.get(path)
        return identity is not None and len(self._claims[identity]) > 1

    async def _start_again(self, row: StoredTransfer, why: str) -> None:
        self._skipped.append(f"download of {row.remote_path!r} : it starts again, {why}")
        await self.store.write_through(replace(row, incomplete_path=None, partial_size=None, bytes_transferred=0))

    async def _settle_move(self) -> None:
        """Finish the move that an import was stopped in, by what was noted
        and not by the settings, which can be others now

        :raise OSError: the disk cannot be read, so nothing is decided
        """
        note = await self.database.note(MOVING)
        if note is None:
            return

        move = _Move.loads(note)
        row = next((row for row in await self.store.load() if row.id == move.transfer_id), None)
        if row is not None and row.incomplete_path == move.source:
            source, target = Path(move.source), Path(move.target)
            if self._ops.file_size(source) is not None:
                # What there is of a copy is made again, where the settings say
                with suppress(OSError):
                    self._ops.unlink(target)

            else:
                self._settled.add(row.id)
                await self._store_moved(row, move)

        await self.database.set_note(MOVING, None)

    async def _store_moved(self, row: StoredTransfer, move: _Move) -> bool:
        """Store the new place of a part, when that is where the part is

        :return: whether it goes on with it
        """
        size = self._ops.file_size(Path(move.target))
        if size != move.size:
            found = "it is gone" if size is None else f"{move.target} has {size} bytes of it and not {move.size}"
            await self._start_again(row, f"the part was in {move.source} and {found}")
            return False

        await self.store.write_through(replace(row, incomplete_path=move.target))
        self._resumed += 1
        return True

    async def _move_partial(self, row: StoredTransfer, source: Path) -> None:
        """Move the part and store its new place, which nobody may interrupt.
        What is going to happen is noted before, see :meth:`_settle_move`

        Without a directory to move it to the row keeps it where it is, so an
        import that is done again with one still moves it
        """
        target = self._partial_path(row)
        try:
            size = self._ops.file_size(source)
            if size is None:
                await self._start_again(row, f"{source} is gone")
                return

            if target is None:
                self._skipped.append(
                    f"download of {row.remote_path!r} : there is no directory for unfinished downloads, {source} "
                    "stays there until the import is done again with one"
                )
                return

            move = _Move(row.id, str(source), str(target), size)
            self._ops.makedirs(target.parent)
            self._ops.hide(target.parent)
            await self.database.set_note(MOVING, move.dumps())
            copied = self._move(source, target)

        except OSError as exc:
            await self._start_again(row, f"{source} cannot be moved : {exc}")
            return

        with suppress(OSError):
            self._ops.fsync_dir(target.parent)

        if await self._store_moved(row, move) and copied:
            try:
                self._ops.unlink(source)

            except OSError as exc:
                self._skipped.append(
                    f"download of {row.remote_path!r} : it goes on, but {source} cannot be removed : {exc}"
                )

    def _move(self, source: Path, target: Path) -> bool:
        """:return: whether it was copied, so that the source is still there"""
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

            return True

        return False

    # The shares

    async def add_shares(self, shares: Sequence[V1Share]) -> None:
        stored = {Path(share.path): share for share in await self.index.shares()}
        unfinished = {path: share.id for path, share in stored.items() if share.scanned_with == UNFINISHED}
        there = stored.keys() - unfinished.keys()
        names = {path: name for path in there if (name := stored[path].default_name) is not None}
        configured = {Path(directory.path): directory for directory in self._config.shares.directories}
        with_attributes = await self._use_attributes()
        # The name of one that is in another begins with the name of that one
        for share in sorted(shares, key=lambda share: len(share.path.parts)):
            directory = configured.get(share.path)
            if directory is None:
                self._skipped.append(f"share {share.path} : it is not in the configuration")
                continue

            if share.path in there:
                self._skipped.append(f"share {share.path} : it is there already")
                continue

            there.add(share.path)
            if share.path in unfinished:
                await self.index.remove_share(unfinished[share.path])

            # The client scans one that stays unfinished
            share_id = await self.index.add_share(str(share.path), UNFINISHED)
            self._shares += 1
            name = self._choose_name(share, names)
            if name is not None:
                names[share.path] = name
                await self.index.set_default_names({share_id: name})

            if share.broken:
                self._skipped.append(f"share {share.path} : {share.broken} files are not stored as version 1 does")

            target = scan_target(
                share_id, directory, configured, self._config.shares, self._config.transfers.download, self.index
            )
            if await self._add_files(target, share.files, with_attributes):
                await self.index.forget_rules(share_id)

    def _choose_name(self, share: V1Share, names: Mapping[Path, str]) -> str | None:
        """The name that others know a share by, ``None`` when it cannot have
        it any more
        """
        name = ALIAS_PREFIX + share.alias
        problem = f"share {share.path} : it gets another name, {name!r} cannot be used"
        if not _is_name(share.alias):
            self._skipped.append(problem)
            return None

        try:
            layout = plan_layout(self._config.shares.directories, {**names, share.path: name}, login_name())

        except ShareError as exc:
            self._skipped.append(f"{problem} : {exc}")
            return None

        root = next(root for root in layout if root.path == share.path)
        if root.name != name and root.directory.alias is None:
            if root.parent is None:
                self._skipped.append(problem)
                return None

            self._skipped.append(
                f"share {share.path} : others see it as {root.name!r} because it is in {root.parent}, "
                f"give it the alias {name!r} in the configuration to keep its name"
            )

        return name

    async def _use_attributes(self) -> bool:
        version = await self.index.extractor_version()
        if version is None:
            await self.index.use_extractor(EXTRACTOR_VERSION)

        elif version != EXTRACTOR_VERSION:
            self._skipped.append("the attributes of all files : the application reads them in its own way")
            return False

        return True

    async def _add_files(self, target: ScanTarget, files: Sequence[V1File], with_attributes: bool) -> bool:
        """Walk through the directory as a scan does, so that the same files
        are shared, and take the ones that version 1 had

        :return: whether all of the directory could be read
        """
        generation = await self.index.next_generation(target.share_id)
        assert generation is not None
        known = {(os.path.join(*Path(file.folder).parts, ''), file.name): file for file in files}
        exclusions = target.exclusions()
        issues: dict[Path, str] = {}
        found: list[tuple[ScannedFile, V1File]] = []
        found_any = False
        unread = 0
        try:
            for folder in walk(
                target.path,
                target.others,
                exclusions,
                follow_symlinks=target.follow_symlinks,
                stopped=lambda: False,
            ):
                issues.update((issue.path, issue.reason) for issue in folder.issues)
                unread += len(folder.unknown) + (not folder.readable)
                for scanned in folder.files:
                    file = known.pop(_place(scanned), None)
                    if file is None:
                        continue

                    found_any = True
                    found.append((scanned, file))
                    if len(found) >= CHUNK:
                        await self._store(target.share_id, generation, found, with_attributes)
                        found = []

        except OSError as exc:
            self._skipped.append(f"share {target.path} : its files, the directory cannot be read : {exc}")
            return False

        await self._store(target.share_id, generation, found, with_attributes)
        self._tell_left_out(target, exclusions, issues, known.values())
        if found_any:
            # An empty directory is not taken for the share when its disk is gone
            await self.index.set_mount(target.share_id, mount_of(target.path))

        if unread:
            self._skipped.append(
                f"share {target.path} : {unread} files or folders in it cannot be read, the client looks at the share "
                "again when it starts"
            )

        return unread == 0

    async def _store(
        self, share_id: int, generation: int, found: Sequence[tuple[ScannedFile, V1File]], with_attributes: bool
    ) -> None:
        stored = await self.index.store_files(share_id, generation, [scanned for scanned, _ in found])
        assert stored is not None
        self._files += stored.added
        # No file of a new share has attributes, so these are all of them in
        # the same order
        read = [
            FileAttributes(
                file_id, scanned.size, scanned.modified, attributes, scanned.local_folder, scanned.local_name
            )
            for file_id, (scanned, file) in zip(stored.to_read, found, strict=True)
            if math.isclose(scanned.modified / NANOSECONDS, file.modified, rel_tol=0, abs_tol=SAME_MOMENT)
            and (attributes := _attributes(file)) is not None
        ]
        if with_attributes and read:
            self._attributes += await self.index.store_attributes(share_id, generation, read) or 0

    def _tell_left_out(
        self, target: ScanTarget, exclusions: Exclusions, issues: Mapping[Path, str], files: Collection[V1File]
    ) -> None:
        for file in islice(files, MAX_TOLD):
            path = target.path.joinpath(file.folder, file.name)
            self._skipped.append(f"file {str(path)!r} : {_why_left_out(target, exclusions, issues, file)}")

        if len(files) > MAX_TOLD:
            self._skipped.append(f"share {target.path} : {len(files) - MAX_TOLD} more files that are not taken over")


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
        directory. What is there stays as it is, only what is missing is
        added. An import that was stopped goes on with this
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


def _direction(transfer: V1Transfer) -> TransferDirection:
    return TransferDirection.UPLOAD if transfer.direction is V1Direction.UPLOAD else TransferDirection.DOWNLOAD


def _is_waiting(transfer: V1Transfer) -> bool:
    """Whether it is not over. Version 1 tried a download again that failed
    without a reason
    """
    if transfer.state is V1State.FAILED:
        return transfer.direction is not V1Direction.UPLOAD and transfer.fail_reason is None

    return transfer.state in WAITING


def _shared(path: Path) -> str:
    return f"{path} is the file of another download as well and is left there"


def _is_transferred(transfer: V1Transfer) -> bool:
    """Whether an upload was at the end of the file when version 1 stopped"""
    return transfer.state is V1State.UPLOADING and transfer.size is not None and transfer.transferred >= transfer.size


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


def _place(file: ScannedFile) -> tuple[str, str]:
    """The folder and the name of a file on disk, inside its share"""
    folder = file.folder.replace(SEPARATOR, os.sep) if file.local_folder is None else file.local_folder
    return folder and os.path.join(folder, ''), file.name if file.local_name is None else file.local_name


def _why_left_out(target: ScanTarget, exclusions: Exclusions, issues: Mapping[Path, str], file: V1File) -> str:
    """Why a file of version 1 was not found by the walk"""
    if not _is_inside(file):
        return "it is not in the shared directory"

    parts = (*Path(file.folder).parts, file.name)
    for length in range(1, len(parts) + 1):
        place = target.path.joinpath(*parts[:length])
        if place in issues:
            return issues[place]

        if place in target.others:
            return f"it is in {place}, which is shared itself"

    if not os.path.lexists(target.path.joinpath(*parts)):
        return "it is not there any more"

    return exclusions.why(parts) or "a scan does not share it"


def _attributes(file: V1File) -> bytes | None:
    """The attributes as this version stores them, ``None`` when they have to
    be read again
    """
    if file.attributes is None or READ_WELL.isdisjoint(file.attributes):
        return None

    # Nothing is known when it is 0, except of what is a choice
    known = {key: value for key, value in file.attributes.items() if value or key == AttributeKey.VBR.value}
    return encode_attributes(audio_attributes(known))
