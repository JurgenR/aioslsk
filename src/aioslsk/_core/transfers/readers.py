"""Reading a download while it is received

A reader asks for bytes at a position and waits until they are stored. The
storage only gives what it holds. What is known of the download, how much is
there, whether more comes and whether what was read before is still true, is
decided here from the record of the transfer

Nothing is kept open for a reader: each read is an operation of its own, so a
download that is finished, deleted or started over does not have to wait for
readers or find them. Readers do not slow a download down either, they are
only told that there is more
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass, field
import errno
from typing import Any, Protocol, TypeVar

from ..._model.enums import TransferState
from ..._model.errors import (
    ClientStoppedError,
    DownloadRestartedError,
    TransferAbortedError,
    TransferFailedError,
    TransferRemovedError,
)
from ..._model.storage import DownloadStorage
from ..._model.transfers import TransferSnapshot
from ..._util.clock import Clock
from .record import ACTIVE, TransferRecord
from .service import TransferService

__all__ = ['DownloadData', 'Readers']

T = TypeVar('T')

READ_LIMIT: int = 1024 * 1024
"""Bytes that one read gives at most"""
WORTH_WAKING: int = 64 * 1024
"""Bytes that a reader of a download that comes in waits for, but not longer
than the following: a peer sends small pieces
"""
WORTH_WAITING: float = 0.1
"""Seconds"""


@dataclass(slots=True, eq=False)
class _Waiter:
    until: int
    """Woken when this much of the file is there, and by every other change"""
    woken: asyncio.Future[None] = field(default_factory=lambda: asyncio.get_running_loop().create_future())


class Owner(Protocol):
    """Runs an operation that a stop waits for, see
    :meth:`.TransferController.owned`
    """

    async def owned(self, name: str, operation: Coroutine[Any, Any, T]) -> T: ...


class Readers:
    """The readers that wait, and what wakes them

    :param is_removing: whether a transfer is aborted because it is being
        removed
    """

    def __init__(
        self,
        service: TransferService,
        storage: DownloadStorage,
        owner: Owner,
        clock: Clock,
        is_removing: Callable[[TransferRecord], bool],
    ) -> None:
        self.service: TransferService = service
        self.storage: DownloadStorage = storage
        self.owner: Owner = owner
        self.clock: Clock = clock
        self.is_removing: Callable[[TransferRecord], bool] = is_removing
        self.stopped: bool = False
        self._waiting: dict[int, set[_Waiter]] = {}
        service.set_change_listener(self._changed)

    def __len__(self) -> int:
        """The readers that wait"""
        return sum(map(len, self._waiting.values()))

    def stop(self) -> None:
        """The client stops: whoever waits is told, and reads nothing more"""
        self.stopped = True
        for waiters in self._waiting.values():
            for waiter in waiters:
                _wake(waiter)

    def _changed(self, record: TransferRecord, only_progress: bool) -> None:
        """Something of a transfer is different, which can be that more of it
        was received and nothing else
        """
        for waiter in self._waiting.get(record.id, ()):
            if not only_progress or record.available >= waiter.until:
                _wake(waiter)

    def add(self, record: TransferRecord, until: int) -> _Waiter:
        waiter = _Waiter(until)
        self._waiting.setdefault(record.id, set()).add(waiter)
        return waiter

    def discard(self, record: TransferRecord, waiter: _Waiter) -> None:
        waiters = self._waiting[record.id]
        waiters.discard(waiter)
        if not waiters:
            del self._waiting[record.id]


class DownloadData:
    """The data of one download as one reader sees it

    The reader is bound to the data that the first answer was about. When the
    download starts over after that, what it was given can be wrong
    """

    def __init__(self, readers: Readers, record: TransferRecord) -> None:
        self._readers: Readers = readers
        self._record: TransferRecord = record
        self._generation: int | None = None
        self._looked: bool = False

    @property
    def size(self) -> int | None:
        return self._record.data.size

    @property
    def available(self) -> int:
        return self._record.available

    async def look(self) -> bool:
        """Ask the storage how much it has, when that is not known: after a
        start of the client it is not, until the download goes on

        :return: whether that told something
        """
        record = self._record
        partial_size = record.data.partial_size
        if (
            self._looked
            or partial_size is None
            or partial_size != record.data.size
            or record.available
            or record.state in ACTIVE
            or record.state is TransferState.COMPLETE
        ):
            return False

        self._looked = True
        held = await self._run('held', self._readers.storage.held(self._snapshot()))
        self._check()
        if record.data.partial_size == partial_size and not record.available and record.state not in ACTIVE:
            self._readers.service.set_partial(
                record, record.data.incomplete_path, partial_size, min(held, partial_size)
            )

        return record.available > 0

    async def wait_size(self) -> int:
        """The size of the file, once the peer told it"""
        while True:
            waiter = self._readers.add(self._record, 0)
            try:
                self._check()
                size = self._record.data.size
                if size is not None:
                    self._generation = self._record.activity.generation
                    return size

                self._check_more_comes()
                await waiter.woken

            finally:
                self._readers.discard(self._record, waiter)

    async def read(self, offset: int, size: int) -> bytes:
        """The bytes from ``offset`` on, at most ``size``. Waits until there is
        at least one, and returns none at the end of the file

        :raise OSError: they cannot be read
        """
        while True:
            # Before anything is looked at: a change while the storage is busy
            # is not missed. At the end of the file it is the last byte that is
            # waited for
            total = self._record.data.size
            waiter = self._readers.add(self._record, offset + 1 if total is None else min(offset + 1, total))
            try:
                self._check()
                data = await self._try(offset, min(size, READ_LIMIT))
                if data is not None:
                    self._check()
                    self._generation = self._record.activity.generation
                    return data

                if waiter.woken.done():
                    continue

                self._check_more_comes()
                await waiter.woken

            finally:
                self._readers.discard(self._record, waiter)

    async def _try(self, offset: int, size: int) -> bytes | None:
        """What can be read now, ``None`` when that is nothing"""
        record = self._record
        if not record.available:
            await self.look()

        total = record.data.size
        if total is not None and record.available >= total <= offset:
            return b''

        if record.available <= offset:
            return None

        await self._gather(offset, size)
        if record.available <= offset:
            return None

        generation = record.activity.generation
        snapshot = self._snapshot()
        try:
            data = await self._run(
                'read', self._readers.storage.read(snapshot, offset, min(size, record.available - offset))
            )

        except FileNotFoundError:
            if self._is_final(snapshot):
                raise

            return None  # it was moved or deleted meanwhile, or somebody else did

        if record.activity.generation != generation:
            return None  # it can be of either

        if not data and self._is_final(snapshot):
            raise OSError(errno.EIO, f"the file of transfer {record.id} is shorter than what was received")

        return data or None

    async def _gather(self, offset: int, size: int) -> None:
        """Wait a moment for more than a few bytes while these come in"""
        record = self._record
        enough = offset + min(size, WORTH_WAKING, (record.data.size or 0) - offset)
        if record.state is not TransferState.TRANSFERRING or record.available >= enough:
            return

        waiter = self._readers.add(record, enough)
        try:
            with suppress(TimeoutError):
                async with self._readers.clock.timeout(WORTH_WAITING):
                    await waiter.woken

        finally:
            self._readers.discard(record, waiter)

    def _is_final(self, snapshot: TransferSnapshot) -> bool:
        """The download was complete when it was read and nothing happened to
        it since, so nothing comes that makes up for what is missing
        """
        return snapshot.state is self._record.state is TransferState.COMPLETE and (
            snapshot.local_path == self._record.data.local_path
        )

    def _snapshot(self) -> TransferSnapshot:
        return self._readers.service.snapshot(self._record)

    async def _run(self, name: str, operation: Coroutine[Any, Any, T]) -> T:
        return await self._readers.owner.owned(name, operation)

    def _check(self) -> None:
        record = self._record
        if self._readers.stopped:
            raise ClientStoppedError("the client is stopped, a reader ends with it")

        if record.removed or (record.state is TransferState.ABORTED and self._readers.is_removing(record)):
            raise TransferRemovedError(record.id)

        if record.state is TransferState.ABORTED:
            raise TransferAbortedError(record.id)

        if self._generation not in (None, record.activity.generation):
            raise DownloadRestartedError(record.id)

    def _check_more_comes(self) -> None:
        """
        :raise TransferFailedError: the download failed, what is asked for does
            not come unless it is resumed
        """
        record = self._record
        if record.state is TransferState.FAILED and record.data.failure is not None:
            raise TransferFailedError(record.id, record.data.failure)

        if record.state is TransferState.COMPLETE and record.data.size is None:
            raise OSError(errno.EINVAL, f"the size of transfer {record.id} is not known")


def _wake(waiter: _Waiter) -> None:
    if not waiter.woken.done():
        waiter.woken.set_result(None)
