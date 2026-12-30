"""The handle of a transfer

A handle is a name for a transfer, not the transfer: it holds the id and looks
the transfer up each time it is used. It stays valid when the client stops and
starts again on the same database, and says so when the transfer is gone
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from typing import Protocol

from .._core.transfers.record import FINISHED, InvalidTransition, TransferRecord
from .._core.transfers.service import StaleTransferError, TransferService
from .._model.enums import TransferDirection, TransferState
from .._model.errors import (
    InvalidTransferOperation,
    TransferAbortedError,
    TransferFailedError,
    TransferRemovedError,
)
from .._model.transfers import TransferSnapshot, TransferStats
from .._model.paths import StrPath
from .._model.types import TransferId
from .readers import CHUNK_SIZE, DownloadReader, StoredData

__all__ = ['Transfer']


class DownloadOperations(Protocol):
    """What only a download can do"""

    async def resume(self, record: TransferRecord) -> None: ...
    async def restart(self, record: TransferRecord) -> None: ...
    async def request_place_in_queue(self, record: TransferRecord) -> int: ...


class TransferOperations(Protocol):
    """What a handle asks of the runtime of the transfers: each call is an
    operation that belongs to the client until it is done
    """

    @property
    def downloads(self) -> DownloadOperations: ...

    async def pause(self, record: TransferRecord) -> None: ...
    async def abort(self, record: TransferRecord) -> None: ...
    async def remove(self, record: TransferRecord) -> None: ...
    async def wait(self, record: TransferRecord) -> TransferSnapshot: ...
    def stats(self) -> TransferStats: ...


class DownloadPlacement(Protocol):
    """What the API needs to queue downloads and to change where they go"""

    async def download(
        self,
        username: str,
        remote_path: str,
        *,
        directory: StrPath | None = None,
        filename: str | None = None,
        paused: bool = False,
    ) -> TransferRecord: ...
    def check_directory(self, directory: StrPath | None) -> str | None: ...
    async def download_files(
        self,
        username: str,
        remote_paths: Sequence[str],
        depth: int,
        queued: Callable[[Sequence[TransferRecord]], None],
        *,
        directory: StrPath | None = None,
    ) -> None: ...
    async def set_destination(
        self, record: TransferRecord, *, directory: StrPath | None = None, filename: str | None = None
    ) -> None: ...


class TransferComponent(Protocol):
    """What the handles and ``client.transfers`` need of the transfers of
    the core
    """

    @property
    def service(self) -> TransferService: ...
    @property
    def runtime(self) -> TransferOperations: ...
    @property
    def placement(self) -> DownloadPlacement: ...
    def open_reader(self, record: TransferRecord) -> StoredData: ...


class _Source(Protocol):
    """Where a handle finds its transfers, ``client.transfers`` is one"""

    def _records(self, store_id: str, transfer_id: TransferId, *, running: bool) -> TransferComponent: ...


class Transfer:
    """A download or an upload that the client holds

    Handles are hashable and equal when they are for the same transfer. Reading
    ``state`` and ``snapshot()`` works while the client is stopped, the other
    methods need it to run
    """

    __slots__ = ('_direction', '_id', '_remote_path', '_source', '_store_id', '_username')

    def __init__(self, source: _Source, store_id: str, record: TransferRecord) -> None:
        self._source: _Source = source
        self._store_id: str = store_id
        self._id: TransferId = record.id
        self._direction: TransferDirection = record.direction
        self._username: str = record.username
        self._remote_path: str = record.remote_path

    def __repr__(self) -> str:
        return f"<Transfer {self._id} {self._direction.value} {self._username!r} {self._remote_path!r}>"

    def __hash__(self) -> int:
        return hash((self._store_id, self._id))

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Transfer) and (other._store_id, other._id) == (self._store_id, self._id)

    @property
    def id(self) -> TransferId:
        """Stable across restarts, it is the key in the database"""
        return self._id

    @property
    def direction(self) -> TransferDirection:
        return self._direction

    @property
    def username(self) -> str:
        return self._username

    @property
    def remote_path(self) -> str:
        return self._remote_path

    @property
    def state(self) -> TransferState:
        """Where the transfer is now

        :raise TransferRemovedError: the transfer was removed
        """
        return self._entry(running=False).state

    def snapshot(self) -> TransferSnapshot:
        """Everything about the transfer at this moment

        :raise TransferRemovedError: the transfer was removed
        """
        transfers = self._transfers(running=False)
        return transfers.service.snapshot(self._find(transfers))

    # Looking up

    def _transfers(self, *, running: bool) -> TransferComponent:
        return self._source._records(self._store_id, self._id, running=running)

    def _find(self, transfers: TransferComponent) -> TransferRecord:
        record = transfers.service.get(self._id)
        if record is None or record.removed:
            raise TransferRemovedError(self._id)

        return record

    def _entry(self, *, running: bool) -> TransferRecord:
        return self._find(self._transfers(running=running))

    # Doing

    async def pause(self) -> None:
        """Stop and keep what was received, ``resume()`` goes on from there. An
        upload does not go on: whoever wants the file is refused

        :raise InvalidTransferOperation: the transfer is over
        :raise ClientStoppedError: the client is stopped
        :raise TransferRemovedError: the transfer was removed
        """
        transfers = self._transfers(running=True)
        await self._do(transfers, transfers.runtime.pause)

    async def resume(self) -> None:
        """Queue a paused or failed download again, from what was received

        A transfer whose file was being put in place when it stopped is
        settled first: when the file is there, the transfer is complete

        :raise InvalidTransferOperation: the transfer is complete or aborted,
            its file could not be settled and the transfer failed, or it is an
            upload: those start when the user asks
        :raise ClientStoppedError: the client is stopped
        :raise TransferRemovedError: the transfer was removed
        """
        transfers = self._transfers(running=True)
        await self._do(transfers, transfers.runtime.downloads.resume)

    async def restart(self) -> None:
        """Download the file again from its start

        What an unfinished download received is deleted. The file of a
        download that was ``COMPLETE`` stays where it is and the new one gets
        a name as ``on_exists`` says. With ``skip_existing`` a file that is
        still there completes the download again

        :raise InvalidTransferOperation: the download is not ``COMPLETE``,
            ``FAILED`` or ``ABORTED``, or it is an upload
        :raise OSError: what was received cannot be deleted
        :raise ClientStoppedError: the client is stopped
        :raise TransferRemovedError: the transfer was removed
        """
        transfers = self._transfers(running=True)
        await self._do(transfers, transfers.runtime.downloads.restart)

    async def set_destination(self, *, directory: StrPath | None = None, filename: str | None = None) -> None:
        """Change where the file goes, at any moment before the download is
        ``COMPLETE``. What is left out stays as it is, also what an earlier
        call chose

        No event tells of it, :meth:`snapshot` has the new ``destination``

        :param directory: absolute or relative to the download directory
        :param filename: the name of the file instead of the remote one, it
            is made safe like any name
        :raise InvalidTransferOperation: the download is ``COMPLETE``, or it
            is an upload
        :raise ValueError: ``directory`` is relative and there is no download
            directory in the settings
        :raise UnsafeDownloadPathError: ``directory`` leaves the download
            directory
        :raise OSError: the file was being put in its place when that failed,
            and that cannot be taken back without losing data. ``resume()``
            goes on with the place that it had
        :raise ClientStoppedError: the client is stopped
        :raise TransferRemovedError: the transfer was removed
        """
        transfers = self._transfers(running=True)
        await self._do(
            transfers,
            lambda record: transfers.placement.set_destination(record, directory=directory, filename=filename),
        )

    async def abort(self) -> None:
        """Stop for good and delete what was received. A download that is
        ``COMPLETE`` cannot be aborted: its file is yours. Aborting an upload
        does not touch the file, and the user cannot ask for it again until the
        upload is removed

        :raise InvalidTransferOperation: the transfer is ``COMPLETE``
        :raise ClientStoppedError: the client is stopped
        :raise TransferRemovedError: the transfer was removed
        """
        transfers = self._transfers(running=True)
        await self._do(transfers, transfers.runtime.abort)

    async def remove(self) -> None:
        """Forget the transfer, after aborting it when it is not over. A file
        that was completed is kept

        A user who waits for an upload is told that it was cancelled, but can
        ask for the file again: that is a new upload. To keep refusing it,
        abort the upload and do not remove it

        :raise ClientStoppedError: the client is stopped
        """
        transfers = self._transfers(running=True)
        try:
            record = self._find(transfers)

        except TransferRemovedError:
            return  # it is gone, which is what was asked

        await self._do(transfers, transfers.runtime.remove, record)

    async def wait(self, *, raise_on_failure: bool = False) -> TransferSnapshot:
        """Wait until the transfer is ``COMPLETE``, ``FAILED`` or ``ABORTED``

        The first end after the call counts: the snapshot is the transfer as
        it ended, also when it was resumed again before the caller ran. A
        transfer that is retried does not end: wait with a deadline when that
        matters, ``asyncio.timeout()`` does

        :param raise_on_failure: raise instead of returning a failed transfer
        :return: the transfer as it ended
        :raise TransferFailedError: it failed and ``raise_on_failure`` is set
        :raise TransferRemovedError: it was removed
        :raise ClientStoppedError: the client stopped meanwhile
        """
        transfers = self._transfers(running=True)
        record = self._find(transfers)
        try:
            snapshot = await transfers.runtime.wait(record)

        except StaleTransferError:
            raise TransferRemovedError(self._id) from None

        if raise_on_failure and snapshot.state is TransferState.FAILED and snapshot.failure is not None:
            raise TransferFailedError(self._id, snapshot.failure)

        assert snapshot.state in FINISHED
        return snapshot

    def open_reader(self) -> DownloadReader:
        """Read the file, also while it is received::

            async with transfer.open_reader() as reader:
                size = await reader.wait_size()
                data = await reader.read()

        When the download is complete the finished file is read

        :raise InvalidTransferOperation: it is an upload
        :raise TransferAbortedError: the download was aborted
        :raise ClientStoppedError: the client is stopped
        :raise TransferRemovedError: the transfer was removed
        """
        transfers = self._transfers(running=True)
        record = self._find(transfers)
        if record.direction is not TransferDirection.DOWNLOAD:
            raise InvalidTransferOperation(self._id, f"transfer {self._id} is an upload, those are not read")

        if record.state is TransferState.ABORTED:
            raise TransferAbortedError(self._id)

        return DownloadReader(transfers.open_reader(record))

    def iter_bytes(
        self, start: int = 0, end: int | None = None, *, chunk_size: int = CHUNK_SIZE
    ) -> AsyncGenerator[bytes, None]:
        """Read a part of the file, waiting for what was not received yet::

            async for chunk in transfer.iter_bytes():
                player.write(chunk)

        For a request of a browser: the last byte of a ``Range`` is a part of
        it, so ``end`` is one more than that

        :param start: the first byte
        :param end: the byte to stop before, ``None`` for the end of the file.
            A part that goes past the end of the file stops there
        :param chunk_size: the most bytes in a chunk, up to 1 MiB
        :return: chunks that are not empty. Getting the next one raises what
            :meth:`.DownloadReader.read` raises
        :raise ValueError: ``start`` or ``end`` is less than 0, or
            ``chunk_size`` is less than 1
        :raise InvalidTransferOperation: it is an upload
        :raise TransferAbortedError: the download was aborted
        :raise ClientStoppedError: the client is stopped
        :raise TransferRemovedError: the transfer was removed
        """
        if start < 0 or (end is not None and end < 0):
            raise ValueError("start and end must not be less than 0")

        if chunk_size < 1:
            raise ValueError("chunk_size must be more than 0")

        reader = self.open_reader()
        reader.seek(start)
        return _chunks(reader, end, chunk_size)

    async def request_place_in_queue(self) -> int:
        """Ask the peer for the place of this download in its queue

        :raise InvalidTransferOperation: the transfer is not waiting in a queue
        :raise PeerError: the peer could not be reached
        :raise TimeoutError: the peer did not answer in time
        """
        transfers = self._transfers(running=True)
        record = self._find(transfers)
        try:
            return await transfers.runtime.downloads.request_place_in_queue(record)

        except InvalidTransition as exc:
            raise InvalidTransferOperation(self._id, str(exc)) from exc

        except StaleTransferError:
            raise TransferRemovedError(self._id) from None

    async def _do(
        self,
        transfers: TransferComponent,
        operation: Callable[[TransferRecord], Awaitable[None]],
        record: TransferRecord | None = None,
    ) -> None:
        try:
            await operation(record if record is not None else self._find(transfers))

        except InvalidTransition as exc:
            raise InvalidTransferOperation(self._id, str(exc)) from exc

        except StaleTransferError:
            raise TransferRemovedError(self._id) from None


async def _chunks(reader: DownloadReader, end: int | None, chunk_size: int) -> AsyncGenerator[bytes, None]:
    while end is None or reader.tell() < end:
        size = chunk_size if end is None else min(chunk_size, end - reader.tell())
        data = await reader.read(size)
        if not data:
            break

        yield data
