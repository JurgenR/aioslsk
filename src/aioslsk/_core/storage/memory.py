"""Download storage that keeps the bytes in memory

For tests and for applications that only look at the bytes as they come in.
The data does not survive a restart, and a transfer that is finished keeps its
bytes until it is discarded
"""

from __future__ import annotations

from collections.abc import Collection, Set
import errno
from pathlib import Path

from ..._model.enums import OnExists
from ..._model.storage import FinalisationLog, PartialWriter, Recovery, RecoveryKind, StoredBytes
from ..._model.transfers import TransferSnapshot
from ..._model.types import TransferId

__all__ = ['MemoryDownloadStorage']


class _Writer:
    def __init__(self, data: bytearray, offset: int) -> None:
        self._data: bytearray | None = data
        self.offset: int = offset
        self.incomplete_path: Path | None = None

    async def write(self, data: bytes) -> None:
        if self._data is None:
            raise ValueError("the partial data is closed")

        self._data += data

    async def flush(self) -> None:
        """Written bytes are visible at once"""

    async def close(self) -> None:
        self._data = None


class MemoryDownloadStorage:
    """Keeps the data of every download in a ``bytearray``"""

    resumable: bool = True
    """Partial data survives a pause and a retry"""
    persistent: bool = False
    """Partial data does not survive a restart: a completed transfer is
    stored, the bytes that were received are not
    """
    needs_target: bool = False
    """It keeps no file, so the library does not work out a place for one"""

    def __init__(self) -> None:
        self._data: dict[TransferId, bytearray] = {}

    def __len__(self) -> int:
        """The transfers that hold data"""
        return len(self._data)

    def data(self, transfer_id: int) -> bytes:
        """What has been received for a transfer"""
        return bytes(self._data.get(TransferId(transfer_id), b''))

    async def open_partial(self, transfer: TransferSnapshot, size: int, *, resume: bool) -> PartialWriter:
        data = self._data.get(transfer.id)
        if data is None or not resume:
            data = self._data[transfer.id] = bytearray()

        return _Writer(data, len(data))

    async def stored_size(self, transfer: TransferSnapshot) -> int:
        return len(self._data.get(transfer.id, b''))

    async def read_at(self, transfer: TransferSnapshot, offset: int, size: int) -> StoredBytes:
        data = self._data.get(transfer.id)
        if data is None:
            raise FileNotFoundError(errno.ENOENT, f"the data of transfer {transfer.id} is not in memory any more")

        return StoredBytes(bytes(memoryview(data)[offset : offset + size]))

    async def finalise(
        self,
        transfer: TransferSnapshot,
        size: int,
        target: Path | None,
        on_exists: OnExists,
        log: FinalisationLog,
    ) -> Path | None:
        if len(self._data.get(transfer.id, b'')) != size:
            raise OSError(5, f"the data of transfer {transfer.id} is not {size} bytes")

        await log.commit(None)
        return None

    async def recover(self, transfer: TransferSnapshot, size: int | None, log: FinalisationLog) -> Recovery:
        return Recovery(RecoveryKind.NOTHING)

    async def undo_finalise(self, transfer: TransferSnapshot, log: FinalisationLog) -> bool:
        """A finalisation here is one step, there is nothing to take back"""
        return True

    async def adopt_existing(self, transfer: TransferSnapshot, size: int, target: Path, log: FinalisationLog) -> bool:
        return False

    async def discard(self, transfer: TransferSnapshot, log: FinalisationLog) -> None:
        self._data.pop(transfer.id, None)

    async def cleanup(
        self,
        live: Set[TransferId],
        directories: Collection[Path],
        target_directories: Collection[Path] = (),
    ) -> None:
        for transfer_id in [t for t in self._data if t not in live]:
            del self._data[transfer_id]
