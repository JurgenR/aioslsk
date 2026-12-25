"""The database and its workers"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
import sqlite3
import threading

import pytest
import pytest_asyncio

from aioslsk._model.errors import DataDirLockedError, StoreError, StoreVersionError
from aioslsk._store.db import DATABASE_NAME, TEMPORARY_PREFIX, Database, _require_wal
from aioslsk._store.lock import LOCK_NAME
from aioslsk._store.schema import MIGRATIONS
from aioslsk._util.config_view import ConfigView
from tests.waiting import eventually, let_the_loop_run


def make_database(directory: Path | None, **options) -> Database:
    return Database(ConfigView.fixed(directory), **options)


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    database = make_database(tmp_path / 'data')
    await database.open()
    yield database
    await database.close()


def thread_name(connection: sqlite3.Connection) -> str:
    return threading.current_thread().name


async def wait_for_thread(event: threading.Event) -> None:
    await asyncio.get_running_loop().run_in_executor(None, event.wait, 10)


class Gate:
    """A job that holds the writer until the test lets it go"""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self, connection: sqlite3.Connection) -> None:
        self.started.set()
        assert self.release.wait(10)


class TestOpening:
    async def test_the_directory_and_the_database_are_made(self, tmp_path: Path):
        database = make_database(tmp_path / 'a' / 'b')

        await database.open()
        try:
            assert (tmp_path / 'a' / 'b' / DATABASE_NAME).is_file()
            assert (tmp_path / 'a' / 'b' / LOCK_NAME).is_file()
            assert database.path == tmp_path / 'a' / 'b' / DATABASE_NAME
            assert database.is_open
        finally:
            await database.close()

    async def test_the_identities_are_kept_between_runs(self, tmp_path: Path):
        first = make_database(tmp_path)
        await first.open()
        store_id, install_id = first.store_id, first.install_id
        await first.close()

        second = make_database(tmp_path)
        await second.open()
        try:
            assert (second.store_id, second.install_id) == (store_id, install_id)
        finally:
            await second.close()

    async def test_another_directory_is_another_store(self, tmp_path: Path):
        first, second = make_database(tmp_path / '1'), make_database(tmp_path / '2')
        await first.open()
        await second.open()
        try:
            assert first.store_id != second.store_id
        finally:
            await first.close()
            await second.close()

    async def test_a_second_database_on_the_directory_is_refused(self, tmp_path: Path):
        first = make_database(tmp_path)
        await first.open()
        try:
            second = make_database(tmp_path)

            with pytest.raises(DataDirLockedError):
                await second.open()
        finally:
            await first.close()

    async def test_the_directory_is_free_after_the_failed_open_and_the_close(self, tmp_path: Path):
        first = make_database(tmp_path)
        await first.open()
        await first.close()

        again = make_database(tmp_path)
        await again.open()
        await again.close()

    async def test_opening_twice_is_a_mistake(self, database: Database):
        with pytest.raises(RuntimeError):
            await database.open()

    async def test_a_database_of_a_newer_version_closes_what_was_opened(self, tmp_path: Path):
        newer = make_database(tmp_path, migrations=(*MIGRATIONS, lambda connection: None))
        await newer.open()
        await newer.close()
        older = make_database(tmp_path)

        with pytest.raises(StoreVersionError):
            await older.open()

        assert not older.is_open
        again = make_database(tmp_path, migrations=(*MIGRATIONS, lambda connection: None))
        await again.open()  # the lock and the threads were given back
        await again.close()

    async def test_a_directory_that_cannot_be_made(self, tmp_path: Path):
        blocker = tmp_path / 'file'
        blocker.write_text('')
        database = make_database(blocker / 'data')

        with pytest.raises(StoreError) as raised:
            await database.open()

        assert isinstance(raised.value.__cause__, OSError)
        assert not database.is_open

    async def test_the_connection_is_for_reading_only(self, database: Database):
        with pytest.raises(sqlite3.OperationalError):
            database.connection.execute("INSERT INTO meta (key, value) VALUES ('x', 'y')")

    async def test_the_database_is_in_wal_mode(self, database: Database):
        assert database.connection.execute("PRAGMA journal_mode").fetchone() == ('wal',)


class TestTemporaryDatabase:
    async def test_without_a_directory_the_database_is_deleted_when_it_closes(self):
        database = make_database(None)
        await database.open()
        directory = database.path.parent
        assert directory.name.startswith(TEMPORARY_PREFIX)
        assert database.path.is_file()

        await database.close()

        assert not directory.exists()

    async def test_every_temporary_database_has_its_own_directory(self):
        first, second = make_database(None), make_database(None)
        await first.open()
        await second.open()
        try:
            assert first.path != second.path
            assert first.store_id != second.store_id
        finally:
            await first.close()
            await second.close()

    async def test_it_is_deleted_when_the_open_failed(self):
        database = make_database(None, migrations=(lambda connection: 1 / 0,))

        with pytest.raises(ZeroDivisionError):
            await database.open()

        assert database._directory is not None
        assert not database._directory.exists()

    async def test_it_is_deleted_when_the_open_was_cancelled_while_it_was_made(self, monkeypatch: pytest.MonkeyPatch):
        """Regression: the cancelled caller never got the directory"""
        database = make_database(None)
        original = database._prepare_directory
        made, release = threading.Event(), threading.Event()

        def prepare(configured: Path | None) -> None:
            original(configured)
            made.set()
            assert release.wait(10)

        monkeypatch.setattr(database, '_prepare_directory', prepare)
        opening = asyncio.ensure_future(database.open())
        await asyncio.get_running_loop().run_in_executor(None, made.wait, 10)

        opening.cancel()
        await let_the_loop_run()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await opening

        assert database._directory is not None
        assert not database._directory.exists()
        assert not database.is_open

    async def test_a_real_directory_is_kept(self, tmp_path: Path):
        database = make_database(tmp_path)
        await database.open()
        await database.close()

        assert (tmp_path / DATABASE_NAME).is_file()


class TestWriting:
    async def test_jobs_run_in_the_writer_thread(self, database: Database):
        assert await database.write(thread_name) == 'aioslsk-db-writer'
        assert await database.write(thread_name, bulk=True) == 'aioslsk-db-writer'

    async def test_a_job_is_a_transaction(self, database: Database):
        def fail(connection: sqlite3.Connection) -> None:
            connection.execute("INSERT INTO meta (key, value) VALUES ('a', '1')")
            raise RuntimeError("no")

        with pytest.raises(RuntimeError):
            await database.write(fail)

        def read(connection: sqlite3.Connection):
            return connection.execute("SELECT value FROM meta WHERE key = 'a'").fetchall()

        assert await database.write(read) == []

    async def test_a_commit_is_visible_to_the_readers(self, database: Database):
        await database.write(lambda connection: connection.execute("INSERT INTO meta VALUES ('a', '1')"))

        def read(connection: sqlite3.Connection):
            return connection.execute("SELECT value FROM meta WHERE key = 'a'").fetchone()

        assert await database.read_search(read) == ('1',)
        assert await database.read_listing(read) == ('1',)
        assert database.connection.execute("SELECT value FROM meta WHERE key = 'a'").fetchone() == ('1',)

    async def test_durable_jobs_commit_with_full_synchronous(self, database: Database):
        def level(connection: sqlite3.Connection) -> int:
            return connection.execute("PRAGMA synchronous").fetchone()[0]

        # 1 is NORMAL, 2 is FULL. It cannot be changed inside a transaction, so this
        # is the level the job was started with, which is what the commit uses
        assert await database.write(level) == 1
        assert await database.write(level, durable=True) == 2
        assert await database.write(level) == 1

    async def test_a_durable_job_that_fails_puts_the_level_back(self, database: Database):
        def fail(connection: sqlite3.Connection) -> None:
            raise RuntimeError("no")

        with pytest.raises(RuntimeError):
            await database.write(fail, durable=True)

        assert await database.write(lambda c: c.execute("PRAGMA synchronous").fetchone()[0]) == 1

    async def test_persistence_jobs_go_before_bulk_jobs(self, database: Database):
        gate = Gate()
        order: list[str] = []
        blocked = database.write_nowait(gate)
        await wait_for_thread(gate.started)

        bulk = database.write_nowait(lambda c: order.append('bulk'), bulk=True)
        first = database.write_nowait(lambda c: order.append('first'))
        second = database.write_nowait(lambda c: order.append('second'))
        gate.release.set()
        await asyncio.gather(blocked, bulk, first, second)

        assert order == ['first', 'second', 'bulk']

    async def test_the_caller_that_is_cancelled_does_not_stop_the_job(self, database: Database):
        gate = Gate()
        done = threading.Event()
        blocker = database.write_nowait(gate)
        await wait_for_thread(gate.started)

        waiting = asyncio.ensure_future(database.write(lambda c: done.set()))
        await let_the_loop_run()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        gate.release.set()
        await blocker

        await database.write(lambda c: None)  # behind it
        assert done.is_set()

    async def test_a_job_that_failed_for_a_caller_that_left_is_not_reported_as_lost(self, database: Database):
        gate = Gate()
        blocker = database.write_nowait(gate)
        await wait_for_thread(gate.started)
        waiting = asyncio.ensure_future(database.write(lambda c: 1 / 0))
        await let_the_loop_run()
        waiting.cancel()
        gate.release.set()
        await blocker

        await database.write(lambda c: None)  # nothing left that nobody retrieved

    async def test_a_job_is_refused_after_the_database_closed(self, tmp_path: Path):
        database = make_database(tmp_path)
        await database.open()
        await database.close()

        with pytest.raises(RuntimeError):
            database.write_nowait(lambda c: None)
        with pytest.raises(RuntimeError):
            await database.read_search(lambda c: None)


class TestReading:
    async def test_readers_have_a_thread_each(self, database: Database):
        assert await database.read_search(thread_name) == 'aioslsk-db-search'
        assert await database.read_listing(thread_name) == 'aioslsk-db-listing'

    async def test_readers_cannot_write(self, database: Database):
        with pytest.raises(sqlite3.OperationalError):
            await database.read_search(lambda c: c.execute("INSERT INTO meta VALUES ('x', 'y')"))
        with pytest.raises(sqlite3.OperationalError):
            await database.read_listing(lambda c: c.execute("INSERT INTO meta VALUES ('x', 'y')"))

    async def test_a_slow_search_does_not_hold_up_a_listing(self, database: Database):
        gate = Gate()
        slow = asyncio.ensure_future(database.read_search(gate))
        await wait_for_thread(gate.started)

        assert await database.read_listing(thread_name) == 'aioslsk-db-listing'

        gate.release.set()
        await slow

    async def test_a_read_that_is_cancelled_while_it_waits_is_not_run(self, database: Database):
        gate = Gate()
        ran = threading.Event()
        slow = asyncio.ensure_future(database.read_search(gate))
        await wait_for_thread(gate.started)
        waiting = asyncio.ensure_future(database.read_search(lambda c: ran.set()))
        await let_the_loop_run()

        waiting.cancel()
        gate.release.set()
        await slow
        await database.read_search(lambda c: None)

        assert not ran.is_set()


class TestClosing:
    async def test_queued_transfer_writes_are_written_and_bulk_and_reads_are_cancelled(self, tmp_path: Path):
        database = make_database(tmp_path)
        await database.open()
        gate = Gate()
        blocker = database.write_nowait(gate)
        await wait_for_thread(gate.started)
        persistence = database.write_nowait(lambda c: c.execute("INSERT INTO meta VALUES ('p', '1')"))
        bulk = database.write_nowait(lambda c: c.execute("INSERT INTO meta VALUES ('b', '1')"), bulk=True)
        search_gate = Gate()
        busy = asyncio.ensure_future(database.read_search(search_gate))
        await wait_for_thread(search_gate.started)
        queued_read = asyncio.ensure_future(database.read_search(lambda c: None))
        await let_the_loop_run()

        closing = asyncio.ensure_future(database.close())
        await let_the_loop_run()
        assert not closing.done()  # it waits for the jobs that are running
        gate.release.set()
        search_gate.release.set()
        await closing

        await blocker
        await persistence
        assert bulk.cancelled()
        await busy
        with pytest.raises(asyncio.CancelledError):
            await queued_read
        reopened = make_database(tmp_path)
        await reopened.open()
        try:
            rows = dict(reopened.connection.execute("SELECT key, value FROM meta WHERE key IN ('p', 'b')").fetchall())
            assert rows == {'p': '1'}
        finally:
            await reopened.close()

    async def test_closing_is_shared(self, tmp_path: Path):
        database = make_database(tmp_path)
        await database.open()

        await asyncio.gather(database.close(), database.close())
        await database.close()

        assert not database.is_open

    async def test_closing_a_database_that_was_never_opened(self, tmp_path: Path):
        await make_database(tmp_path).close()

    async def test_the_threads_are_gone_when_it_is_closed(self, tmp_path: Path):
        database = make_database(tmp_path)
        await database.open()
        names = {'aioslsk-db-writer', 'aioslsk-db-search', 'aioslsk-db-listing'}
        assert names <= {thread.name for thread in threading.enumerate()}

        await database.close()

        assert not names & {thread.name for thread in threading.enumerate()}


class TestFailure:
    async def test_a_worker_that_dies_is_reported_and_refuses_further_jobs(self, tmp_path: Path):
        failures: list[BaseException] = []
        database = make_database(tmp_path, on_failure=failures.append)
        await database.open()
        assert database._writer is not None

        def broken() -> None:
            raise KeyError("the worker broke")

        database._writer._take = broken  # type: ignore[method-assign]
        await database.write(lambda c: None)  # the thread takes the next job with the broken method

        await eventually(lambda: failures)
        assert isinstance(failures[0], KeyError)
        with pytest.raises(RuntimeError):
            database.write_nowait(lambda c: None)
        await database.close()


class TestJournalMode:
    def test_a_database_that_cannot_use_wal_is_refused(self):
        # An in-memory database has no write-ahead log
        connection = sqlite3.connect(':memory:')

        try:
            with pytest.raises(StoreError, match='write-ahead log'):
                _require_wal(connection)
        finally:
            connection.close()

    def test_a_database_in_a_file_uses_it(self, tmp_path: Path):
        connection = sqlite3.connect(tmp_path / 'x.db')

        _require_wal(connection)

        connection.close()


class TestErrors:
    async def test_an_error_of_sqlite_is_a_store_error_with_its_cause(self, database: Database):
        def broken(connection: sqlite3.Connection) -> None:
            connection.execute("INSERT INTO nowhere VALUES (1)")

        with pytest.raises(StoreError) as raised:
            await database.write(broken)

        assert isinstance(raised.value.__cause__, sqlite3.OperationalError)

    async def test_a_file_that_is_not_a_database_is_a_store_error(self, tmp_path: Path):
        (tmp_path / DATABASE_NAME).write_bytes(b'this is not a database' * 100)
        database = make_database(tmp_path)

        with pytest.raises(StoreError) as raised:
            await database.open()

        assert isinstance(raised.value.__cause__, sqlite3.DatabaseError)
        assert not database.is_open


async def test_a_note(tmp_path: Path):
    database = Database(ConfigView.fixed(tmp_path))
    await database.open()
    assert await database.note('here') is None
    await database.set_note('here', 'first')
    await database.set_note('here', 'second')
    await database.close()

    database = Database(ConfigView.fixed(tmp_path))
    await database.open()
    assert await database.note('here') == 'second'
    await database.set_note('here', None)
    assert await database.note('here') is None
    await database.close()
