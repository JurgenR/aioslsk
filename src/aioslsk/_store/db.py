"""The SQLite database and the threads that work on it

* the **loop connection** is read-only and used on the event loop, for point
  reads that are cheaper than a hop to a thread
* the **search reader** and the **listing reader** each have a thread and a
  read-only connection, so a slow query does not hold up the other or the loop
* the **writer** is the one thread that writes. It has two queues: the
  *persistence* queue (transfer state) is served before the *bulk* queue (scan
  chunks), so a transfer is never held up by more than the chunk that is being
  written

Everything runs in the data directory, which is locked while the database is
open. Without a data directory the database is a temporary one in a private
directory that is deleted when the database closes
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import Any, TypeVar, cast

from .._model.errors import StoreError
from .._util.config_view import ConfigView
from .._util.tasks import Once, run_uninterruptible
from .lock import DataDirLock
from .schema import MIGRATIONS, Migration, migrate
from .transaction import transaction
from .workers import Worker

__all__ = ['Database']

logger = logging.getLogger(__name__)

T = TypeVar('T')

DATABASE_NAME: str = 'aioslsk.db'
TEMPORARY_PREFIX: str = 'aioslsk-'
PERSISTENCE: int = 0
BULK: int = 1


class Database:
    """Opens the database, migrates it and owns its workers

    :param data_dir: where the database lives, read when it is opened
    :param migrations: the steps to bring the database up to date, tests give
        their own
    :param on_failure: called, on the loop, when a worker thread died
    """

    def __init__(
        self,
        data_dir: ConfigView[Path | None],
        *,
        migrations: tuple[Migration, ...] = MIGRATIONS,
        on_failure: Callable[[BaseException], None] | None = None,
    ) -> None:
        self._data_dir: ConfigView[Path | None] = data_dir
        self._migrations: tuple[Migration, ...] = migrations
        self._on_failure: Callable[[BaseException], None] | None = on_failure
        self._opening: bool = False
        self._open: bool = False
        self._directory: Path | None = None
        self._temporary: bool = False
        self._lock: DataDirLock | None = None
        self._connection: sqlite3.Connection | None = None
        self._writer: Worker | None = None
        self._search: Worker | None = None
        self._listing: Worker | None = None
        self._store_id: str = ''
        self._install_id: str = ''
        self._settled: asyncio.Event = asyncio.Event()
        """Set when no open is in progress"""
        self._settled.set()
        self._closed: Once = Once(self._close, name='database/close')

    # What there is to know

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def path(self) -> Path:
        """The database file"""
        if self._directory is None:
            raise RuntimeError("the database is not open")
        return self._directory / DATABASE_NAME

    @property
    def store_id(self) -> str:
        """Tells this database from another, made with it"""
        return self._store_id

    @property
    def install_id(self) -> str:
        """The prefix of the partial files this installation owns"""
        return self._install_id

    @property
    def sqlite_version(self) -> tuple[int, int, int]:
        return sqlite3.sqlite_version_info

    @property
    def connection(self) -> sqlite3.Connection:
        """The read-only connection for the event loop, point reads only"""
        if self._connection is None:
            raise RuntimeError("the database is not open")
        return self._connection

    # Opening and closing

    async def open(self) -> None:
        """Lock the directory, open the connections, migrate

        When it fails, whatever was opened is closed again

        :raise DataDirLockedError: another client uses the directory
        :raise StoreVersionError: the database is of a newer version
        :raise StoreError: the directory or the database cannot be used, the
            error that caused it is its ``__cause__``
        """
        if self._opening or self._open or self._closed.started:
            raise RuntimeError("the database is open, or has been closed already")

        self._opening = True
        self._settled.clear()
        try:
            await self._open_all()
        except BaseException as exc:
            self._settle()
            await self._closed.run()
            if isinstance(exc, (OSError, sqlite3.Error)):
                raise StoreError(f"the database cannot be opened: {exc}") from exc
            raise
        finally:
            self._settle()

    def _settle(self) -> None:
        self._opening = False
        self._settled.set()

    async def close(self) -> None:
        """Write what is queued, stop the workers, close the connections,
        release the directory and delete the temporary database

        Closing is shared: whoever asks waits for the same close
        """
        await self._closed.run()

    async def _open_all(self) -> None:
        # The thread registers the directory it makes, a cancelled caller does
        # not get the result but the close still finds the directory
        await run_uninterruptible(None, self._prepare_directory, self._data_dir())
        assert self._directory is not None
        self._lock = DataDirLock(self._directory)
        await run_uninterruptible(None, self._lock.acquire)

        path = self._directory / DATABASE_NAME
        self._writer = Worker(
            'aioslsk-db-writer',
            lambda: self._connect_writer(path),
            queues=2,
            drain=1,
            on_failure=self._on_failure,
        )
        await self._writer.start()
        meta = await self._writer.submit(_read_meta)
        self._store_id = meta['store_id']
        self._install_id = meta['install_id']

        self._search = Worker('aioslsk-db-search', lambda: _connect_reader(path), on_failure=self._on_failure)
        self._listing = Worker('aioslsk-db-listing', lambda: _connect_reader(path), on_failure=self._on_failure)
        await asyncio.gather(self._search.start(), self._listing.start())

        self._connection = _connect_reader(path)
        self._open = True
        logger.info("the database %s is open (sqlite %s)", path, sqlite3.sqlite_version)

    def _prepare_directory(self, configured: Path | None) -> None:
        if configured is None:
            directory = Path(tempfile.mkdtemp(prefix=TEMPORARY_PREFIX))
            self._temporary = True
            self._directory = directory
            return

        configured.mkdir(parents=True, exist_ok=True)
        self._directory = configured

    def _connect_writer(self, path: Path) -> sqlite3.Connection:
        connection = sqlite3.connect(path, isolation_level=None)
        try:
            _require_wal(connection)
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.execute("PRAGMA foreign_keys = ON")
            migrate(connection, self._migrations)
        except BaseException:
            connection.close()
            raise

        return connection

    async def _close(self) -> None:
        # Not while an open is half way: it would make workers that nobody closes
        await self._settled.wait()
        self._open = False
        failures: list[BaseException] = []

        workers = [worker for worker in (self._writer, self._search, self._listing) if worker is not None]
        results = await asyncio.gather(*[worker.close() for worker in workers], return_exceptions=True)
        failures.extend(result for result in results if isinstance(result, BaseException))

        connection, self._connection = self._connection, None
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error as exc:
                failures.append(exc)

        # Only when nothing uses the files any more
        lock, self._lock = self._lock, None
        if lock is not None:
            await run_uninterruptible(None, lock.release)
        if self._temporary and self._directory is not None:
            await run_uninterruptible(None, _remove_directory, self._directory)

        if failures:
            raise failures[0]

    # Jobs

    def write_nowait(
        self, fn: Callable[[sqlite3.Connection], T], *, durable: bool = False, bulk: bool = False
    ) -> asyncio.Future[T]:
        """Queue ``fn`` for the writer, in a transaction

        :param durable: commit with ``synchronous = FULL``, so the commit
            survives a power loss
        :param bulk: queue it behind the persistence jobs
        :raise RuntimeError: the database is not open, which is a bug
        """
        return self.submit_nowait(lambda connection: transaction(connection, fn, durable=durable), bulk=bulk)

    def submit_nowait(self, job: Callable[[sqlite3.Connection], T], *, bulk: bool = False) -> asyncio.Future[T]:
        """Queue ``job`` for the writer, which makes its own transactions

        For a job that decides what to write when the writer gets to it, and
        that has to deal with its own failure before the writer takes the
        next job: see :func:`.transaction.transaction`

        :raise RuntimeError: the database is not open, which is a bug
        """
        writer = self._writer
        if writer is None or not self._open:
            raise RuntimeError("the database is not open")

        return cast('asyncio.Future[T]', writer.submit(job, BULK if bulk else PERSISTENCE))

    async def write(self, fn: Callable[[sqlite3.Connection], T], *, durable: bool = False, bulk: bool = False) -> T:
        """Run ``fn`` in a transaction of the writer

        A caller that is cancelled stops waiting, the job is done anyway: it
        is state that must not be lost

        :raise StoreError: the database failed, the error is its ``__cause__``
        """
        future = self.write_nowait(fn, durable=durable, bulk=bulk)
        future.add_done_callback(_retrieved)
        try:
            return await asyncio.shield(future)
        except sqlite3.Error as exc:
            raise store_error(exc) from exc

    async def note(self, key: str) -> str | None:
        """What :meth:`set_note` stored"""

        def read(connection: sqlite3.Connection) -> str | None:
            row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return None if row is None else str(row[0])

        return await self.write(read)

    async def set_note(self, key: str, value: str | None) -> None:
        """Remember something that is not a row of a table, ``None`` forgets
        it. It is on disk when this returns
        """

        def write(connection: sqlite3.Connection) -> None:
            if value is None:
                connection.execute("DELETE FROM meta WHERE key = ?", (key,))
            else:
                connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

        await self.write(write, durable=True)

    async def read_search(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``fn`` on the connection of the search reader"""
        return await self._read(self._search, fn)

    async def read_listing(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``fn`` on the connection of the listing reader"""
        return await self._read(self._listing, fn)

    async def _read(self, worker: Worker | None, fn: Callable[[sqlite3.Connection], T]) -> T:
        if worker is None or not self._open:
            raise RuntimeError("the database is not open")

        return cast(T, await worker.submit(fn))


def _require_wal(connection: sqlite3.Connection) -> None:
    """Point reads run on the event loop, which is only cheap in WAL mode: a
    reader never waits for the writer. Another journal mode would make them
    wait for a lock, so a database that cannot use WAL cannot be used
    """
    mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
    if str(mode).lower() != 'wal':
        raise StoreError(
            f"the database cannot use the write-ahead log (journal mode {mode}): "
            "the data directory has to be on a local file system"
        )


def store_error(exc: BaseException) -> StoreError:
    """The error that the library raises for a failure of the database

    The caller raises it ``from`` the original, which stays its cause
    """
    return StoreError(f"the database failed: {exc}")


def _connect_reader(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, isolation_level=None)
    try:
        connection.execute("PRAGMA query_only = ON")
    except BaseException:
        connection.close()
        raise

    return connection


def _read_meta(connection: sqlite3.Connection) -> dict[str, str]:
    meta: dict[str, str] = dict(connection.execute("SELECT key, value FROM meta").fetchall())
    for key in ('store_id', 'install_id'):
        if key not in meta:
            raise StoreError(f"the database has no {key}")

    return meta


def _remove_directory(directory: Path) -> None:
    try:
        shutil.rmtree(directory)
    except OSError:
        logger.warning("could not delete the temporary database in %s", directory, exc_info=True)


def _retrieved(future: asyncio.Future[Any]) -> None:
    """Nobody may be waiting for a job any more, which is no reason to report
    its failure as one that was never retrieved
    """
    if not future.cancelled():
        future.exception()
