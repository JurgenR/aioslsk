"""One try of a download: taking the offer of a peer and receiving the file"""

from __future__ import annotations

import errno
import logging
from typing import Protocol

from ...._model.enums import AttemptStep, TransferFailure
from ...._model.errors import PeerError, StoreError
from ...._model.storage import DownloadStorage, PartialWriter
from ...._transport.connection import FileConnection
from ...._transport.errors import ConnectionLost
from ...._util.clock import Clock
from ...._util.tasks import run_to_completion
from ....protocol import messages as m
from ..attempts import REASON_CANCELLED, REASON_COMPLETE, AttemptOutcome, AttemptRunner, TransferAttempt
from ..record import TransferRecord
from ..service import TransferService

__all__ = ['DownloadReceiver']

logger = logging.getLogger(__name__)

FILE_CONNECTION_TIMEOUT: float = 60.0
"""Seconds that the peer has to open the connection that carries the file"""


class DownloadHooks(Protocol):
    async def complete_existing(self, attempt: TransferAttempt) -> bool:
        """The peer announced the size of the file: move the transfer to
        ``COMPLETE`` when that file is there already and is not to be received
        again

        :return: whether it is, nothing is to be received then
        :raise StaleTransferError: the attempt has ended
        :raise OSError: the completion could not be stored
        """

    async def finalise(self, record: TransferRecord) -> None:
        """Move the partial data to its name and move the transfer to
        ``COMPLETE``, or leave both alone when the transfer was aborted first

        :raise OSError: the file cannot be put in its place
        """


class DownloadReceiver:
    """Receives files from peers"""

    def __init__(self, service: TransferService, storage: DownloadStorage, hooks: DownloadHooks, clock: Clock) -> None:
        self._service = service
        self._storage = storage
        self._hooks = hooks
        self._clock = clock

    async def receive(self, attempt: TransferAttempt, runner: AttemptRunner) -> AttemptOutcome:
        record = attempt.transfer
        size = attempt.size
        assert attempt.peer_connection is not None

        try:
            runner.require_current(attempt)
            self._service.set_size(record, size)

        except ValueError as exc:
            await self._refuse(attempt, REASON_CANCELLED)
            return AttemptOutcome.failed(TransferFailure.REMOTE_REJECTED, str(exc))

        try:
            if await self._hooks.complete_existing(attempt):
                await self._refuse(attempt, REASON_COMPLETE)
                return AttemptOutcome.completed()

        except OSError as exc:
            await self._refuse(attempt, REASON_CANCELLED)
            return _local_failure(exc, progressed=False)

        # Reply: the peer opens the connection when it has this
        try:
            await attempt.peer_connection.send(m.PeerTransferReply.Request(ticket=attempt.ticket, allowed=True))

        except (ConnectionLost, PeerError) as exc:
            return AttemptOutcome.failed(TransferFailure.CONNECTION_FAILED, f"the reply could not be sent : {exc}")

        file = await self._await_connection(attempt, runner)
        if file is None:
            return AttemptOutcome.failed(
                TransferFailure.CONNECTION_FAILED, f"no file connection within {FILE_CONNECTION_TIMEOUT:g} s"
            )

        return await self._receive(attempt, runner, file)

    async def _refuse(self, attempt: TransferAttempt, reason: str) -> None:
        assert attempt.peer_connection is not None
        try:
            await attempt.peer_connection.send(
                m.PeerTransferReply.Request(ticket=attempt.ticket, allowed=False, reason=reason)
            )

        except (ConnectionLost, PeerError):
            logger.debug("%s : failed to send refusal (ticket=%d)", attempt.transfer, attempt.ticket)

    async def _await_connection(self, attempt: TransferAttempt, runner: AttemptRunner) -> FileConnection | None:
        if not attempt.file_connection.done():
            runner.step(attempt, AttemptStep.AWAITING_CONNECTION)

        try:
            async with self._clock.timeout(FILE_CONNECTION_TIMEOUT):
                return await attempt.file_connection

        except TimeoutError:
            return None

    async def _receive(self, attempt: TransferAttempt, runner: AttemptRunner, file: FileConnection) -> AttemptOutcome:
        record = attempt.transfer
        size = attempt.size
        runner.step(attempt, AttemptStep.EXCHANGING_OFFSET)

        try:
            writer = await self._open(record, size)

        except OSError as exc:
            return _local_failure(exc, progressed=False)

        outcome: AttemptOutcome | None = None
        refused: OSError | None = None
        try:
            outcome = await self._receive_into(attempt, runner, file, writer)

        finally:
            refused = await run_to_completion(self._close_partial(record, writer))

        if refused is not None:
            return _local_failure(refused, progressed=False)

        if outcome is not None:
            return outcome

        try:
            await self._hooks.finalise(record)

        except OSError as exc:
            return _local_failure(exc, progressed=attempt.moved > 0)

        return AttemptOutcome.completed()

    async def _receive_into(
        self, attempt: TransferAttempt, runner: AttemptRunner, file: FileConnection, writer: PartialWriter
    ) -> AttemptOutcome | None:
        """Receive what is missing

        :return: why it is not all there, ``None`` when it is
        """
        record = attempt.transfer
        try:
            # The identity of the partial data is on disk before a byte is
            # written to it
            runner.require_current(attempt)
            self._service.set_partial(record, writer.incomplete_path, attempt.size, writer.offset)
            await self._service.save_durable(record)

            try:
                await file.send_offset(writer.offset)

            except ConnectionLost as exc:
                return AttemptOutcome.failed(TransferFailure.CONNECTION_FAILED, f"the offset was not sent : {exc}")

            runner.transferring(attempt)
            try:
                await file.receive_into(
                    writer, attempt.size - writer.offset, lambda count: runner.moved(attempt, count)
                )
                await writer.flush()

            except ConnectionLost as exc:
                return AttemptOutcome.failed(TransferFailure.INTERRUPTED, str(exc), progressed=attempt.moved > 0)

        except OSError as exc:
            return _local_failure(exc, progressed=attempt.moved > 0)

        return None

    async def _close_partial(self, record: TransferRecord, writer: PartialWriter) -> OSError | None:
        """Close the partial data

        :return: why what was written may not be there. The transfer has what
            was there before then, or nothing when the storage could not take
            back what was written
        """
        refused = await _close(record, writer)
        if refused is None:
            return None

        partial_size = record.data.partial_size
        if partial_size is None or record.removed:
            return refused

        try:
            stored: int | None = await self._storage.stored_size(self._service.snapshot(record))

        except OSError:
            stored = None

        if record.removed:
            return refused

        if stored is not None and stored <= writer.offset:
            self._service.set_partial(record, record.data.incomplete_path, partial_size, stored)
            return refused

        logger.warning("%s : partial data is unreliable, restarting from the beginning", record)
        try:
            await self._service.distrust_partial(record)

        except StoreError:
            logger.exception("%s : failed to store that partial data is unreliable", record)

        return refused

    async def _open(self, record: TransferRecord, size: int) -> PartialWriter:
        """Open the partial data, allowing it to continue only when the stored
        identity says that it is the data of this transfer, of this size. What
        the storage really holds decides the offset
        """
        resume = record.data.partial_size == size
        writer = await self._storage.open_partial(self._service.snapshot(record), size, resume=resume)
        if writer.offset > size:
            # Longer than the file: whatever it is, it is not the start of it
            await _close(record, writer)
            writer = await self._storage.open_partial(self._service.snapshot(record), size, resume=False)

        return writer


async def _close(record: TransferRecord, writer: PartialWriter) -> OSError | None:
    try:
        await writer.close()

    except OSError as exc:
        logger.warning("%s : failed to close partial data : %s", record, exc)
        return exc

    return None


def _local_failure(exc: OSError, *, progressed: bool) -> AttemptOutcome:
    failure = TransferFailure.INSUFFICIENT_SPACE if exc.errno == errno.ENOSPC else TransferFailure.LOCAL_IO_ERROR
    return AttemptOutcome.failed(failure, str(exc), progressed=progressed)
