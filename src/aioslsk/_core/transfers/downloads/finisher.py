"""What the library does around the storage when a download ends: finalising
it, throwing its data away, and looking at what a crash left

Nothing here decides what state a transfer is in. The caller holds the lock
of the transfer for the whole of an operation, which settles who is first: an
abort that takes it before a finalisation starts wins, and the finalisation
then finds the transfer aborted and does nothing. A finalisation that holds it
first completes the transfer, and the abort that waits finds it complete. The
moves that an operation ends in are made by the download workflow, which the storage
reaches through the log
"""

from __future__ import annotations

import errno
from pathlib import Path
from typing import Protocol

from ...._model.config import DownloadConfig
from ...._model.enums import TransferDirection, TransferFailure, TransferState
from ...._model.errors import StoreError, UnsafeDownloadPathError
from ...._model.storage import DownloadStorage, RecoveryKind
from ...._model.transfers import FailureInfo
from ...._util.config_view import ConfigView
from ...._util.log import FieldLogger
from ...storage.filesystem import FileSystemDownloadStorage
from ..record import TransferRecord
from ..service import StaleTransferError, TransferService
from .destination import DestinationPlanner

__all__ = ['StorageFinisher']

logger = FieldLogger(__name__)

FINALISABLE: frozenset[TransferState] = frozenset(
    {TransferState.QUEUED, TransferState.CONNECTING, TransferState.TRANSFERRING}
)
"""The states in which all bytes are in and the download can be completed"""
RECOVERABLE: frozenset[TransferState] = frozenset({TransferState.QUEUED, TransferState.PAUSED, TransferState.FAILED})


class Decisions(Protocol):
    """What the finisher leaves to whoever decides about the transfers"""

    async def commit_locked(
        self, record: TransferRecord, local_path: Path | None, version: object, *, recovering: bool
    ) -> None:
        """The file is in its place: the transfer is complete, durably and
        only then in the live state. The caller of the commit holds the lock

        :raise StoreError: the row could not be committed
        """

    def fail_locked(self, record: TransferRecord, failure: FailureInfo) -> None:
        """What a recovery found cannot be finished: the transfer fails"""


class _Log:
    """The finalisation log of one transfer

    :param replacing: the file is not the one that was being received, and
        somebody can have read of that one
    """

    def __init__(
        self,
        service: TransferService,
        decisions: Decisions,
        record: TransferRecord,
        *,
        recovering: bool = False,
        replacing: bool = False,
    ) -> None:
        self._service: TransferService = service
        self._decisions: Decisions = decisions
        self._entry: TransferRecord = record
        self._recovering: bool = recovering
        self._replacing: bool = replacing
        self.committed: bool = False

    @property
    def data(self) -> str | None:
        return self._entry.data.finalisation

    async def store(self, data: str | None) -> None:
        await self._service.store_finalisation(self._entry, data)

    async def commit(self, local_path: Path | None, version: object = None) -> None:
        try:
            await self._decisions.commit_locked(self._entry, local_path, version, recovering=self._recovering)

        except StoreError as exc:
            # The file is in its place and the row is not committed: to the
            # attempt that is a local failure, and a retry finds the file
            raise OSError(errno.EIO, f"the completion could not be stored : {exc}") from exc

        self.committed = True
        if self._replacing:
            self._service.data_replaced(self._entry)


class StorageFinisher:
    """Completes downloads through a storage

    :param config: the download settings, read when they are used
    """

    def __init__(
        self,
        service: TransferService,
        storage: DownloadStorage,
        planner: DestinationPlanner,
        config: ConfigView[DownloadConfig],
        decisions: Decisions,
    ) -> None:
        self._decisions: Decisions = decisions
        self._service: TransferService = service
        self._storage: DownloadStorage = storage
        self._planner: DestinationPlanner = planner
        self._config: ConfigView[DownloadConfig] = config
        if isinstance(storage, FileSystemDownloadStorage):
            storage.unsettled = service.unsettled

    # Completing

    async def complete_locked(
        self, record: TransferRecord, *, recovering: bool = False, resuming: bool = False
    ) -> None:
        """Put the file in its place and complete the transfer, or do nothing
        when the transfer was aborted or paused first. The caller holds the lock

        :param resuming: also finalise a transfer that is paused or failed
        :raise OSError: the file cannot be put in its place
        """
        # What a paused or failed transfer was doing when it was cut short is
        # finished when the caller asks for the transfer to go on, not before
        if record.removed or record.state not in (RECOVERABLE if resuming else FINALISABLE):
            return

        size = record.data.partial_size
        if size is None:
            raise OSError(errno.EINVAL, f"transfer {record.id} has no partial data")

        target: Path | None = None
        if getattr(self._storage, 'needs_target', True):
            try:
                target = self._planner.target_of(record)

            except UnsafeDownloadPathError as exc:
                raise OSError(errno.EPERM, str(exc)) from exc

        log = _Log(self._service, self._decisions, record, recovering=recovering)
        try:
            await self._storage.finalise(self._service.snapshot(record), size, target, self._config().on_exists, log)

        except Exception:
            if not log.committed:
                raise

            # The file is in its place and the transfer is complete: what the
            # storage had left to do does not take that back, and a start of
            # the client cleans up after it
            logger.warning("%s : clean-up after completion failed", record, exc_info=True)
            return

        if not log.committed:
            raise RuntimeError(f"the storage finalised transfer {record.id} without committing it")

    async def adopt_existing_locked(self, record: TransferRecord, size: int) -> bool:
        """Complete a transfer with a file that is in its place already, when
        there is one of ``size`` bytes. The caller holds the lock

        :return: whether the transfer is complete now
        :raise OSError: the completion could not be stored
        """
        if not getattr(self._storage, 'needs_target', True):
            return False

        try:
            target = self._planner.target_of(record)

        except (OSError, UnsafeDownloadPathError) as exc:
            # Not a reason to do without the file: it is received like any other
            logger.warning("%s : failed to look up existing file", record, exc_info=exc)
            return False

        log = _Log(self._service, self._decisions, record, replacing=record.available > 0)
        try:
            return await self._storage.adopt_existing(self._service.snapshot(record), size, target, log)

        except Exception:
            if not log.committed:
                raise

            logger.warning("%s : clean-up after completion failed", record, exc_info=True)
            return True

    async def give_up_place_locked(self, record: TransferRecord) -> bool:
        """The file of a transfer that is not running is to go somewhere else.
        A finalisation that was cut short may have chosen a name, which it
        would go on with. The caller holds the lock

        :return: ``False`` when it is too late: the file is in its place and
            the transfer is complete
        :raise OSError: what the finalisation did could not be taken back, or
            not without losing data
        """
        if record.data.finalisation is None or record.state not in RECOVERABLE:
            return True

        log = _Log(self._service, self._decisions, record, recovering=True)
        try:
            return await self._storage.undo_finalise(self._service.snapshot(record), log)

        except Exception:
            if not log.committed:
                raise

            logger.warning("%s : clean-up after completion failed", record, exc_info=True)
            return False

    # Throwing away

    async def _discard_locked(self, record: TransferRecord) -> None:
        await self._storage.discard(self._service.snapshot(record), _Log(self._service, self._decisions, record))
        try:
            self._service.forget_partial(record)

        except StaleTransferError:
            pass

    async def discard_locked(self, record: TransferRecord, *, force: bool) -> None:
        """Delete the partial data of a transfer that is aborted or starts
        over, the caller holds the lock and has ended the attempt

        When the transfer was aborted before, an abort that was cut short or
        failed may have left data: the transfer keeps what it knows of the
        data until the data is gone

        :param force: also when nothing is known of any data
        """
        knows = (
            record.data.incomplete_path is not None
            or record.data.partial_size is not None
            or record.data.finalisation is not None
        )
        if force or knows:
            await self._discard_locked(record)

    # After a crash

    async def recover(self) -> None:
        """Look at the downloads that a crash left half way and settle them,
        before anything is scheduled
        """
        for record in self._service:
            if record.direction is not TransferDirection.DOWNLOAD or record.state not in RECOVERABLE:
                continue

            wants_a_look = record.data.finalisation is not None or (
                record.state is TransferState.QUEUED and record.data.incomplete_path is not None
            )
            if wants_a_look:
                async with self._service.lock(record):
                    await self._recover_locked(record)

    async def settle_locked(self, record: TransferRecord) -> RecoveryKind:
        """Settle a finalisation that was cut short of a transfer that is not
        running, as the start of the client does. The caller holds the lock

        :return: how it ended: ``COMPLETE`` (the file is in its place and the
            transfer is complete), ``FAILED`` (it is not clear what happened
            or the file could not be put in its place, the transfer is failed
            and nothing is deleted), ``NOTHING`` (more data is needed)
        """
        return await self._recover_locked(record, resuming=True)

    async def _recover_locked(self, record: TransferRecord, *, resuming: bool = False) -> RecoveryKind:
        if record.removed:
            return RecoveryKind.NOTHING

        log = _Log(self._service, self._decisions, record, recovering=True)
        try:
            verdict = await self._storage.recover(self._service.snapshot(record), record.data.partial_size, log)

        except OSError as exc:
            return await self._interrupted(record, exc, resuming)

        kind = verdict.kind

        if kind is RecoveryKind.COMPLETE:
            # The file is there: a paused or a failed transfer catches up
            if record.data.finalisation is None:
                await self._decisions.commit_locked(record, verdict.local_path, verdict.version, recovering=True)

            else:
                kind = await self._end_locked(record, resuming)

        elif kind is RecoveryKind.FINALISE:
            try:
                await self.complete_locked(record, recovering=True, resuming=resuming)
                kind = RecoveryKind.COMPLETE if record.state is TransferState.COMPLETE else RecoveryKind.NOTHING

            except OSError as exc:
                await self._fail(record, f"finalisation interrupted : {exc}", forget=False)
                kind = RecoveryKind.FAILED

        elif kind is RecoveryKind.FAILED:
            await self._fail(record, verdict.message)

        return kind

    async def _end_locked(self, record: TransferRecord, resuming: bool) -> RecoveryKind:
        """Let the storage complete a transfer whose file is in its place. It
        looks again, makes sure that the name is on disk and removes what is
        left of the download

        What it saw before does not count any more when that fails. Only what
        fails after the transfer was stored as complete does not matter
        """
        try:
            taken_back = await self.give_up_place_locked(record)

        except OSError as exc:
            return await self._interrupted(record, exc, resuming)

        return RecoveryKind.NOTHING if taken_back else RecoveryKind.COMPLETE

    async def _interrupted(self, record: TransferRecord, exc: OSError, resuming: bool) -> RecoveryKind:
        """The disk failed while the data was looked at, a later try goes on
        with it
        """
        if record.data.finalisation is None or not (resuming or record.state is TransferState.QUEUED):
            # Nothing is lost by leaving it as it is
            logger.warning("%s : failed to inspect partial data : %s", record, exc)
            return RecoveryKind.NOTHING

        await self._fail(record, f"finalisation interrupted : {exc}", forget=False)
        return RecoveryKind.FAILED

    async def _fail(self, record: TransferRecord, message: str, *, forget: bool = True) -> None:
        """
        :param forget: what the finalisation had done, so that the download
            starts anew. Not when the disk is what failed: a resume goes on
            with it
        """
        logger.debug("%s : finalisation failed : %s", record, message)
        if forget:
            record.data.finalisation = None

        self._decisions.fail_locked(record, FailureInfo(TransferFailure.LOCAL_IO_ERROR, None, message))
        await self._service.store_finalisation(record, record.data.finalisation)

    async def cleanup(self) -> None:
        """Delete what the downloads that are over left behind"""
        live = {
            record.id
            for record in self._service
            if record.direction is TransferDirection.DOWNLOAD
            and record.state not in (TransferState.COMPLETE, TransferState.ABORTED)
        }
        directories = {
            record.data.incomplete_path.parent
            for record in self._service
            if record.direction is TransferDirection.DOWNLOAD and record.data.incomplete_path is not None
        }
        targets = {
            record.data.local_path.parent
            for record in self._service
            if record.direction is TransferDirection.DOWNLOAD
            and record.state is TransferState.COMPLETE
            and record.data.local_path is not None
        }
        await self._storage.cleanup(live, directories, targets)
