"""The transfer rows

What is stored changes in the order it is asked for, and the order is kept by
the writer: it takes what is queued, writes it in one transaction and, when
that fails, puts it back in front of what was queued meanwhile before it takes
anything else. So a change that failed is never written over a newer one

* :meth:`TransferStore.put` is write-behind. It returns at once and a plain
  change that is still queued is replaced by the next one for the same
  transfer, so the latest state wins
* :meth:`TransferStore.write_through` returns when exactly the row it was
  given is committed with ``synchronous = FULL``. It is never replaced by or
  merged into another change, and it ends its transaction: what was asked
  after it is written in a later one, so the row is on disk as it was given
  before anything else can change it
* :meth:`TransferStore.flush` returns when everything that was asked before
  is committed, and raises when it cannot be
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import astuple, dataclass, fields, replace
from functools import partial
import logging
import sqlite3
import threading
from typing import Any, TypeAlias

from .._model.enums import TransferDirection, TransferFailure, TransferState
from .db import Database, store_error
from .transaction import transaction

__all__ = ['StoredTransfer', 'TransferStore']

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StoredTransfer:
    """What is kept of a transfer, one field for each column

    Times are seconds since the epoch, paths are absolute and the
    finalisation record is JSON
    """

    id: int
    direction: TransferDirection
    username: str
    remote_path: str
    created_at: float
    state: TransferState = TransferState.QUEUED
    size: int | None = None
    failure: TransferFailure | None = None
    failure_remote_reason: str | None = None
    failure_message: str | None = None
    retry_attempts: int = 0
    retry_next_at: float | None = None
    retry_last_failure: TransferFailure | None = None
    started_at: float | None = None
    finished_at: float | None = None
    directory_override: str | None = None
    filename_override: str | None = None
    layout_dir: str | None = None
    incomplete_path: str | None = None
    partial_size: int | None = None
    finalisation: str | None = None
    local_path: str | None = None
    bytes_transferred: int = 0


_FIELD_ORDER: tuple[str, ...] = tuple(field.name for field in fields(StoredTransfer))

_UPSERT = (
    f"INSERT INTO transfers ({', '.join(_FIELD_ORDER)}) VALUES ({', '.join('?' * len(_FIELD_ORDER))}) "
    f"ON CONFLICT (id) DO UPDATE SET {', '.join(f'{name} = excluded.{name}' for name in _FIELD_ORDER if name != 'id')}"
)
_INSERT = (
    f"INSERT INTO transfers ({', '.join(name for name in _FIELD_ORDER if name != 'id')}) "
    f"VALUES ({', '.join('?' * (len(_FIELD_ORDER) - 1))})"
)
_SELECT = f"SELECT {', '.join(_FIELD_ORDER)} FROM transfers ORDER BY id"


_Outcomes: TypeAlias = list[int | UnicodeEncodeError]
"""The id of each new row, or why it cannot be stored"""

MAX_INTEGER: int = 2**63 - 1
"""The largest integer SQLite stores, a size of the protocol can be larger"""
_SIZE_FIELDS: tuple[str, ...] = ('size', 'partial_size', 'bytes_transferred')


class _Deleted:
    """A row that is to be deleted, queued like a row that is to be written"""


_DELETED = _Deleted()


class _Change:
    """One thing that is to be written

    ``waiter`` is set for a write-through. A change that is plain, has no
    waiter and is not durable, may still be replaced while it is queued
    """

    __slots__ = ('durable', 'key', 'row', 'seq', 'waiter')

    def __init__(
        self,
        key: int,
        row: StoredTransfer | _Deleted,
        durable: bool = False,
        waiter: asyncio.Future[None] | None = None,
    ) -> None:
        self.key: int = key
        self.row: StoredTransfer | _Deleted = row
        self.durable: bool = durable
        self.waiter: asyncio.Future[None] | None = waiter
        self.seq: int = 0
        """The order in which the change was asked for"""

    @property
    def plain(self) -> bool:
        return not self.durable and self.waiter is None


class TransferStore:
    """Reads and writes the transfers of a :class:`Database`

    The ids are those of an ``AUTOINCREMENT`` column: an id is never given
    out twice, also not after the newest transfer was deleted

    A failure of the database is raised as :class:`StoreError`, with the error
    of SQLite as its cause. What could not be written stays queued and is
    tried again by the next job
    """

    def __init__(self, database: Database) -> None:
        self._database: Database = database
        self._lock: threading.Lock = threading.Lock()
        self._queue: list[_Change] = []
        self._last: dict[int, _Change] = {}
        """The change that came last, for each transfer that is queued"""
        self._scheduled: bool = False
        self._asked: int = 0
        self._new: _NewRows | None = None
        """What the next insert joins, until the writer gets to it"""
        self._inserting: set[asyncio.Future[_Outcomes]] = set()
        """The inserts that are not over, also of callers that are gone"""

    @property
    def pending(self) -> int:
        """Changes that are queued and not committed yet"""
        with self._lock:
            return len(self._queue)

    async def load(self) -> list[StoredTransfer]:
        """Every stored transfer, by id"""
        return await self._database.write(_load)

    async def insert(self, transfer: StoredTransfer) -> StoredTransfer:
        """Store a new transfer, durably, and give it its id

        The id of ``transfer`` is ignored. A caller that is cancelled does not
        get the id, the row is deleted again then

        What waits for the writer at the same time is committed together, in
        the order that it was asked: a durable commit takes as long for one row
        as for hundreds
        """
        _check(transfer)
        future, index = self._join(_values(transfer)[1:])
        # The cleanup is a callback from the start, so it is always before the
        # ones of whoever waits for the insert to be over, like flush()
        left = _Left()
        future.add_done_callback(lambda future: self._clean_up(future, index, left))
        self._inserting.add(future)
        future.add_done_callback(self._inserting.discard)
        try:
            outcome = (await asyncio.shield(future))[index]
        except sqlite3.Error as exc:
            raise store_error(exc) from exc
        except asyncio.CancelledError:
            # Nobody gets the id: the row would be a transfer that nobody owns
            left.set()
            if future.done():
                self._clean_up(future, index, left)

            raise

        if isinstance(outcome, UnicodeEncodeError):
            raise outcome

        return replace(transfer, id=outcome)

    def _join(self, values: tuple[Any, ...]) -> tuple[asyncio.Future[_Outcomes], int]:
        """Add a row to the ones that wait for the writer

        :return: the outcomes of the rows, and which of them is this one
        """
        with self._lock:
            new = self._new
            if new is not None and new.future is not None:
                new.rows.append(values)
                return new.future, len(new.rows) - 1

            self._new = new = _NewRows(values)

        try:
            future = self._database.write_nowait(partial(self._insert_rows, new), durable=True)
        except BaseException:
            with self._lock:
                self._new = None

            raise

        new.future = future
        future.add_done_callback(_retrieved)
        return future, 0

    def _insert_rows(self, new: _NewRows, connection: sqlite3.Connection) -> _Outcomes:
        """In the writer, what is asked from here on goes in the next batch"""
        with self._lock:
            if self._new is new:
                self._new = None

        return [_insert(connection, values) for values in new.rows]

    @staticmethod
    def check(transfer: StoredTransfer) -> None:
        """Raise ``ValueError`` if :meth:`put` would refuse the row"""
        _check(transfer)

    def put(self, transfer: StoredTransfer) -> None:
        """Queue the row of a transfer, which replaces a plain change that is
        still queued for it
        """
        _check(transfer)
        self._add(_Change(transfer.id, transfer), merge=True)

    def delete(self, transfer_id: int) -> None:
        """Queue the removal of a transfer"""
        self._add(_Change(transfer_id, _DELETED), merge=True)

    async def write_through(self, transfer: StoredTransfer) -> None:
        """Store the row, and return when it is committed to disk

        :raise StoreError: it could not be written. It stays queued, as a
            durable change, and is tried again by the next job
        """
        _check(transfer)
        waiter: asyncio.Future[None] = asyncio.Future()
        waiter.add_done_callback(_retrieved)
        change = _Change(transfer.id, transfer, durable=True, waiter=waiter)
        try:
            self._add(change, merge=False)
        except BaseException:
            waiter.cancel()
            raise

        await asyncio.shield(waiter)

    async def flush(self) -> None:
        """Return when everything that was asked before is committed

        What could not be written before is tried again. An insert that is
        still running is waited for, so the row of a caller that left is
        deleted by what comes after

        :raise StoreError: something could not be written, it stays queued
        """
        if self._inserting:
            # The cleanup of an insert is a callback of its future, which is
            # added before this wait is, so it has run when this returns
            await asyncio.wait(tuple(self._inserting))

        with self._lock:
            until = self._asked

        # A durable change ends its transaction, so what was asked before may
        # take more than one job. The job that comes after the queue is
        # empty is the barrier: the job that took the last of it was
        # submitted before, so it is over when this one is
        settled = False
        while True:
            future = self._database.submit_nowait(self._job())
            future.add_done_callback(self._finished)
            try:
                await asyncio.shield(future)
            except _Failed as exc:
                translated = _translated(exc.cause)
                if translated is exc.cause:
                    raise translated from None

                raise translated from exc.cause
            except sqlite3.Error as exc:
                raise store_error(exc) from exc

            with self._lock:
                pending = any(change.seq <= until for change in self._queue)

            if pending:
                settled = False
            elif settled:
                return
            else:
                settled = True

    # Queueing

    def _add(self, change: _Change, *, merge: bool) -> None:
        """Queue a change, it is accepted or it is not there

        When the job that writes it cannot be submitted the change is taken
        out again, as it was queued or merged, and the error is raised. What
        a job took in the meantime is accepted and stays accepted
        """
        with self._lock:
            self._asked += 1
            change.seq = self._asked
            previous = self._last.get(change.key)
            merged = merge and previous is not None and previous.plain
            replaced = previous.row if previous is not None else None
            if merged:
                previous.row = change.row
            else:
                self._queue.append(change)
                self._last[change.key] = change

            schedule = not self._scheduled
            self._scheduled = True

        if schedule:
            try:
                self._schedule()

            except BaseException:
                if self._withdraw(change, previous, replaced, merged=merged):
                    raise

                logger.debug("write of change %d skipped : already being written", change.seq)

    def _withdraw(
        self, change: _Change, previous: _Change | None, replaced: StoredTransfer | _Deleted | None, *, merged: bool
    ) -> bool:
        """Take back what :meth:`_add` queued or merged

        :return: ``False`` when a job took it, it is not for the caller to
            take back
        """
        with self._lock:
            if merged:
                assert previous is not None and replaced is not None
                if not any(queued is previous for queued in self._queue) or previous.row is not change.row:
                    return False

                previous.row = replaced
                return True

            if not any(queued is change for queued in self._queue):
                return False

            self._queue = [queued for queued in self._queue if queued is not change]
            if previous is not None and any(queued is previous for queued in self._queue):
                self._last[change.key] = previous

            else:
                self._last.pop(change.key, None)

            return True

    def _schedule(self) -> None:
        """Queue the job that writes what is queued by the time it runs"""
        try:
            future = self._database.submit_nowait(self._job())
        except BaseException:
            with self._lock:
                self._scheduled = False
            raise

        future.add_done_callback(self._finished)

    def _job(self) -> Callable[[sqlite3.Connection], list[asyncio.Future[None]]]:
        """The job for the writer

        It runs in the writer, which makes it the one place where taking,
        writing and putting back are in order. Its result, on the loop, is
        the waiters to answer
        """

        def job(connection: sqlite3.Connection) -> list[asyncio.Future[None]]:
            batch = self._take()
            if not batch:
                return []

            durable = any(change.durable for change in batch)
            try:
                transaction(connection, partial(_apply, batch=batch), durable=durable)
            except BaseException as exc:
                # Before the next job takes anything, so what is queued now
                # is newer than all of this and stays after it
                waiters = self._put_back(batch)
                raise _Failed(exc, waiters) from exc

            return [change.waiter for change in batch if change.waiter is not None]

        return job

    def _take(self) -> list[_Change]:
        """What is written in the next transaction: the changes in order, up to
        and including the first durable one, so nothing that was asked after
        it can be committed with it
        """
        with self._lock:
            end = len(self._queue)
            for index, change in enumerate(self._queue):
                if change.durable:
                    end = index + 1
                    break

            batch, self._queue = self._queue[:end], self._queue[end:]
            self._last = {change.key: change for change in self._queue}
            self._scheduled = False
            return batch

    def _put_back(self, batch: list[_Change]) -> list[asyncio.Future[None]]:
        """The failed changes go in front, and their waiters are handed over:
        a change that stays queued has no waiter any more
        """
        waiters = []
        for change in batch:
            if change.waiter is not None:
                waiters.append(change.waiter)
                change.waiter = None

        with self._lock:
            last = {change.key: change for change in batch}
            last.update(self._last)
            self._queue = batch + self._queue
            self._last = last

        return waiters

    def _finished(self, future: asyncio.Future[list[asyncio.Future[None]]]) -> None:
        """On the loop: the job is over"""
        if future.cancelled():
            self._fail_waiters(RuntimeError("the database was closed before the change was written"))
            return

        error = future.exception()
        if error is None:
            for waiter in future.result():
                if not waiter.done():
                    waiter.set_result(None)

            self._continue()
            return

        if isinstance(error, _Failed):
            logger.error("failed to store transfer changes, retrying", exc_info=error.cause)
            for waiter in error.waiters:
                if not waiter.done():
                    waiter.set_exception(_translated(error.cause))

            # What was asked after the failed change waits for a job that is
            # not scheduled: the changes stay queued, and are written with the
            # next change, but nobody may wait for them
            self._fail_waiters(error.cause)
            return

        # The job did not run: the writer died or was closed. Nothing will
        # write what is queued, so nobody may wait for it
        logger.error("failed to write transfer changes", exc_info=error)
        self._fail_waiters(error)
        with self._lock:
            self._scheduled = False

    def _continue(self) -> None:
        """What was left after a durable change is written by a job of its own,
        so the caller of the durable change is answered when it is committed
        and not when everything after it is
        """
        with self._lock:
            more = bool(self._queue) and not self._scheduled
            if more:
                self._scheduled = True

        if more:
            try:
                self._schedule()
            except RuntimeError:
                logger.warning("database is closed, %d transfer changes remain queued", len(self._queue))

    def _fail_waiters(self, error: BaseException) -> None:
        with self._lock:
            waiters = [change.waiter for change in self._queue if change.waiter is not None]
            for change in self._queue:
                change.waiter = None

        for waiter in waiters:
            if not waiter.done():
                waiter.set_exception(_translated(error))

    def _clean_up(self, future: asyncio.Future[_Outcomes], index: int, left: _Left) -> None:
        """On the loop: delete the row of an insert, if the caller is gone"""
        if left.done or not left.left:
            return

        left.done = True
        self._delete_orphan(future, index)

    def _delete_orphan(self, future: asyncio.Future[_Outcomes], index: int) -> None:
        """On the loop: a row was inserted for a caller that is gone"""
        if future.cancelled() or future.exception() is not None:
            return

        outcome = future.result()[index]
        if isinstance(outcome, UnicodeEncodeError):
            return

        try:
            self.delete(outcome)
        except RuntimeError:
            logger.warning("transfer %d was stored after its request was cancelled", outcome)


class _NewRows:
    """New transfers that are committed together"""

    __slots__ = ('future', 'rows')

    def __init__(self, first: tuple[Any, ...]) -> None:
        self.rows: list[tuple[Any, ...]] = [first]
        self.future: asyncio.Future[_Outcomes] | None = None
        """The outcomes, once the writer is asked"""


class _Left:
    """Whether the caller of an insert left before it was over"""

    __slots__ = ('done', 'left')

    def __init__(self) -> None:
        self.left: bool = False
        self.done: bool = False
        """The row is dealt with"""

    def set(self) -> None:
        self.left = True


class _Failed(Exception):
    """A write that failed, with the waiters of the changes put back"""

    def __init__(self, cause: BaseException, waiters: list[asyncio.Future[None]]) -> None:
        super().__init__(str(cause))
        self.cause: BaseException = cause
        self.waiters: list[asyncio.Future[None]] = waiters


def _translated(error: BaseException) -> BaseException:
    """What a caller gets for a failure of the database"""
    if isinstance(error, sqlite3.Error):
        translated = store_error(error)
        translated.__cause__ = error
        return translated

    return error


def _check(transfer: StoredTransfer) -> None:
    """A size of the protocol can be larger than SQLite stores: one such row
    would fail the whole batch it is written with
    """
    for name in _SIZE_FIELDS:
        value = getattr(transfer, name)
        if value is not None and not 0 <= value <= MAX_INTEGER:
            raise ValueError(f"{name} {value} cannot be stored")


def _apply(connection: sqlite3.Connection, batch: list[_Change]) -> None:
    """In the order they were asked"""
    for change in batch:
        if isinstance(change.row, StoredTransfer):
            connection.execute(_UPSERT, _values(change.row))
        else:
            connection.execute("DELETE FROM transfers WHERE id = ?", (change.key,))


def _insert(connection: sqlite3.Connection, values: tuple[Any, ...]) -> int | UnicodeEncodeError:
    """
    :return: the id, or why this row alone cannot be stored: the others that
        it is committed with have nothing to do with it
    """
    try:
        cursor = connection.execute(_INSERT, values)
    except UnicodeEncodeError as exc:
        return exc

    assert cursor.lastrowid is not None
    return cursor.lastrowid


def _values(change: StoredTransfer | Any) -> tuple[Any, ...]:
    return tuple(_plain(value) for value in astuple(change))


def _plain(value: Any) -> Any:
    """The enums are stored as their value"""
    return getattr(value, 'value', value)


def _load(connection: sqlite3.Connection) -> list[StoredTransfer]:
    transfers = []
    for row in connection.execute(_SELECT):
        values = dict(zip(_FIELD_ORDER, row, strict=True))
        values['direction'] = TransferDirection(values['direction'])
        values['state'] = TransferState(values['state'])
        for name in ('failure', 'retry_last_failure'):
            if values[name] is not None:
                values[name] = TransferFailure(values[name])
        transfers.append(StoredTransfer(**values))

    return transfers


def _retrieved(future: asyncio.Future[Any]) -> None:
    if not future.cancelled():
        future.exception()
