"""One try of an upload: offering a file to a user and sending it

The file is opened before it is offered, and that is the file that is sent: what
is put on its place meanwhile does not matter. Its size is the one of then and
exactly that many bytes are sent. When the file itself changes, the try ends

A user who has a part of the file from an earlier try only tells how much. There
is no way to know that it is a part of the file as it is now
"""

from __future__ import annotations

import logging
import os
from typing import BinaryIO, Protocol

from ..._model.enums import AttemptStep, TransferFailure
from ..._model.errors import PeerError
from ..._model.hooks import Reject
from ..._transport.connection import FileConnection
from ..._transport.connector import PeerConnection
from ..._transport.errors import ConnectionLost
from ..._transport.requests import RequestRegistry
from ..._transport.types import PeerKind
from ..._util.clock import Clock
from ..._util.tasks import run_to_completion, run_uninterruptible
from ...protocol import messages as m
from ..shares.source import NotSharedError
from .attempts import REASON_QUEUED, REASON_READ_ERROR, AttemptOutcome, TransferAttempt
from .requester import PeerSender
from .retry import failure_for_reason
from .service import TransferService
from .upload_rules import UploadRules

__all__ = ['FileConnector', 'UploadSender']

logger = logging.getLogger(__name__)

OFFER: int = 1
"""``direction`` of a ``PeerTransferRequest``: we send the file"""
REPLY_TIMEOUT: float = 30.0
"""Seconds that the user has to answer that the file can come"""
CLOSE_TIMEOUT: float = 30.0
"""Seconds that the user has to close the connection when the file is sent"""
NOTICE_TIMEOUT: float = 5.0
"""Seconds to tell the user that the file cannot be read, before the connection
that carries it is closed
"""


class FileConnector(Protocol):
    async def connect(self, username: str, kind: PeerKind) -> PeerConnection: ...


class RunningAttempt(Protocol):
    """What a try asks of the runner, see :class:`.AttemptRunner`"""

    def own(self, attempt: TransferAttempt) -> None: ...
    def step(self, attempt: TransferAttempt, step: AttemptStep) -> None: ...
    def transferring(self, attempt: TransferAttempt) -> None: ...
    def moved(self, attempt: TransferAttempt, count: int) -> None: ...


class _Source:
    """A shared file that is being read, in threads"""

    def __init__(self, file: BinaryIO, info: os.stat_result) -> None:
        self._file: BinaryIO = file
        self._modified: int = info.st_mtime_ns
        self.size: int = info.st_size

    async def seek(self, offset: int) -> None:
        """
        :raise EOFError: the file is not the one that was offered any more
        """
        await run_uninterruptible(None, self._read, offset, 0)

    async def read(self, size: int, /) -> bytes:
        """
        :raise EOFError: the file is not the one that was offered any more
        """
        return await run_uninterruptible(None, self._read, None, size)

    def _read(self, offset: int | None, size: int) -> bytes:
        if offset is not None:
            self._file.seek(offset)

        data = self._file.read(size)
        # After reading, so what was read is from before a change
        info = os.fstat(self._file.fileno())
        if (info.st_size, info.st_mtime_ns) != (self.size, self._modified):
            raise EOFError("the file changed after it was offered")

        return data


class UploadSender:
    """Sends files to users"""

    def __init__(
        self,
        service: TransferService,
        rules: UploadRules,
        peers: PeerSender,
        connector: FileConnector,
        requests: RequestRegistry,
        clock: Clock,
    ) -> None:
        self._service: TransferService = service
        self._rules: UploadRules = rules
        self._peers: PeerSender = peers
        self._connector: FileConnector = connector
        self._requests: RequestRegistry = requests
        self._clock: Clock = clock

    async def send(self, attempt: TransferAttempt, runner: RunningAttempt) -> AttemptOutcome:
        record = attempt.transfer
        # It can have waited for hours since the user was allowed to have it
        request = self._rules.judge(record.username, record.remote_path)
        if isinstance(request, Reject):
            return AttemptOutcome.refused(request.reason)

        opening = self._rules.open(record.username, record.remote_path)
        try:
            file = await run_to_completion(opening, discard=lambda file: file.close())

        except (NotSharedError, FileNotFoundError) as exc:
            return AttemptOutcome.failed(TransferFailure.FILE_NOT_SHARED, str(exc))

        except OSError as exc:
            return AttemptOutcome.failed(TransferFailure.LOCAL_IO_ERROR, str(exc))

        try:
            info = os.fstat(file.fileno())
            source = _Source(file, info)
            runner.own(attempt)
            attempt.source = info
            attempt.size = source.size
            self._service.set_upload(record, request.local_path, source.size)
            return await self._offer_and_send(attempt, runner, source)

        finally:
            await run_to_completion(run_uninterruptible(None, file.close))

    async def _offer_and_send(
        self, attempt: TransferAttempt, runner: RunningAttempt, source: _Source
    ) -> AttemptOutcome:
        record = attempt.transfer
        refusal = await self._offer(attempt)
        if refusal is not None:
            return refusal

        try:
            runner.step(attempt, AttemptStep.AWAITING_CONNECTION)
            connection = await self._connector.connect(record.username, PeerKind.FILE)
            assert isinstance(connection, FileConnection)
            # The runner closes it, however this ends
            attempt.file_connection.set_result(connection)
            await connection.send_ticket(attempt.ticket)
            runner.step(attempt, AttemptStep.EXCHANGING_OFFSET)
            offset = await connection.read_offset()

        except (PeerError, ConnectionLost) as exc:
            return AttemptOutcome.failed(TransferFailure.CONNECTION_FAILED, f"no file connection : {exc}")

        if offset > attempt.size:
            return AttemptOutcome.failed(
                TransferFailure.REMOTE_REJECTED, f"the user has {offset} bytes of a file of {attempt.size}"
            )

        # The user took their time, this is the last moment before the contents
        try:
            await source.seek(offset)
            assert attempt.source is not None
            if not await self._rules.check(record.username, record.remote_path, attempt.source):
                return AttemptOutcome.failed(TransferFailure.INTERRUPTED, "the file was replaced after it was offered")

        except (NotSharedError, FileNotFoundError) as exc:
            return AttemptOutcome.failed(TransferFailure.FILE_NOT_SHARED, str(exc))

        except EOFError as exc:
            return AttemptOutcome.failed(TransferFailure.INTERRUPTED, str(exc))

        except OSError as exc:
            return AttemptOutcome.failed(TransferFailure.LOCAL_IO_ERROR, str(exc))

        request = self._rules.judge(record.username, record.remote_path)
        if isinstance(request, Reject):
            return AttemptOutcome.refused(request.reason)

        return await self._send_from(attempt, runner, connection, source, offset)

    async def _offer(self, attempt: TransferAttempt) -> AttemptOutcome | None:
        """Tell the user that the file can come, ``None`` when they want it"""
        record = attempt.transfer
        async with self._requests.expect(
            m.PeerTransferReply.Request, peer=record.username, key=attempt.ticket
        ) as expectation:
            try:
                await self._peers.send(
                    record.username,
                    m.PeerTransferRequest.Request(OFFER, attempt.ticket, record.remote_path, filesize=attempt.size),
                )
                reply = await expectation.wait(REPLY_TIMEOUT)

            except TimeoutError:
                return AttemptOutcome.failed(
                    TransferFailure.CONNECTION_FAILED, f"no answer to the offer within {REPLY_TIMEOUT:g} s"
                )

            except (PeerError, ConnectionLost) as exc:
                return AttemptOutcome.failed(TransferFailure.CONNECTION_FAILED, f"the offer was not sent : {exc}")

        if reply.allowed:
            return None

        reason = reply.reason or ''
        if reason == REASON_QUEUED:
            # The user still wants it, and is busy with something else now
            return AttemptOutcome.failed(
                TransferFailure.CONNECTION_FAILED, "the user is not ready for it", remote_reason=reason
            )

        return AttemptOutcome.failed(failure_for_reason(reason), f"the user refused : {reason}", remote_reason=reason)

    async def _send_from(
        self,
        attempt: TransferAttempt,
        runner: RunningAttempt,
        connection: FileConnection,
        source: _Source,
        offset: int,
    ) -> AttemptOutcome:
        runner.own(attempt)
        self._service.set_transferred(attempt.transfer, offset)
        runner.transferring(attempt)
        started = self._clock.monotonic()
        try:
            await connection.send_from(source, attempt.size - offset, lambda count: runner.moved(attempt, count))
            taken = self._clock.monotonic() - started
            await connection.finish_sending(CLOSE_TIMEOUT)

        except (ConnectionLost, EOFError) as exc:
            return AttemptOutcome.failed(TransferFailure.INTERRUPTED, str(exc), progressed=attempt.moved > 0)

        except OSError as exc:
            # Before the connection is closed: a user who only sees that the
            # file stops coming asks for it again
            told = await self._tell_unreadable(attempt)
            return AttemptOutcome.failed(
                TransferFailure.LOCAL_IO_ERROR, str(exc), progressed=attempt.moved > 0, told=told
            )

        if taken > 0:
            attempt.speed = attempt.moved / taken

        return AttemptOutcome.completed()

    async def _tell_unreadable(self, attempt: TransferAttempt) -> bool:
        """Tell the user that the file cannot be read

        :return: whether the message was sent
        """
        record = attempt.transfer
        message = m.PeerTransferQueueFailed.Request(filename=record.remote_path, reason=REASON_READ_ERROR)
        try:
            async with self._clock.timeout(NOTICE_TIMEOUT):
                await self._peers.send(record.username, message)

        except (PeerError, ConnectionLost, TimeoutError) as exc:
            logger.debug("%s : failed to notify the user : %r", record, exc)
            return False

        return True
