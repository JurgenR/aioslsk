"""Where the bytes of a download go

The library decides when partial data may be resumed and when a download is
done, and the storage keeps the bytes. The storage keeps one rule: the size
of the data it holds for a transfer is the number of bytes received

Provisional: the signatures may still change, until the shipped
implementations and the library have settled them
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from .transfers import TransferSnapshot
from .types import TransferId

__all__ = [
    'DownloadStorage',
    'PartialWriter',
]


class PartialWriter(Protocol):
    """The partial data of one transfer, open for appending"""

    offset: int
    """The bytes that were there when it was opened, where the file goes on"""
    incomplete_path: Path | None
    """Where the data lives, ``None`` for storage without files"""

    async def write(self, data: bytes) -> None:
        """Append, the size of the data grows by ``len(data)``"""

    async def flush(self) -> None:
        """Make what was written visible to readers and to the file system"""

    async def close(self) -> None:
        """Flush and release, also after a failure"""


class DownloadStorage(Protocol):
    """Opens, and throws away, the partial data of downloads"""

    async def open_partial(self, transfer: TransferSnapshot, size: int, *, resume: bool) -> PartialWriter:
        """Open the partial data of a transfer to append to it

        :param size: the size of the file that the peer announces
        :param resume: the data that is there may be continued: the library
            knows that its identity was stored for this transfer and for this
            size. Whether there is data, and how much, is for the storage to
            say, through the ``offset`` of the writer: with nothing to
            continue it starts at 0. Without ``resume`` the data starts
            empty, whatever was there is thrown away
        :raise OSError: the data cannot be opened, for example for lack of
            space or permission
        """

    async def discard(self, transfer_id: TransferId) -> None:
        """Throw away everything held for a transfer"""
