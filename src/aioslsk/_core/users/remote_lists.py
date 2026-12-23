"""Lists of shares that are kept on disk and can be used while they come in"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging

from ..._model.enums import RemoteSharesStatus
from ..._model.errors import AioSlskError, ClientStoppedError, PeerError
from ..._model.events import Event, RemoteSharesChanged
from ..._model.paths import REMOTE_SEPARATOR
from ..._model.shares import RemoteDirectory, RemoteFile
from ..._model.types import ListingId
from ..._store.remote_shares import RemoteShareFile, RemoteShareFiles
from ..._util.clock import Clock
from ..._util.tasks import Once, ScopeClosedError, TaskScope, run_uninterruptible
from ...protocol.errors import ProtocolError
from ...protocol.share_list import DirectoryPart, ShareListReader
from ..remote_files import remote_files
from .share_lists import ShareLists

__all__ = ['RemoteList', 'RemoteLists']

logger = logging.getLogger(__name__)

MAX_UNPACKED: int = 2 * 1024**3
"""Bytes of a list, unpacked"""
MAX_INCOMING: int = 4
"""Lists that come in at once, others wait"""
EVENT_INTERVAL: float = 1
"""Seconds between two events about a list that comes in"""


class RemoteList:
    """One list: it takes what comes in and answers what is asked about it"""

    def __init__(
        self,
        listing_id: ListingId,
        username: str,
        file: RemoteShareFile,
        publish: Callable[[Event], None],
        clock: Clock,
        forget: Callable[[RemoteList], None],
    ) -> None:
        self.id: ListingId = listing_id
        self.username: str = username
        self.status: RemoteSharesStatus = RemoteSharesStatus.CONNECTING
        self.error: AioSlskError | None = None
        self.directory_count: int = 0
        self.file_count: int = 0
        self._file: RemoteShareFile = file
        self._publish: Callable[[Event], None] = publish
        self._clock: Clock = clock
        self._forget: Callable[[RemoteList], None] = forget
        self._reader: ShareListReader = ShareListReader(max_unpacked=MAX_UNPACKED)
        self._size: int | None = None
        """Bytes of the list as it is sent, once it begins"""
        self._received: int = 0
        self._told_at: float = 0
        self._stopped: bool = False
        self.closed: bool = False
        self._client_stopped: bool = False
        self._changed: asyncio.Event = asyncio.Event()
        """It ended or is closed"""
        self._task: asyncio.Task[None] | None = None
        self._closing: Once = Once(self._close, name=f'remote-shares-{listing_id}/close')

    @property
    def progress(self) -> float | None:
        if self.status is RemoteSharesStatus.COMPLETE:
            return 1.0

        return None if self._size is None else self._received / max(self._size, 1)

    # Receiving

    def start(
        self, scope: TaskScope, lists: ShareLists, slots: asyncio.Semaphore, first: float, whole: float | None
    ) -> None:
        """
        :param first: seconds for the list to begin
        :param whole: seconds for all of it
        """
        self._task = scope.spawn(self._receive(lists, slots, first, whole), name=f'remote-shares-{self.id}')

    async def _receive(self, lists: ShareLists, slots: asyncio.Semaphore, first: float, whole: float | None) -> None:
        error: AioSlskError | None = AioSlskError("receiving the list failed")
        try:
            await lists.receive(self.username, self, first=first, whole=whole, slots=slots)
            error = None

        except AioSlskError as exc:
            error = exc

        except asyncio.CancelledError:
            # Closed, that is not a status
            error = None
            raise

        finally:
            if self._task is None or not self._task.cancelling():
                self._end(error)

    def _end(self, error: AioSlskError | None) -> None:
        self.error = error
        if error is None:
            self.status = RemoteSharesStatus.COMPLETE

        elif self.directory_count:
            self.status = RemoteSharesStatus.PARTIALLY_COMPLETE

        else:
            self.status = RemoteSharesStatus.FAILED

        self._changed.set()
        self._tell()

    def begin(self, size: int) -> None:
        self._size = size
        self.status = RemoteSharesStatus.RECEIVING
        self._tell()

    async def receive(self, data: bytes) -> None:
        found = self._reader.feed(data)
        more = True
        while more and not self._stopped:
            added = await self._file.add(found)
            self.directory_count += added.directories
            self.file_count += added.files
            more = added.more
            if added.error is not None:
                raise added.error

        self._received += len(data)
        if self._clock.monotonic() - self._told_at >= EVENT_INTERVAL:
            self._tell()

    def stop(self) -> None:
        self._stopped = True

    def complete(self) -> None:
        self._reader.end()

    def _tell(self) -> None:
        self._told_at = self._clock.monotonic()
        self._publish(
            RemoteSharesChanged(
                self.id, self.username, self.status, self.progress, self.directory_count, self.file_count
            )
        )

    # Looking

    async def directories(self, parent: str, after: str | None, limit: int | None) -> tuple[RemoteDirectory, ...]:
        self._check()
        parent = _normal(parent)
        if after is not None:
            before, _, after = _normal(after).rpartition(REMOTE_SEPARATOR)
            if before != parent:
                raise ValueError("after must be a directory in parent")

        found = await self._file.directories(parent, after, limit)
        self._check()
        prefix = parent + REMOTE_SEPARATOR if parent else ''
        return tuple(
            RemoteDirectory(prefix + child.name, child.name, child.files, child.locked_files, child.sent)
            for child in found
        )

    async def files(self, directory: str, locked: bool, offset: int, limit: int | None) -> tuple[RemoteFile, ...]:
        self._check()
        found: list[RemoteFile] = []
        end = None if limit is None else offset + limit
        position = 0
        for part in await self._file.parts(directory, locked=locked):
            first, position = position, position + part.files
            if position <= offset:
                continue

            if end is not None and first >= end:
                break

            self._check()
            data = await self._file.read(part)
            try:
                files = await run_uninterruptible(None, _files, data)

            except ProtocolError as exc:
                raise PeerError(f"the files of {part.path} cannot be read : {exc}") from exc

            found.extend(files[max(offset - first, 0) : None if end is None else end - first])

        self._check()
        return tuple(found)

    async def wait(self) -> RemoteSharesStatus:
        self._check()
        await self._changed.wait()
        self._check()
        return self.status

    def _check(self) -> None:
        if self._client_stopped:
            raise ClientStoppedError("the client stopped")

        if self.closed:
            raise AioSlskError("the list of shares is closed")

    # Closing

    async def close(self, *, client_stopped: bool = False) -> None:
        """Stop receiving and delete the file. What is asked from here on
        raises
        """
        if not self.closed:
            self.closed = True
            self._client_stopped = client_stopped
            self._changed.set()

        await self._closing.run()

    async def _close(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.wait([self._task])

        try:
            await self._file.close()

        finally:
            self._forget(self)


class RemoteLists:
    """The lists that are open, until the client stops"""

    def __init__(
        self,
        lists: ShareLists,
        files: RemoteShareFiles,
        publish: Callable[[Event], None],
        scope: TaskScope,
        clock: Clock,
    ) -> None:
        self._lists: ShareLists = lists
        self._files: RemoteShareFiles = files
        self._publish: Callable[[Event], None] = publish
        self._scope: TaskScope = scope
        self._clock: Clock = clock
        self._slots: asyncio.Semaphore = asyncio.Semaphore(MAX_INCOMING)
        self._open: set[RemoteList] = set()
        self._number: int = 0
        self._stopped: bool = False

    async def open(self, username: str, first: float, whole: float | None) -> RemoteList:
        """Ask for a list, without waiting for it

        :raise StoreError: there is no place for it on disk
        :raise ClientStoppedError: the client stopped
        """
        file = await self._files.create()
        if self._stopped:
            await file.close()
            raise ClientStoppedError("the client stopped")

        self._number += 1
        opened = RemoteList(ListingId(self._number), username, file, self._publish, self._clock, self._open.discard)
        self._open.add(opened)
        try:
            opened.start(self._scope, self._lists, self._slots, first, whole)

        except ScopeClosedError as exc:
            await opened.close(client_stopped=True)
            raise ClientStoppedError("the client stopped") from exc

        return opened

    async def stop(self) -> None:
        self._stopped = True
        results = await asyncio.gather(
            *(opened.close(client_stopped=True) for opened in self._open), return_exceptions=True
        )
        await self._files.stop()
        for result in results:
            if isinstance(result, BaseException):
                raise result


def _normal(path: str) -> str:
    return REMOTE_SEPARATOR.join(name for name in path.split(REMOTE_SEPARATOR) if name)


def _files(part: DirectoryPart) -> tuple[RemoteFile, ...]:
    return remote_files(part.files(), part.path.rstrip(REMOTE_SEPARATOR))
