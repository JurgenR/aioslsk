"""The transfer rows"""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import replace
from pathlib import Path
import random
import sqlite3
import threading
from typing import Any

import pytest
import pytest_asyncio

from aioslsk._model.enums import TransferDirection, TransferFailure, TransferState
from aioslsk._model.errors import StoreError
from aioslsk._store import transfer_store
from aioslsk._store.db import Database
from aioslsk._store.transfer_store import MAX_INTEGER, StoredTransfer, TransferStore, _load
from aioslsk._util.config_view import ConfigView
from tests.waiting import eventually, let_the_loop_run


def make(username: str = 'alice', remote_path: str = '@@a\\x.flac', **fields) -> StoredTransfer:
    return StoredTransfer(
        id=0,
        direction=TransferDirection.DOWNLOAD,
        username=username,
        remote_path=remote_path,
        created_at=1000.0,
        **fields,
    )


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(ConfigView.fixed(tmp_path / 'data'))
    await database.open()
    yield database
    await database.close()


@pytest.fixture
def store(database: Database) -> TransferStore:
    return TransferStore(database)


class Gate:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self, connection: sqlite3.Connection) -> None:
        self.started.set()
        assert self.release.wait(10)


async def hold_writer(database: Database) -> tuple[Gate, asyncio.Future[None]]:
    gate = Gate()
    future = database.write_nowait(gate)
    await asyncio.get_running_loop().run_in_executor(None, gate.started.wait, 10)
    return gate, future


class Writes:
    """Stands between the store and SQLite, sees every batch, can fail one"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.batches: list[list[tuple[int, Any]]] = []
        self.synchronous: list[int] = []
        self.failures: list[Callable[[], None] | None] = []
        """One entry for each upcoming batch: what to do before it is written"""
        self._original = transfer_store._apply
        monkeypatch.setattr(transfer_store, '_apply', self)

    def __call__(self, connection: sqlite3.Connection, batch: list[Any]) -> None:
        self.batches.append([(change.key, change.row) for change in batch])
        self.synchronous.append(connection.execute("PRAGMA synchronous").fetchone()[0])
        if self.failures:
            action = self.failures.pop(0)
            if action is not None:
                action()

        self._original(connection, batch)

    @staticmethod
    def fail_action(message: str = "disk I/O error") -> Callable[[], None]:
        def fail() -> None:
            raise sqlite3.OperationalError(message)

        return fail

    def fail_next(self, *, message: str = "disk I/O error") -> None:
        self.failures.append(self.fail_action(message))

    def pause_next(self) -> tuple[threading.Event, threading.Event]:
        """The next batch waits, and then goes on"""
        entered, release = threading.Event(), threading.Event()

        def pause() -> None:
            entered.set()
            assert release.wait(10)

        self.failures.append(pause)
        return entered, release

    def block_next(self) -> tuple[threading.Event, threading.Event]:
        """The next batch waits, and then fails"""
        entered, release = threading.Event(), threading.Event()

        def block() -> None:
            entered.set()
            assert release.wait(10)
            raise sqlite3.OperationalError("disk I/O error")

        self.failures.append(block)
        return entered, release


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> Writes:
    return Writes(monkeypatch)


async def committed(database: Database) -> list[StoredTransfer]:
    """What is committed, read without passing the writer"""
    return await database.read_search(_load)


class TestInsert:
    async def test_the_ids_count_up_from_one(self, store: TransferStore):
        first = await store.insert(make())
        second = await store.insert(make(remote_path='b'))

        assert (first.id, second.id) == (1, 2)

    async def test_the_given_id_is_ignored(self, store: TransferStore):
        stored = await store.insert(replace(make(), id=99))

        assert stored.id == 1

    async def test_an_id_is_never_used_again_after_the_newest_was_deleted(self, store: TransferStore):
        """Regression: handles and file names depend on an id staying unique"""
        await store.insert(make())
        newest = await store.insert(make(remote_path='b'))
        store.delete(newest.id)
        await store.flush()

        again = await store.insert(make(remote_path='c'))

        assert again.id == newest.id + 1

    async def test_the_ids_are_not_used_again_after_a_restart(self, tmp_path: Path):
        first = Database(ConfigView.fixed(tmp_path))
        await first.open()
        store = TransferStore(first)
        newest = await store.insert(make())
        store.delete(newest.id)
        await store.flush()
        await first.close()

        second = Database(ConfigView.fixed(tmp_path))
        await second.open()
        try:
            assert (await TransferStore(second).insert(make())).id == newest.id + 1
        finally:
            await second.close()

    async def test_an_insert_is_durable(self, database: Database, store: TransferStore):
        levels: list[int] = []
        original = database.write_nowait

        def spy(fn, *, durable=False, bulk=False):
            levels.append(durable)
            return original(fn, durable=durable, bulk=bulk)

        database.write_nowait = spy  # type: ignore[method-assign]

        await store.insert(make())

        assert levels == [True]

    async def test_a_caller_that_is_cancelled_leaves_no_transfer_behind(self, database: Database, store: TransferStore):
        gate, blocker = await hold_writer(database)
        inserting = asyncio.ensure_future(store.insert(make()))
        await let_the_loop_run()

        inserting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await inserting
        gate.release.set()
        await blocker
        await eventually(lambda: store.pending == 1 or not asyncio.get_running_loop().is_closed())
        await store.flush()

        assert await store.load() == []

    async def test_flushing_deletes_the_row_of_a_caller_that_left(self, tmp_path: Path):
        # What the client does when it stops: flush, then close
        database = Database(ConfigView.fixed(tmp_path / 'data'))
        await database.open()
        store = TransferStore(database)
        gate, blocker = await hold_writer(database)
        inserting = asyncio.ensure_future(store.insert(make()))
        await let_the_loop_run()
        inserting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await inserting

        flushing = asyncio.ensure_future(store.flush())
        await let_the_loop_run()
        gate.release.set()
        await blocker
        await flushing
        await database.close()

        reopened = Database(ConfigView.fixed(tmp_path / 'data'))
        await reopened.open()
        try:
            assert await TransferStore(reopened).load() == []
        finally:
            await reopened.close()

    async def test_a_caller_that_leaves_while_flushing_is_cleaned_up_too(
        self, database: Database, store: TransferStore
    ):
        gate, blocker = await hold_writer(database)
        inserting = asyncio.ensure_future(store.insert(make()))
        await let_the_loop_run()
        flushing = asyncio.ensure_future(store.flush())
        await let_the_loop_run()

        inserting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await inserting
        gate.release.set()
        await blocker
        await flushing

        assert [t.id for t in await committed(database)] == []

    async def test_a_caller_that_leaves_after_the_insert_is_over_is_cleaned_up(
        self, database: Database, store: TransferStore
    ):
        inserting = asyncio.ensure_future(store.insert(make()))
        await let_the_loop_run(1)
        inserting.cancel()
        await asyncio.gather(inserting, return_exceptions=True)

        await store.flush()

        assert await store.load() == []

    async def test_inserts_that_wait_are_committed_together(self, database: Database, store: TransferStore):
        """A durable commit takes tens of milliseconds on a hard disk"""
        gate, blocker = await hold_writer(database)
        jobs: list[bool] = []
        original = database.write_nowait

        def spy(fn, *, durable=False, bulk=False):
            jobs.append(durable)
            return original(fn, durable=durable, bulk=bulk)

        database.write_nowait = spy  # type: ignore[method-assign]
        inserting = [asyncio.ensure_future(store.insert(make(remote_path=str(index)))) for index in range(5)]
        await let_the_loop_run()
        gate.release.set()
        await blocker

        stored = await asyncio.gather(*inserting)
        last = await store.insert(make(remote_path='later'))

        assert jobs == [True, True]
        assert [row.remote_path for row in stored] == ['0', '1', '2', '3', '4']
        assert await committed(database) == [*stored, last]

    async def test_a_caller_that_leaves_takes_only_its_own_row(self, database: Database, store: TransferStore):
        gate, blocker = await hold_writer(database)
        inserting = [asyncio.ensure_future(store.insert(make(remote_path=str(index)))) for index in range(3)]
        await let_the_loop_run()
        inserting[1].cancel()
        await let_the_loop_run()
        gate.release.set()
        await blocker

        await asyncio.gather(*inserting, return_exceptions=True)
        await store.flush()

        assert [row.remote_path for row in await store.load()] == ['0', '2']

    async def test_a_name_that_cannot_be_stored_fails_alone(self, database: Database, store: TransferStore):
        gate, blocker = await hold_writer(database)
        names = ['a', 'b\ud800', 'c']
        inserting = [asyncio.ensure_future(store.insert(make(remote_path=name))) for name in names]
        await let_the_loop_run()
        gate.release.set()
        await blocker

        first, second, third = await asyncio.gather(*inserting, return_exceptions=True)

        assert isinstance(second, UnicodeEncodeError)
        assert await store.load() == [first, third]

    async def test_a_failure_of_the_database_is_for_all_of_them(
        self, database: Database, store: TransferStore, monkeypatch: pytest.MonkeyPatch
    ):
        def fail(connection: sqlite3.Connection, values: object) -> int:
            raise sqlite3.OperationalError('disk I/O error')

        with monkeypatch.context() as patch:
            patch.setattr(transfer_store, '_insert', fail)
            outcomes = await asyncio.gather(
                *(store.insert(make(remote_path=name)) for name in 'ab'), return_exceptions=True
            )

        assert [type(outcome) for outcome in outcomes] == [StoreError, StoreError]
        assert (await store.insert(make())).id
        assert len(await store.load()) == 1

    async def test_a_size_that_sqlite_cannot_store_is_refused(self, store: TransferStore):
        with pytest.raises(ValueError, match='size'):
            await store.insert(make(size=MAX_INTEGER + 1))

        assert await store.load() == []


class TestLoad:
    async def test_every_field_comes_back(self, store: TransferStore):
        full = make(
            state=TransferState.FAILED,
            size=123456,
            failure=TransferFailure.REMOTE_REJECTED,
            failure_remote_reason='File not shared.',
            failure_message='no',
            retry_attempts=3,
            retry_next_at=2000.5,
            retry_last_failure=TransferFailure.INTERRUPTED,
            started_at=1001.0,
            finished_at=1002.0,
            directory_override='/music',
            filename_override='x.flac',
            layout_dir='Album',
            incomplete_path='/d/.incomplete/abc123-1-x.flac',
            partial_size=123456,
            finalisation='{"phase": "COPYING"}',
            local_path='/d/x.flac',
        )
        stored = await store.insert(full)

        assert await store.load() == [stored]

    async def test_the_largest_size_is_stored(self, store: TransferStore):
        stored = await store.insert(make(size=MAX_INTEGER))

        assert await store.load() == [stored]

    async def test_the_defaults_come_back(self, store: TransferStore):
        stored = await store.insert(make())

        (loaded,) = await store.load()

        assert loaded == stored
        assert loaded.state is TransferState.QUEUED
        assert loaded.failure is None and loaded.size is None

    async def test_the_order_is_by_id(self, store: TransferStore):
        for name in 'bca':
            await store.insert(make(remote_path=name))

        assert [t.remote_path for t in await store.load()] == ['b', 'c', 'a']

    async def test_both_directions(self, store: TransferStore):
        await store.insert(replace(make(), direction=TransferDirection.UPLOAD))

        (loaded,) = await store.load()

        assert loaded.direction is TransferDirection.UPLOAD

    async def test_text_that_is_not_ascii(self, store: TransferStore):
        stored = await store.insert(make(username='jürgen', remote_path='@@m\\日本語\\é.flac'))

        assert (await store.load()) == [stored]


class TestPut:
    async def test_a_row_is_written_behind(self, database: Database, store: TransferStore):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)

        store.put(replace(stored, state=TransferState.PAUSED))

        assert store.pending == 1
        assert (await committed(database))[0].state is TransferState.QUEUED  # not written yet
        gate.release.set()
        await blocker
        await store.flush()
        assert store.pending == 0
        assert (await store.load())[0].state is TransferState.PAUSED

    async def test_the_latest_state_wins(self, database: Database, store: TransferStore, writes: Writes):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)

        for state in (TransferState.CONNECTING, TransferState.TRANSFERRING, TransferState.PAUSED):
            store.put(replace(stored, state=state))
        assert store.pending == 1
        gate.release.set()
        await blocker
        await store.flush()

        assert [len(batch) for batch in writes.batches] == [1]  # one change, in one batch
        assert (await store.load())[0].state is TransferState.PAUSED

    async def test_several_transfers_are_one_transaction(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        rows = [await store.insert(make(remote_path=str(i))) for i in range(5)]
        gate, blocker = await hold_writer(database)

        for row in rows:
            store.put(replace(row, state=TransferState.PAUSED))
        gate.release.set()
        await blocker
        await store.flush()

        assert [len(batch) for batch in writes.batches] == [5]
        assert all(t.state is TransferState.PAUSED for t in await store.load())

    async def test_the_loop_does_not_wait_for_a_put(self, database: Database, store: TransferStore):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)

        store.put(replace(stored, state=TransferState.PAUSED))  # returns although the writer is busy

        gate.release.set()
        await blocker
        await store.flush()

    async def test_a_size_that_sqlite_cannot_store_is_refused_before_it_is_queued(self, store: TransferStore):
        stored = await store.insert(make())

        with pytest.raises(ValueError, match='partial_size'):
            store.put(replace(stored, partial_size=2**63))

        assert store.pending == 0


def refuse_submission(database: Database, monkeypatch: pytest.MonkeyPatch, *, times: int = 1) -> list[int]:
    """The next submissions of a job are refused, as by a writer that is
    closing. The list has what was refused
    """
    original = database.submit_nowait
    refused: list[int] = []

    def submit(*args: Any, **kwargs: Any) -> Any:
        if len(refused) < times:
            refused.append(1)
            raise RuntimeError("the writer is closing")

        return original(*args, **kwargs)

    monkeypatch.setattr(database, 'submit_nowait', submit)
    return refused


class TestAdmission:
    """A change that is refused is not kept, one that is accepted is"""

    async def test_a_refused_put_is_not_written_later(
        self, database: Database, store: TransferStore, monkeypatch: pytest.MonkeyPatch
    ):
        stored = await store.insert(make())
        refused = refuse_submission(database, monkeypatch)

        with pytest.raises(RuntimeError):
            store.put(replace(stored, state=TransferState.CONNECTING))

        assert refused and store.pending == 0
        await store.flush()
        assert [row.state for row in await committed(database)] == [TransferState.QUEUED]

    async def test_the_next_put_is_written_after_a_refusal(
        self, database: Database, store: TransferStore, monkeypatch: pytest.MonkeyPatch
    ):
        stored = await store.insert(make())
        refuse_submission(database, monkeypatch)
        with pytest.raises(RuntimeError):
            store.put(replace(stored, state=TransferState.CONNECTING))

        store.put(replace(stored, state=TransferState.PAUSED))
        await store.flush()

        assert [row.state for row in await committed(database)] == [TransferState.PAUSED]

    async def test_a_refused_put_leaves_the_row_it_was_merged_into(
        self, database: Database, store: TransferStore, writes: Writes, monkeypatch: pytest.MonkeyPatch
    ):
        stored = await store.insert(make())
        writes.fail_next()
        store.put(replace(stored, state=TransferState.PAUSED))
        await eventually(lambda: len(writes.batches) == 1)
        # The writer puts the change back in its own thread, after the failure
        await eventually(lambda: store.pending == 1)  # stays queued, nothing is scheduled for it
        await let_the_loop_run()
        refuse_submission(database, monkeypatch)

        with pytest.raises(RuntimeError):
            store.put(replace(stored, state=TransferState.CONNECTING))

        assert store.pending == 1
        await store.flush()
        assert [row.state for row in await committed(database)] == [TransferState.PAUSED]

    async def test_a_refused_put_leaves_what_was_queued_before_it(
        self, database: Database, store: TransferStore, writes: Writes, monkeypatch: pytest.MonkeyPatch
    ):
        first = await store.insert(make())
        second = await store.insert(make(remote_path='b'))
        writes.fail_next()
        store.put(replace(first, state=TransferState.PAUSED))
        await eventually(lambda: len(writes.batches) == 1)
        # The writer puts the change back in its own thread, after the failure
        await eventually(lambda: store.pending == 1)
        await let_the_loop_run()
        refuse_submission(database, monkeypatch)

        with pytest.raises(RuntimeError):
            store.put(replace(second, state=TransferState.PAUSED))

        assert store.pending == 1
        await store.flush()
        assert sorted(row.state.name for row in await committed(database)) == ['PAUSED', 'QUEUED']

    async def test_a_refused_delete_is_not_written_later(
        self, database: Database, store: TransferStore, monkeypatch: pytest.MonkeyPatch
    ):
        stored = await store.insert(make())
        refuse_submission(database, monkeypatch)

        with pytest.raises(RuntimeError):
            store.delete(stored.id)

        await store.flush()
        assert len(await committed(database)) == 1

    async def test_a_refused_write_through_is_not_written_later(
        self, database: Database, store: TransferStore, monkeypatch: pytest.MonkeyPatch
    ):
        stored = await store.insert(make())
        refuse_submission(database, monkeypatch)

        with pytest.raises(RuntimeError):
            await store.write_through(replace(stored, state=TransferState.CONNECTING))

        assert store.pending == 0
        await store.flush()
        assert [row.state for row in await committed(database)] == [TransferState.QUEUED]

    async def test_a_change_that_a_running_job_took_is_accepted(
        self, database: Database, store: TransferStore, monkeypatch: pytest.MonkeyPatch
    ):
        stored = await store.insert(make())
        original = database.submit_nowait
        taken: list[int] = []

        def submit(*args: Any, **kwargs: Any) -> Any:
            if not taken:
                # A job of a flush that was running had it
                taken.append(len(store._take()))
                raise RuntimeError("the writer is closing")

            return original(*args, **kwargs)

        monkeypatch.setattr(database, 'submit_nowait', submit)

        store.put(replace(stored, state=TransferState.CONNECTING))  # does not raise

        assert taken == [1]


class TestDelete:
    async def test_a_deleted_transfer_is_gone(self, store: TransferStore):
        stored = await store.insert(make())

        store.delete(stored.id)
        await store.flush()

        assert await store.load() == []

    async def test_a_put_that_was_queued_is_replaced_by_the_delete(self, database: Database, store: TransferStore):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)

        store.put(replace(stored, state=TransferState.PAUSED))
        store.delete(stored.id)
        gate.release.set()
        await blocker
        await store.flush()

        assert await store.load() == []

    async def test_deleting_what_does_not_exist_is_fine(self, store: TransferStore):
        store.delete(42)
        await store.flush()

    async def test_a_put_after_a_delete_is_written_after_it(self, database: Database, store: TransferStore):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)

        store.delete(stored.id)
        store.put(replace(stored, state=TransferState.PAUSED))
        gate.release.set()
        await blocker
        await store.flush()

        assert [t.state for t in await store.load()] == [TransferState.PAUSED]


class TestWriteThrough:
    async def test_it_returns_when_the_row_is_committed(self, database: Database, store: TransferStore):
        stored = await store.insert(make())

        await store.write_through(replace(stored, incomplete_path='/x', partial_size=10))

        row = (await committed(database))[0]
        assert (row.incomplete_path, row.partial_size) == ('/x', 10)

    async def test_the_commit_is_durable(self, store: TransferStore, writes: Writes):
        stored = await store.insert(make())

        await store.write_through(replace(stored, partial_size=1))
        store.put(replace(stored, partial_size=2))
        await store.flush()

        assert writes.synchronous == [2, 1]  # FULL for the write through, NORMAL for the put

    async def test_the_row_that_was_given_is_committed_and_not_a_later_one(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        """Regression: a write-through was merged into a later change"""
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)

        waiting = asyncio.ensure_future(store.write_through(replace(stored, partial_size=1)))
        await let_the_loop_run()
        store.put(replace(stored, partial_size=2))
        gate.release.set()
        await blocker
        await waiting
        await store.flush()

        # Both were written in the order they were given, and the write
        # through was committed before the put was written
        assert [[row.partial_size for _, row in batch] for batch in writes.batches] == [[1], [2]]
        assert writes.synchronous == [2, 1]
        assert (await store.load())[0].partial_size == 2

    async def test_what_is_committed_when_it_returns_is_the_row_that_was_given(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)
        writes.failures.append(None)  # the write through is written as it is
        entered, release = writes.pause_next()

        waiting = asyncio.ensure_future(store.write_through(replace(stored, incomplete_path='/intent', partial_size=7)))
        await let_the_loop_run()
        store.put(replace(stored, incomplete_path='/other', partial_size=9))
        gate.release.set()
        await blocker
        await waiting

        # The later change is held back in its own transaction, which has not
        # been committed
        assert await asyncio.get_running_loop().run_in_executor(None, entered.wait, 10)
        assert [(t.incomplete_path, t.partial_size) for t in await committed(database)] == [('/intent', 7)]
        release.set()
        await store.flush()
        assert [(t.incomplete_path, t.partial_size) for t in await committed(database)] == [('/other', 9)]

    async def test_two_write_throughs_of_one_transfer_are_two_commits(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)
        first = asyncio.ensure_future(store.write_through(replace(stored, partial_size=1)))
        second = asyncio.ensure_future(store.write_through(replace(stored, partial_size=2)))
        await let_the_loop_run()
        gate.release.set()
        await blocker
        await asyncio.gather(first, second)

        assert [[row.partial_size for _, row in batch] for batch in writes.batches] == [[1], [2]]
        assert writes.synchronous == [2, 2]

    async def test_a_delete_after_it_does_not_take_its_place_in_the_commit(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)
        waiting = asyncio.ensure_future(store.write_through(replace(stored, partial_size=1)))
        await let_the_loop_run()
        store.delete(stored.id)
        gate.release.set()
        await blocker
        await waiting
        await store.flush()

        assert writes.batches[0][0][1].partial_size == 1
        assert len(writes.batches) == 2
        assert await store.load() == []

    async def test_a_failed_write_through_stays_in_front_of_what_came_after(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)
        writes.fail_next()
        waiting = asyncio.ensure_future(store.write_through(replace(stored, partial_size=1)))
        await let_the_loop_run()
        store.put(replace(stored, partial_size=2))
        gate.release.set()
        await blocker

        with pytest.raises(StoreError):
            await waiting
        await store.flush()

        assert [[row.partial_size for _, row in batch] for batch in writes.batches] == [[1], [1], [2]]
        assert writes.synchronous == [2, 2, 1]
        assert (await store.load())[0].partial_size == 2

    async def test_a_failed_write_through_does_not_strand_the_ones_after_it(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        first, second = await store.insert(make()), await store.insert(make(remote_path='b'))
        gate, blocker = await hold_writer(database)
        writes.fail_next()
        one = asyncio.ensure_future(store.write_through(replace(first, partial_size=1)))
        two = asyncio.ensure_future(store.write_through(replace(second, partial_size=2)))
        await let_the_loop_run()
        gate.release.set()
        await blocker

        # Nobody flushes: each caller is answered by itself
        with pytest.raises(StoreError):
            await asyncio.wait_for(one, 5)
        with pytest.raises(StoreError):
            await asyncio.wait_for(two, 5)

        # The changes were not thrown away, and are written with the next one
        await store.flush()
        rows = {t.remote_path: t.partial_size for t in await store.load()}
        assert rows == {'@@a\\x.flac': 1, 'b': 2}

    async def test_what_was_committed_before_a_failure_is_answered(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        first, second = await store.insert(make()), await store.insert(make(remote_path='b'))
        gate, blocker = await hold_writer(database)
        writes.failures.extend([None, writes.fail_action()])
        one = asyncio.ensure_future(store.write_through(replace(first, partial_size=1)))
        two = asyncio.ensure_future(store.write_through(replace(second, partial_size=2)))
        await let_the_loop_run()
        gate.release.set()
        await blocker

        await one
        with pytest.raises(StoreError):
            await two
        assert {t.remote_path: t.partial_size for t in await committed(database)}['@@a\\x.flac'] == 1

    async def test_a_put_before_it_is_not_merged_either(self, database: Database, store: TransferStore, writes: Writes):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)

        store.put(replace(stored, partial_size=1))
        waiting = asyncio.ensure_future(store.write_through(replace(stored, partial_size=2)))
        await let_the_loop_run()
        gate.release.set()
        await blocker
        await waiting

        assert [[row.partial_size for _, row in batch] for batch in writes.batches] == [[1, 2]]

    async def test_other_transfers_share_the_durable_commit(self, database: Database, store: TransferStore):
        first, second = await store.insert(make()), await store.insert(make(remote_path='b'))
        gate, blocker = await hold_writer(database)
        waiting = asyncio.ensure_future(store.write_through(replace(first, partial_size=1)))
        store.put(replace(second, partial_size=2))
        await let_the_loop_run()

        assert not waiting.done()
        gate.release.set()
        await blocker
        await waiting

        rows = {t.remote_path: t.partial_size for t in await committed(database)}
        assert rows == {'@@a\\x.flac': 1, 'b': 2}

    async def test_the_caller_that_leaves_does_not_stop_the_write(self, database: Database, store: TransferStore):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)
        waiting = asyncio.ensure_future(store.write_through(replace(stored, partial_size=7)))
        await let_the_loop_run()

        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        gate.release.set()
        await blocker
        await store.flush()

        assert (await store.load())[0].partial_size == 7


class TestFailing:
    async def test_a_failed_write_through_raises_a_store_error_with_the_cause(
        self, store: TransferStore, writes: Writes
    ):
        stored = await store.insert(make())
        writes.fail_next()

        with pytest.raises(StoreError) as raised:
            await store.write_through(replace(stored, partial_size=5))

        assert isinstance(raised.value.__cause__, sqlite3.OperationalError)
        assert store.pending == 1  # kept

    async def test_a_failed_write_through_is_tried_again_as_durable(self, store: TransferStore, writes: Writes):
        stored = await store.insert(make())
        writes.fail_next()
        with pytest.raises(StoreError):
            await store.write_through(replace(stored, partial_size=5))

        await store.flush()

        assert writes.synchronous == [2, 2]
        assert (await store.load())[0].partial_size == 5

    async def test_the_failure_is_logged(self, store: TransferStore, writes: Writes, caplog: pytest.LogCaptureFixture):
        stored = await store.insert(make())
        writes.fail_next()

        with pytest.raises(StoreError):
            await store.write_through(replace(stored, partial_size=5))

        assert any('failed' in record.getMessage() for record in caplog.records)

    async def test_a_failed_write_is_not_written_over_a_newer_one(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        """Regression: the old state was queued again after the new was written"""
        stored = await store.insert(make())
        entered, release = writes.block_next()

        store.put(replace(stored, partial_size=1))
        await asyncio.get_running_loop().run_in_executor(None, entered.wait, 10)
        store.put(replace(stored, partial_size=2))  # the first is being written, and will fail
        release.set()
        await store.flush()

        assert (await committed(database))[0].partial_size == 2
        assert store.pending == 0
        # What was written after the failure: the old change, then the new one
        assert [[row.partial_size for _, row in batch] for batch in writes.batches[1:]] == [[1, 2]]

    async def test_a_failed_delete_is_not_replayed_over_a_newer_put(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        stored = await store.insert(make())
        entered, release = writes.block_next()

        store.delete(stored.id)
        await asyncio.get_running_loop().run_in_executor(None, entered.wait, 10)
        store.put(replace(stored, partial_size=3))
        release.set()
        await store.flush()

        assert [t.partial_size for t in await committed(database)] == [3]

    async def test_a_failed_put_is_not_replayed_over_a_newer_delete(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        stored = await store.insert(make())
        entered, release = writes.block_next()

        store.put(replace(stored, partial_size=3))
        await asyncio.get_running_loop().run_in_executor(None, entered.wait, 10)
        store.delete(stored.id)
        release.set()
        await store.flush()

        assert await committed(database) == []

    async def test_a_put_after_a_failure_replaces_the_one_that_was_put_back(self, store: TransferStore, writes: Writes):
        stored = await store.insert(make())
        writes.fail_next()
        store.put(replace(stored, partial_size=1))
        await eventually(lambda: len(writes.batches) == 1)
        await let_the_loop_run()

        store.put(replace(stored, partial_size=2))
        await store.flush()

        assert store.pending == 0
        assert (await store.load())[0].partial_size == 2

    async def test_flush_raises_when_it_cannot_write_and_keeps_the_changes(self, store: TransferStore, writes: Writes):
        stored = await store.insert(make())
        gate_writes = writes
        gate_writes.fail_next()
        gate_writes.fail_next()
        store.put(replace(stored, partial_size=1))

        with pytest.raises(StoreError) as raised:
            await store.flush()

        assert isinstance(raised.value.__cause__, sqlite3.OperationalError)
        assert store.pending == 1
        assert (await store.load())[0].partial_size is None

    async def test_flush_writes_what_failed_before_when_it_can(self, store: TransferStore, writes: Writes):
        stored = await store.insert(make())
        writes.fail_next()
        store.put(replace(stored, partial_size=1))
        await eventually(lambda: len(writes.batches) == 1)
        # The writer thread puts the batch back after the failure, which
        # takes a moment longer than the failed write itself
        await eventually(lambda: store.pending == 1)

        await store.flush()

        assert store.pending == 0
        assert (await store.load())[0].partial_size == 1

    async def test_flush_with_nothing_queued_is_a_barrier_that_succeeds(self, store: TransferStore):
        await store.flush()

    async def test_a_write_through_in_a_failed_flush_gets_the_failure(
        self, database: Database, store: TransferStore, writes: Writes
    ):
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)
        waiting = asyncio.ensure_future(store.write_through(replace(stored, partial_size=1)))
        await let_the_loop_run()
        writes.fail_next()
        writes.fail_next()  # the write through, then the flush that tries again
        flushing = asyncio.ensure_future(store.flush())
        gate.release.set()
        await blocker

        with pytest.raises(StoreError):
            await flushing
        # The write through failed first, and stays queued for the flush
        with pytest.raises(StoreError):
            await waiting
        assert store.pending == 1


class TestWriterFailure:
    async def test_a_write_through_does_not_wait_for_a_writer_that_died(self, tmp_path: Path):
        failures: list[BaseException] = []
        database = Database(ConfigView.fixed(tmp_path), on_failure=failures.append)
        await database.open()
        store = TransferStore(database)
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)
        waiting = asyncio.ensure_future(store.write_through(replace(stored, partial_size=1)))
        await let_the_loop_run()

        def broken() -> None:
            raise KeyError("the worker broke")

        database._writer._take = broken  # type: ignore[method-assign,union-attr]
        gate.release.set()
        await blocker

        with pytest.raises(RuntimeError):
            await asyncio.wait_for(waiting, 10)
        assert failures
        assert store.pending == 1
        with pytest.raises(RuntimeError):
            store.put(stored)
        await database.close()

    async def test_a_flush_does_not_wait_for_a_writer_that_died(self, tmp_path: Path):
        database = Database(ConfigView.fixed(tmp_path), on_failure=lambda exc: None)
        await database.open()
        store = TransferStore(database)
        gate, blocker = await hold_writer(database)
        flushing = asyncio.ensure_future(store.flush())
        await let_the_loop_run()

        def broken() -> None:
            raise KeyError("the worker broke")

        database._writer._take = broken  # type: ignore[method-assign,union-attr]
        gate.release.set()
        await blocker

        with pytest.raises(RuntimeError):
            await asyncio.wait_for(flushing, 10)
        await database.close()


class TestClosing:
    async def test_what_is_queued_is_written_when_the_database_closes(self, tmp_path: Path):
        database = Database(ConfigView.fixed(tmp_path))
        await database.open()
        store = TransferStore(database)
        stored = await store.insert(make())
        gate, blocker = await hold_writer(database)
        store.put(replace(stored, state=TransferState.PAUSED))

        closing = asyncio.ensure_future(database.close())
        await let_the_loop_run()
        gate.release.set()
        await closing
        await blocker

        reopened = Database(ConfigView.fixed(tmp_path))
        await reopened.open()
        try:
            assert (await TransferStore(reopened).load())[0].state is TransferState.PAUSED
        finally:
            await reopened.close()

    async def test_a_put_after_the_close_is_refused(self, tmp_path: Path):
        database = Database(ConfigView.fixed(tmp_path))
        await database.open()
        store = TransferStore(database)
        stored = await store.insert(make())
        await database.close()

        with pytest.raises(RuntimeError):
            store.put(stored)

    async def test_a_write_through_after_the_close_is_refused(self, tmp_path: Path):
        database = Database(ConfigView.fixed(tmp_path))
        await database.open()
        store = TransferStore(database)
        stored = await store.insert(make())
        await database.close()

        with pytest.raises(RuntimeError):
            await store.write_through(stored)


SEEDS = range(40)
STEPS = 60


@pytest.fixture
def seeded() -> Iterator[None]:
    yield


class TestAgainstAModel:
    """Random sequences of the operations, with failing writes, compared with
    what a dict says the database has to hold
    """

    @pytest.mark.parametrize('seed', SEEDS)
    async def test_sequences(self, seed: int, database: Database, store: TransferStore, writes: Writes):
        rng = random.Random(seed)
        keys = [(await store.insert(make(remote_path=str(i)))).id for i in range(4)]
        model: dict[int, int | None] = {key: None for key in keys}  # partial_size, None: deleted is not modelled
        deleted: set[int] = set()
        sequence = 0
        seen: dict[int, int] = {}
        outcomes: list[asyncio.Future[None]] = []

        def row(key: int, value: int) -> StoredTransfer:
            return replace(make(remote_path=str(key - 1)), id=key, partial_size=value)

        async def observe() -> None:
            """What is committed never goes back to an older change"""
            for stored in await committed(database):
                if stored.partial_size is not None:
                    assert stored.partial_size >= seen.get(stored.id, 0), (seed, stored)
                    seen[stored.id] = stored.partial_size

        for _ in range(STEPS):
            action = rng.choice(['put', 'put', 'write_through', 'delete', 'flush', 'fail', 'wait'])
            key = rng.choice(keys)
            sequence += 1
            if action == 'put' and key not in deleted:
                store.put(row(key, sequence))
                model[key] = sequence
            elif action == 'write_through' and key not in deleted:
                model[key] = sequence
                outcomes.append(asyncio.ensure_future(store.write_through(row(key, sequence))))
                await asyncio.sleep(0)  # it is queued now, before the next operation
            elif action == 'delete':
                store.delete(key)
                deleted.add(key)
            elif action == 'flush':
                try:
                    await store.flush()
                except StoreError:
                    pass
                else:
                    await observe()
            elif action == 'fail':
                writes.fail_next()
            else:
                await let_the_loop_run()

        writes.failures.clear()
        await store.flush()  # nothing fails any more: this has to write everything
        for outcome in outcomes:
            try:
                await outcome
            except StoreError:
                pass

        await observe()
        assert store.pending == 0
        final = {t.id: t.partial_size for t in await store.load()}
        assert final == {key: model[key] for key in keys if key not in deleted}, seed
