"""One try of an upload: offering a file to a user and sending it

The size is read again for every try and exactly that many bytes are sent: a
file that was changed since the last scan, or while it is being sent, does not
become a mix of two on the other side
"""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
from pathlib import Path
from typing import BinaryIO, Protocol

from ..._model.enums import AttemptStep, TransferFailure
from ..._model.errors import PeerError
from ..._transport.connection import FileConnection
from ..._transport.connector import PeerConnection
from ..._transport.errors import ConnectionLost
from ..._transport.requests import RequestRegistry
from ..._transport.types import PeerKind
from ..._util.clock import Clock
from ..._util.tasks import run_to_completion, run_uninterruptible
from ...protocol import messages as m
from .attempts import REASON_QUEUED, AttemptOutcome, TransferAttempt
from .requester import PeerSender
from .retry import failure_for_reason
from .service import TransferService

__all__ = ['FileConnector', 'UploadSender']

logger = logging.getLogger(__name__)

OFFER: int = 1
"""``direction`` of a ``PeerTransferRequest``: we send the file"""
REPLY_TIMEOUT: float = 30.0
"""Seconds that the user has to answer that the file can come"""
CLOSE_TIMEOUT: float = 30.0
"""Seconds that the user has to close the connection when the file is sent"""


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

    def __init__(self, file: BinaryIO) -> None:
        self._file: BinaryIO = file

    async def read(self, size: int, /) -> bytes:
        return await run_uninterruptible(None, self._file.read, size)

    async def close(self) -> None:
        await run_uninterruptible(None, self._file.close)


class UploadSender:
    """Sends files to users

    :param locate: where the file is that a user asked for, ``None`` when it
        is not shared with them any more
    """

    def __init__(
        self,
        service: TransferService,
        locate: Callable[[str, str], Path | None],
        peers: PeerSender,
        connector: FileConnector,
        requests: RequestRegistry,
        clock: Clock,
    ) -> None:
        self._service: TransferService = service
        self._locate: Callable[[str, str], Path | None] = locate
        self._peers: PeerSender = peers
        self._connector: FileConnector = connector
        self._requests: RequestRegistry = requests
        self._clock: Clock = clock

    async def send(self, attempt: TransferAttempt, runner: RunningAttempt) -> AttemptOutcome:
        record = attempt.transfer
        path = self._locate(record.username, record.remote_path)
        if path is None:
            return AttemptOutcome.failed(TransferFailure.FILE_NOT_SHARED, "the file is not shared with the user")

        try:
            attempt.size = await run_uninterruptible(None, os.path.getsize, path)

        except FileNotFoundError as exc:
            return AttemptOutcome.failed(TransferFailure.FILE_NOT_SHARED, str(exc))

        except OSError as exc:
            return AttemptOutcome.failed(TransferFailure.LOCAL_IO_ERROR, str(exc))

        runner.own(attempt)
        self._service.set_upload(record, path, attempt.size)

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

        try:
            source = _Source(await run_uninterruptible(None, _open, path, offset, attempt.size))

        except OSError as exc:
            return AttemptOutcome.failed(TransferFailure.LOCAL_IO_ERROR, str(exc))

        except EOFError as exc:
            return AttemptOutcome.failed(TransferFailure.INTERRUPTED, str(exc))

        try:
            return await self._send_from(attempt, runner, connection, source, offset)

        finally:
            await run_to_completion(source.close())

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
            return AttemptOutcome.failed(TransferFailure.LOCAL_IO_ERROR, str(exc), progressed=attempt.moved > 0)

        if taken > 0:
            attempt.speed = attempt.moved / taken

        return AttemptOutcome.completed()


def _open(path: Path, offset: int, size: int) -> BinaryIO:
    """
    :raise EOFError: the file is not the one that was offered any more
    """
    file = open(path, 'rb')
    try:
        found = os.fstat(file.fileno()).st_size
        if found != size:
            raise EOFError(f"the size of the file changed from {size} to {found}")

        file.seek(offset)

    except BaseException:
        file.close()
        raise

    return file
