"""The handle of a list of shares that is kept on disk"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from types import TracebackType
from typing import Protocol, Self
import weakref

from .._model.enums import RemoteSharesStatus
from .._model.errors import AioSlskError
from .._model.shares import DirectoryListing, RemoteDirectory, RemoteFile
from .._model.types import ListingId
from .._util.log import FieldLogger

__all__ = ['RemoteShares']

logger = FieldLogger(__name__)


class OpenedList(Protocol):
    """What the handle needs of the list"""

    @property
    def closed(self) -> bool: ...
    @property
    def id(self) -> ListingId: ...
    @property
    def username(self) -> str: ...
    @property
    def status(self) -> RemoteSharesStatus: ...
    @property
    def error(self) -> AioSlskError | None: ...
    @property
    def progress(self) -> float | None: ...
    @property
    def directory_count(self) -> int: ...
    @property
    def file_count(self) -> int: ...
    async def directories(self, parent: str, after: str | None, limit: int | None) -> tuple[RemoteDirectory, ...]: ...
    async def files(self, directory: str, locked: bool, offset: int, limit: int | None) -> tuple[RemoteFile, ...]: ...
    async def read_directory(
        self, directory: str, recursive: bool, add: Callable[[Sequence[DirectoryListing]], None]
    ) -> None: ...
    async def wait(self) -> RemoteSharesStatus: ...
    async def close(self) -> None: ...


def _warn_unclosed(opened: OpenedList) -> None:
    if not opened.closed:
        logger.warning(
            "shares of %r were discarded without close(), data remains on disk until the client stops",
            opened.username,
            extra={'username': opened.username},
        )


class RemoteShares:
    """What a user shares, on disk and usable while it comes in

    Close it or use it as a context manager: that stops receiving and deletes
    the temporary file. When the client stops, that is done too. After it the
    methods raise, and the properties say how it was
    """

    __slots__ = ('__weakref__', '_finalizer', '_opened')

    def __init__(self, opened: OpenedList) -> None:
        self._opened: OpenedList = opened
        self._finalizer: weakref.finalize[..., object] = weakref.finalize(self, _warn_unclosed, opened)
        self._finalizer.atexit = False

    def __repr__(self) -> str:
        return f"<RemoteShares {self.listing_id} {self.username!r} {self.status.value}>"

    @property
    def listing_id(self) -> ListingId:
        """Tells the lists apart in ``RemoteSharesChanged``"""
        return self._opened.id

    @property
    def username(self) -> str:
        return self._opened.username

    @property
    def status(self) -> RemoteSharesStatus:
        return self._opened.status

    @property
    def error(self) -> AioSlskError | None:
        """Why it is ``PARTIALLY_COMPLETE`` or ``FAILED``"""
        return self._opened.error

    @property
    def progress(self) -> float | None:
        """How much came in, from 0 to 1. ``None`` before the first data"""
        return self._opened.progress

    @property
    def directory_count(self) -> int:
        """The directories that the user sent, until now"""
        return self._opened.directory_count

    @property
    def file_count(self) -> int:
        """The files in them"""
        return self._opened.file_count

    async def directories(
        self, parent: str = '', *, after: str | None = None, limit: int | None = None
    ) -> tuple[RemoteDirectory, ...]:
        """The directories that are directly in another, sorted by path

        There can be more later while the list comes in. A directory that the
        user did not send, but that something is in, is there too

        :param parent: its path, empty for the ones that are in no other
        :param after: go on after the directory with this path
        :param limit: give at most this many
        :raise ValueError: ``after`` is not in ``parent``, or the limit is
            less than 0
        :raise AioSlskError: the list is closed
        :raise ClientStoppedError: the client stopped
        :raise StoreError: the temporary file cannot be read
        """
        _not_negative(limit=limit)
        return await self._opened.directories(parent, after, limit)

    async def files(
        self, directory: str, *, locked: bool = False, offset: int = 0, limit: int | None = None
    ) -> tuple[RemoteFile, ...]:
        """The files that are directly in a directory, in the order that the
        user sent them. There are none when it is not there, or not yet

        :param locked: the files that we are told about, but have no access to
        :param offset: skip this many
        :param limit: give at most this many
        :raise ValueError: a number is less than 0
        :raise PeerError: what the user sent about these files is damaged
        :raise AioSlskError: the list is closed
        :raise ClientStoppedError: the client stopped
        :raise StoreError: the temporary file cannot be read
        """
        _not_negative(offset=offset, limit=limit)
        return await self._opened.files(directory, locked, offset, limit)

    async def wait(self) -> RemoteSharesStatus:
        """Wait until nothing more comes in. Who is cancelled stops waiting,
        the list goes on

        :return: ``COMPLETE``, ``PARTIALLY_COMPLETE`` or ``FAILED``
        :raise AioSlskError: the list is closed
        :raise ClientStoppedError: the client stopped
        """
        return await self._opened.wait()

    async def close(self) -> None:
        """Stop receiving and delete the temporary file. Closing again does
        nothing
        """
        self._finalizer.detach()
        await self._opened.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()


def _not_negative(**numbers: int | None) -> None:
    for name, number in numbers.items():
        if number is not None and number < 0:
            raise ValueError(f"{name} must not be less than 0")
