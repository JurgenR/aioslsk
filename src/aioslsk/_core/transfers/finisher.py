"""What the library does around the storage when a download ends: finalising
it under the lock of the transfer, throwing its data away, and looking at
what a crash left

The lock of a transfer is what settles who is first. An abort that takes it
before a finalisation starts wins, and the finalisation then finds the
transfer aborted and does nothing. A finalisation that holds it first
completes the transfer, and the abort that waits finds it complete
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import errno
import logging
from pathlib import Path

from ..._model.config import DownloadConfig
from ..._model.enums import TransferDirection, TransferFailure, TransferState
from ..._model.errors import StoreError, UnsafeDownloadPathError
from ..._model.storage import DownloadStorage, RecoveryKind
from ..._model.transfers import FailureInfo
from ..._util.config_view import ConfigView
from .destination import DestinationPlanner, PlannedDestination
from .record import TransferRecord
from .service import StaleTransferError, TransferService

__all__ = ['StorageFinisher']

logger = logging.getLogger(__name__)

FINALISABLE: frozenset[TransferState] = frozenset(
    {TransferState.QUEUED, TransferState.CONNECTING, TransferState.TRANSFERRING}
)
"""The states in which all bytes are in and the download can be completed"""
RECOVERABLE: frozenset[TransferState] = frozenset({TransferState.QUEUED, TransferState.PAUSED, TransferState.FAILED})


class _Log:
    """The finalisation log of one transfer"""

    def __init__(self, service: TransferService, record: TransferRecord, *, recovering: bool = False) -> None:
        self._service: TransferService = service
        self._record: TransferRecord = record
        self._recovering: bool = recovering
        self.committed: bool = False

    @property
    def data(self) -> str | None:
        return self._record.finalisation

    async def store(self, data: str | None) -> None:
        await self._service.store_finalisation(self._record, data)

    async def commit(self, local_path: Path | None) -> None:
        try:
            await self._service.complete_download(self._record, local_path, recovering=self._recovering)

        except StoreError as exc:
            # The file is in its place and the row is not committed: to the
            # attempt that is a local failure, and a retry finds the file
            raise OSError(errno.EIO, f"the completion could not be stored : {exc}") from exc

        self.committed = True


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
    ) -> None:
        self._service: TransferService = service
        self._storage: DownloadStorage = storage
        self._planner: DestinationPlanner = planner
        self._config: ConfigView[DownloadConfig] = config

    # Completing

    async def complete(self, record: TransferRecord) -> None:
        """Put the file in its place and move the transfer to ``COMPLETE``,
        or do nothing when the transfer was aborted or paused first

        :raise OSError: the file cannot be put in its place
        """
        async with self._service.lock(record):
            await self._complete_locked(record)

    async def _complete_locked(
        self, record: TransferRecord, *, recovering: bool = False, resuming: bool = False
    ) -> None:
        # What a paused or failed transfer was doing when it was cut short is
        # finished when the caller asks for the transfer to go on, not before
        if record.removed or record.state not in (RECOVERABLE if resuming else FINALISABLE):
            return

        size = record.partial_size
        if size is None:
            raise OSError(errno.EINVAL, f"transfer {record.id} has no partial data")

        target: Path | None = None
        if getattr(self._storage, 'needs_target', True):
            plan = PlannedDestination(record.layout_dir or '', record.directory_override, record.filename_override)
            try:
                target = self._planner.target(plan, record.remote_path)
            except UnsafeDownloadPathError as exc:
                raise OSError(errno.EPERM, str(exc)) from exc

        log = _Log(self._service, record, recovering=recovering)
        await self._storage.finalise(self._service.snapshot(record), size, target, self._config().on_exists, log)
        if not log.committed:
            raise RuntimeError(f"the storage finalised transfer {record.id} without committing it")

    # Throwing away

    async def discard(self, record: TransferRecord) -> None:
        """Delete the partial data of a transfer that is over"""
        async with self._service.lock(record):
            await self._discard_locked(record)

    async def _discard_locked(self, record: TransferRecord) -> None:
        await self._storage.discard(self._service.snapshot(record), _Log(self._service, record))
        try:
            self._service.forget_partial(record)
        except StaleTransferError:
            pass

    async def abort(self, record: TransferRecord, stop: Callable[[TransferRecord], Awaitable[None]]) -> None:
        """Abort a download and delete its partial data

        :param stop: ends the attempt of the transfer and waits for it
        :raise InvalidTransition: the download is complete, the file is the
            user's and stays
        """
        async with self._service.lock(record):
            first = record.state is not TransferState.ABORTED
            if first:
                self._service.move(record, TransferState.ABORTED)

            await stop(record)
            await self._finish_discard_locked(record, force=first)

    async def _finish_discard_locked(self, record: TransferRecord, *, force: bool) -> None:
        """Delete the partial data of an aborted transfer. When the transfer
        was aborted before, an abort that was cut short or failed may have
        left data: it keeps what it knows of the data until the data is gone
        """
        knows = record.incomplete_path is not None or record.partial_size is not None or record.finalisation is not None
        if force or knows:
            await self._discard_locked(record)

    async def remove(self, record: TransferRecord, stop: Callable[[TransferRecord], Awaitable[None]]) -> None:
        """Forget a transfer. A download that is not over is aborted first and
        its partial data deleted, a completed file is kept

        :param stop: ends the attempt of the transfer and waits for it
        """
        async with self._service.lock(record):
            if record.state is not TransferState.COMPLETE:
                first = record.state is not TransferState.ABORTED
                if first:
                    self._service.move(record, TransferState.ABORTED)

                await stop(record)
                # The transfer is not forgotten before its data is gone
                await self._finish_discard_locked(record, force=first)

            self._service.remove(record)

    # After a crash

    async def recover(self) -> None:
        """Look at the downloads that a crash left half way and settle them,
        before anything is scheduled
        """
        for record in self._service:
            if record.direction is not TransferDirection.DOWNLOAD or record.state not in RECOVERABLE:
                continue

            wants_a_look = record.finalisation is not None or (
                record.state is TransferState.QUEUED and record.incomplete_path is not None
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

        log = _Log(self._service, record, recovering=True)
        verdict = await self._storage.recover(self._service.snapshot(record), record.partial_size, log)
        kind = verdict.kind

        if kind is RecoveryKind.COMPLETE:
            # The file is there: a paused or a failed transfer catches up
            await self._service.complete_download(record, verdict.local_path, recovering=True)

        elif kind is RecoveryKind.FINALISE:
            try:
                await self._complete_locked(record, recovering=True, resuming=resuming)
                kind = RecoveryKind.COMPLETE if record.state is TransferState.COMPLETE else RecoveryKind.NOTHING

            except OSError as exc:
                await self._fail(record, f"finalisation interrupted : {exc}")
                kind = RecoveryKind.FAILED

        elif kind is RecoveryKind.FAILED:
            await self._fail(record, verdict.message)

        return kind

    async def _fail(self, record: TransferRecord, message: str) -> None:
        logger.warning("transfer %d : %s", record.id, message)
        record.finalisation = None
        if record.state is not TransferState.FAILED:
            self._service.move(record, TransferState.FAILED, FailureInfo(TransferFailure.LOCAL_IO_ERROR, None, message))

        await self._service.store_finalisation(record, None)

    async def cleanup(self) -> None:
        """Delete what the downloads that are over left behind"""
        live = {
            record.id
            for record in self._service
            if record.direction is TransferDirection.DOWNLOAD
            and record.state not in (TransferState.COMPLETE, TransferState.ABORTED)
        }
        directories = {
            record.incomplete_path.parent
            for record in self._service
            if record.direction is TransferDirection.DOWNLOAD and record.incomplete_path is not None
        }
        targets = {
            record.local_path.parent
            for record in self._service
            if record.direction is TransferDirection.DOWNLOAD
            and record.state is TransferState.COMPLETE
            and record.local_path is not None
        }
        await self._storage.cleanup(live, directories, targets)
