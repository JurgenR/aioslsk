"""Fakes for the tests of the transfers"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

from aioslsk._core.transfers.record import TransferRecord
from aioslsk._core.transfers.service import TransferService
from aioslsk._model.enums import TransferState
from aioslsk._model.storage import PartialWriter
from aioslsk._model.transfers import TransferSnapshot
from aioslsk._model.types import TransferId
from aioslsk._store.transfer_store import StoredTransfer, TransferStore
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.types import CloseReason


class MemoryStore:
    """The part of the transfer store that the service uses, kept in a dict

    Ids go up and are not given out again, as with ``AUTOINCREMENT``
    """

    def __init__(self) -> None:
        self.rows: dict[int, StoredTransfer] = {}
        self.durable: list[StoredTransfer] = []
        """What was written through, in order"""
        self.last_id: int = 0

    check = staticmethod(TransferStore.check)

    async def insert(self, transfer: StoredTransfer) -> StoredTransfer:
        self.last_id += 1
        row = replace(transfer, id=self.last_id)
        self.rows[row.id] = row
        return row

    async def load(self) -> list[StoredTransfer]:
        return sorted(self.rows.values(), key=lambda row: row.id)

    def put(self, transfer: StoredTransfer) -> None:
        assert transfer.id in self.rows, "a transfer that is not stored was written"
        self.rows[transfer.id] = transfer

    def delete(self, transfer_id: int) -> None:
        del self.rows[transfer_id]

    async def write_through(self, transfer: StoredTransfer) -> None:
        self.put(transfer)
        self.durable.append(transfer)


class FakePeerConnection:
    """The connection that the messages of a peer come in on"""

    def __init__(self, username: str | None = 'alice') -> None:
        self.username = username
        self.sent: list[object] = []
        self.fail_with: Exception | None = None
        self.hold: asyncio.Event | None = None
        """A send waits for this to be set"""

    async def send(self, *messages: object) -> None:
        if self.hold is not None:
            await self.hold.wait()
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.extend(messages)

    def send_nowait(self, *messages: object) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.extend(messages)


def lost() -> ConnectionLost:
    return ConnectionLost(CloseReason.EOF, 'the peer went')


class MemoryWriter:
    """Partial data kept in memory"""

    def __init__(self, storage: MemoryStorage, transfer_id: int, offset: int, path: Path | None) -> None:
        self._storage = storage
        self._id = transfer_id
        self.offset: int = offset
        self.incomplete_path: Path | None = path
        self.closed: bool = False
        self.flushed: int = 0
        self.writes: int = 0

    async def write(self, data: bytes) -> None:
        if self._storage.write_error is not None:
            raise self._storage.write_error
        if self._storage.on_write is not None:
            self._storage.on_write(self)
        self.writes += 1
        self._storage.data[self._id] += data

    async def flush(self) -> None:
        self.flushed += 1

    async def close(self) -> None:
        self.closed = True


class MemoryStorage:
    """The storage of the library as far as the attempts use it, in memory"""

    def __init__(self) -> None:
        self.data: dict[int, bytearray] = {}
        self.opened: list[tuple[int, int, bool]] = []
        """``(id, size, resume)`` of every open"""
        self.writers: list[MemoryWriter] = []
        self.pathless: bool = False
        self.open_error: OSError | None = None
        self.write_error: OSError | None = None
        self.on_write = None
        self.discarded: list[int] = []

    async def open_partial(self, transfer: TransferSnapshot, size: int, *, resume: bool) -> PartialWriter:
        if self.open_error is not None:
            raise self.open_error

        self.opened.append((transfer.id, size, resume))
        existing = self.data.get(transfer.id, bytearray())
        if not resume:
            existing = bytearray()
        self.data[transfer.id] = existing
        path = None if self.pathless else Path(f'/incomplete/{transfer.id}')
        writer = MemoryWriter(self, transfer.id, len(existing), path)
        self.writers.append(writer)
        return writer

    async def discard(self, transfer_id: TransferId) -> None:
        self.discarded.append(transfer_id)
        self.data.pop(transfer_id, None)


class Finisher:
    """Completes a transfer as the real finisher does: the transfer is
    ``COMPLETE`` when this returns
    """

    def __init__(self, service: TransferService) -> None:
        self._service = service
        self.completed: list[int] = []
        self.error: OSError | None = None
        self.states_seen: list[TransferState] = []

    async def complete(self, record: TransferRecord) -> None:
        if self.error is not None:
            raise self.error
        self.states_seen.append(record.state)
        record.local_path = Path(f'/downloads/{record.id}')
        self._service.move(record, TransferState.COMPLETE)
        self.completed.append(record.id)
