"""Reading the file of a download, also while it is received"""

from __future__ import annotations

from types import TracebackType
from typing import Protocol, Self

from .._core.transfers.downloads.readers import CHUNK_SIZE

__all__ = ['CHUNK_SIZE', 'DownloadReader', 'StoredData']


class StoredData(Protocol):
    """What the reader needs of the download"""

    @property
    def size(self) -> int | None: ...
    @property
    def available(self) -> int: ...
    async def look(self) -> None: ...
    async def wait_size(self) -> int: ...
    async def read(self, offset: int, size: int) -> bytes: ...


class DownloadReader:
    """Reads the file of a download from front to back, at the pace that it
    comes in

    It waits for bytes that are not there yet, whatever the download does: it
    can be in a queue, paused or be tried again. A download that never goes on
    is waited for as long, use ``asyncio.timeout()`` when that matters. A read
    that is cancelled has read nothing

    A reader is for one task at a time, a download can have more than one. It
    ends when the client stops
    """

    __slots__ = ('_busy', '_closed', '_data', '_position')

    def __init__(self, data: StoredData) -> None:
        self._data: StoredData = data
        self._position: int = 0
        self._busy: bool = False
        self._closed: bool = False

    @property
    def size(self) -> int | None:
        """The size of the file, ``None`` while the user did not tell it"""
        return self._data.size

    @property
    def available(self) -> int:
        """The bytes from the start of the file that can be read without
        waiting
        """
        return self._data.available

    async def wait_size(self) -> int:
        """Wait until the size of the file is known

        :raise TransferFailedError: the download failed before that
        :raise TransferAbortedError: the download was aborted
        :raise TransferRemovedError: the download was removed
        :raise DownloadRestartedError: see :meth:`read`
        :raise ClientStoppedError: the client stopped
        :raise ValueError: the reader is closed
        """
        self._check_open()
        return await self._data.wait_size()

    def tell(self) -> int:
        """Where the next read begins"""
        return self._position

    def seek(self, offset: int) -> None:
        """Go to a position in the file, which can be one that is not there
        yet: the download is not changed by it, the next read waits

        :raise ValueError: ``offset`` is less than 0, or the reader is closed
        """
        self._check_open()
        if offset < 0:
            raise ValueError("offset must not be less than 0")

        self._position = offset

    async def read(self, size: int = CHUNK_SIZE) -> bytes:
        """Read what is there from the current position on, after waiting
        until there is something

        :param size: read at most this many, and never more than 1 MiB. It can
            be less at any moment
        :return: nothing at the end of the file only
        :raise TransferFailedError: the download failed and these bytes were
            not received. After ``resume()`` reading can go on
        :raise TransferAbortedError: the download was aborted
        :raise TransferRemovedError: the download was removed
        :raise DownloadRestartedError: the download began again after something
            was read, or after the size was asked, or another file took the
            place of the finished one. What was read can be wrong, so begin
            again with a new reader
        :raise ClientStoppedError: the client stopped
        :raise FileNotFoundError: the finished file was moved or deleted, or
            one of another size took its place
        :raise OSError: the file cannot be read
        :raise ValueError: ``size`` is less than 1, or the reader is closed
        """
        self._check_open()
        if size < 1:
            raise ValueError("size must be more than 0")

        if self._busy:
            raise RuntimeError("another task is reading with this reader")

        self._busy = True
        try:
            data = await self._data.read(self._position, size)
            self._position += len(data)
            return data

        finally:
            self._busy = False

    async def close(self) -> None:
        """Closing again does nothing"""
        self._closed = True

    def _check_open(self) -> None:
        if self._closed:
            raise ValueError("the reader is closed")

    async def __aenter__(self) -> Self:
        # So that ``available`` says something at once
        await self._data.look()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()
