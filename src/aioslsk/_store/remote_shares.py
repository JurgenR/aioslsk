"""Lists of shares of other users, each in a temporary database of its own

A list can have millions of files. Here it takes disk space and not memory, and
can be read while it still comes in. The files of a directory are kept the way
that the user sent them, so receiving a list makes no object for each file

This has nothing to do with the main database: nothing is kept after a list is
closed, and what a crash left is deleted at the next start
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import islice
import logging
from pathlib import Path
import shutil
import sqlite3
from typing import TypeVar

from .._model.errors import StoreError
from .._model.paths import split_remote_path
from .._util.tasks import run_uninterruptible
from ..protocol.errors import ProtocolError
from ..protocol.share_list import BATCH, DirectoryPart
from .transaction import transaction

__all__ = ['Added', 'RemoteShareFile', 'RemoteShareFiles', 'StoredDirectory', 'StoredPart']

logger = logging.getLogger(__name__)

T = TypeVar('T')

DIRECTORY_NAME: str = 'remote-shares'
"""In the directory of the main database"""
# These are checked after a batch was written. So they are exceeded by one batch
# of each list that comes in, which is a few megabytes
MAX_FILE_SIZE: int = 2 * 1024**3
"""Bytes on disk of one list"""
MAX_TOTAL_SIZE: int = 4 * 1024**3
"""Bytes on disk of all open lists together"""
MIN_FREE_SPACE: int = 1024**3
"""Bytes that stay free on the disk"""
MAX_KNOWN: int = 4 * 1024 * 1024
"""Bytes, about, of the names that are remembered while a list comes in"""
KNOWN_OVERHEAD: int = 200
"""Bytes that remembering a name takes next to its characters"""
ROOT: int = 0
"""The id of what the directories without a parent are in"""

# A node is a part of a path. The ones that were not sent have no row in
# directories. The parts of a directory have ids that follow each other
SCHEMA: tuple[str, ...] = (
    "PRAGMA locking_mode = EXCLUSIVE",
    # Nothing survives a crash. The journal is what undoes a failed transaction
    "PRAGMA journal_mode = MEMORY",
    "PRAGMA synchronous = OFF",
    """CREATE TABLE nodes (
        id INTEGER PRIMARY KEY, parent INTEGER NOT NULL, name TEXT NOT NULL, UNIQUE (parent, name)
    )""",
    """CREATE TABLE directories (
        id INTEGER PRIMARY KEY, node INTEGER NOT NULL, path TEXT NOT NULL, locked INTEGER NOT NULL,
        files INTEGER NOT NULL, first_part INTEGER NOT NULL, last_part INTEGER NOT NULL
    )""",
    "CREATE INDEX directories_node ON directories (node)",
    "CREATE TABLE parts (id INTEGER PRIMARY KEY, files INTEGER NOT NULL, data BLOB NOT NULL)",
)


@dataclass(frozen=True, slots=True)
class Added:
    """What came of adding a batch

    :param more: there is more in the piece that is being read
    :param error: why nothing more can be added. The above was added
    :param size: bytes of the database, ``None`` when that is not known
    :param free: bytes that are free on the disk
    """

    directories: int
    files: int
    more: bool
    error: ProtocolError | StoreError | None
    size: int | None
    free: int


@dataclass(frozen=True, slots=True)
class StoredDirectory:
    """
    :param sent: the user has it in the list, and not only something in it
    """

    name: str
    files: int
    locked_files: int
    sent: bool


@dataclass(frozen=True, slots=True)
class StoredPart:
    """Files of a directory

    :param path: the directory as the user calls it
    :param size: bytes, as the user sent them
    """

    id: int
    path: str
    files: int
    size: int


class RemoteShareFile:
    """One list. Everything runs in a thread, one thing at a time: whoever
    reads waits for the batch that is being written and no longer
    """

    def __init__(self, path: Path, owner: RemoteShareFiles) -> None:
        self._path: Path = path
        self._owner: RemoteShareFiles = owner
        self._lock: asyncio.Lock = asyncio.Lock()
        self._connection: sqlite3.Connection | None = None
        self._known: dict[tuple[int, str], int] = {}
        """Nodes that were used lately"""
        self._known_size: int = 0
        self._first_part: int | None = None
        """Of the directory that is not complete yet"""
        self._files: int = 0
        """In the parts of it that are there"""

    async def open(self) -> None:
        """
        :raise StoreError: the database cannot be made
        """
        async with self._lock:
            try:
                self._owner.opened(self, await run_uninterruptible(None, self._open))

            except (OSError, sqlite3.Error) as exc:
                raise StoreError(f"cannot make a database for a list of shares: {exc}") from exc

    async def close(self) -> None:
        """Wait for what is busy and delete the database"""
        async with self._lock:
            deleted = await run_uninterruptible(None, self._close)

        if deleted:
            # Otherwise it still takes the space
            self._owner.forget(self)

    async def add(self, found: Iterator[list[DirectoryPart]]) -> Added:
        """Add a batch of what the reader finds. A directory can be seen when
        all of its parts are there

        :raise StoreError: it cannot be written, nothing of the batch was added
        """
        added = await self._run(lambda connection: self._add(connection, found))
        refusal = self._owner.check(self, added)
        return added if refusal is None else replace(added, more=False, error=refusal)

    def finish(self) -> None:
        """Nothing more is added, give up what is only needed for that"""
        self._known.clear()
        self._known_size = 0

    async def directories(self, parent: str, after: str | None, limit: int | None) -> list[StoredDirectory]:
        """What is directly in ``parent``, by name

        :param after: go on after this name
        """
        return await self._run(lambda connection: _directories(connection, parent, after, limit))

    async def parts(self, directory: str, *, locked: bool) -> list[StoredPart]:
        """Where the files of a directory are, in the order that they came"""
        return await self._run(lambda connection: _parts(connection, directory, locked))

    async def parts_below(self, directory: str) -> list[StoredPart]:
        """Where the files of a directory and of all that is below it are, in
        the order that they came. Without the locked ones
        """
        return await self._run(lambda connection: _parts_below(connection, directory))

    async def read(self, parts: Sequence[StoredPart]) -> list[DirectoryPart]:
        return await self._run(lambda connection: _read(connection, parts))

    async def _run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        async with self._lock:
            if self._connection is None:
                raise StoreError("the list of shares is closed")

            try:
                return await run_uninterruptible(None, fn, self._connection)

            except (OSError, sqlite3.Error) as exc:
                raise StoreError(f"the database of a list of shares failed: {exc}") from exc

    # In a thread

    def _open(self) -> int:
        """
        :return: bytes of the database
        """
        connection = sqlite3.connect(self._path, isolation_level=None, check_same_thread=False)
        try:
            for statement in SCHEMA:
                connection.execute(statement)

        except BaseException:
            connection.close()
            _delete(self._path)
            raise

        self._connection = connection
        return _size(connection)

    def _close(self) -> bool:
        """
        :return: whether the file is gone
        """
        connection, self._connection = self._connection, None
        if connection is not None:
            connection.close()

        return _delete(self._path)

    def _add(self, connection: sqlite3.Connection, found: Iterator[list[DirectoryPart]]) -> Added:
        directories = files = steps = 0
        error: ProtocolError | None = None

        def write(connection: sqlite3.Connection) -> None:
            nonlocal directories, files, steps, error
            try:
                for parts in islice(found, BATCH):
                    steps += 1
                    for part in parts:
                        self._add_part(connection, part)
                        if part.last:
                            directories += 1
                            files += self._files
                            self._files = 0

            except ProtocolError as exc:
                error = exc

        transaction(connection, write)
        try:
            size, free = _size(connection), shutil.disk_usage(self._path.parent).free

        except (OSError, sqlite3.Error) as exc:
            # The batch is there. Nothing more is added without knowing what
            # that takes
            failure = StoreError(f"cannot tell how much space a list of shares takes: {exc}")
            return Added(directories, files, False, error or failure, None, 0)

        return Added(directories, files, steps == BATCH and error is None, error, size, free)

    def _add_part(self, connection: sqlite3.Connection, part: DirectoryPart) -> None:
        row = connection.execute(
            "INSERT INTO parts (files, data) VALUES (?, ?)", (part.file_count, part.data)
        ).lastrowid
        assert row is not None
        self._files += part.file_count
        if self._first_part is None:
            self._first_part = row

        if part.last:
            connection.execute(
                "INSERT INTO directories (node, path, locked, files, first_part, last_part) VALUES (?, ?, ?, ?, ?, ?)",
                (self._node(connection, part.path), part.path, part.locked, self._files, self._first_part, row),
            )
            self._first_part = None

    def _node(self, connection: sqlite3.Connection, path: str) -> int:
        """The node of a directory, made with the ones that it is in"""
        node = ROOT
        for name in split_remote_path(path):
            key = node, name
            known = self._known.get(key)
            if known is None:
                known = _make_node(connection, node, name)
                size = len(name) + KNOWN_OVERHEAD
                self._known_size += size
                if self._known_size > MAX_KNOWN:
                    self._known.clear()
                    self._known_size = size

                self._known[key] = known

            node = known

        return node


class RemoteShareFiles:
    """The databases of the lists that are open, and the space they take"""

    def __init__(self) -> None:
        self._directory: Path | None = None
        self._sizes: dict[RemoteShareFile, int] = {}
        self._number: int = 0

    async def start(self, data_directory: Path) -> None:
        """
        :param data_directory: nobody else uses it, so what is there is what a
            crash left
        """
        directory = data_directory / DIRECTORY_NAME
        await run_uninterruptible(None, _delete_directory, directory)
        self._directory = directory

    async def create(self) -> RemoteShareFile:
        """
        :raise StoreError: the database cannot be made
        """
        if self._directory is None:
            raise RuntimeError("not started")

        self._number += 1
        try:
            await run_uninterruptible(None, lambda directory: directory.mkdir(exist_ok=True), self._directory)

        except OSError as exc:
            raise StoreError(f"cannot make a directory for the lists of shares: {exc}") from exc

        file = RemoteShareFile(self._directory / f'{self._number}.db', self)
        try:
            await file.open()

        except asyncio.CancelledError:
            await file.close()
            raise

        return file

    async def stop(self) -> None:
        """Delete the directory, the lists are closed by now"""
        if self._directory is not None:
            await run_uninterruptible(None, _delete_directory, self._directory)

    def opened(self, file: RemoteShareFile, size: int) -> None:
        self._sizes[file] = size

    def check(self, file: RemoteShareFile, added: Added) -> StoreError | None:
        """
        :return: why nothing more can be added, when the lists take too much
            space
        """
        if added.size is None:
            return None  # the error says it

        self._sizes[file] = added.size
        if added.size > MAX_FILE_SIZE:
            return StoreError(f"the list of shares takes more than {MAX_FILE_SIZE} bytes on disk")

        if sum(self._sizes.values()) > MAX_TOTAL_SIZE:
            return StoreError(f"the open lists of shares take more than {MAX_TOTAL_SIZE} bytes on disk")

        if added.free < MIN_FREE_SPACE:
            return StoreError(f"less than {MIN_FREE_SPACE} bytes are free on the disk")

        return None

    def forget(self, file: RemoteShareFile) -> None:
        self._sizes.pop(file, None)


def _size(connection: sqlite3.Connection) -> int:
    pages = connection.execute("PRAGMA page_count").fetchone()[0]
    return int(pages * connection.execute("PRAGMA page_size").fetchone()[0])


def _make_node(connection: sqlite3.Connection, parent: int, name: str) -> int:
    made = connection.execute("INSERT OR IGNORE INTO nodes (parent, name) VALUES (?, ?)", (parent, name))
    if made.rowcount == 1:
        assert made.lastrowid is not None
        return made.lastrowid

    node = _find_child(connection, parent, name)
    assert node is not None
    return node


def _find_child(connection: sqlite3.Connection, parent: int, name: str) -> int | None:
    row = connection.execute("SELECT id FROM nodes WHERE parent = ? AND name = ?", (parent, name)).fetchone()
    return None if row is None else int(row[0])


def _find_node(connection: sqlite3.Connection, path: str) -> int | None:
    node: int | None = ROOT
    for name in split_remote_path(path):
        if node is None:
            break

        node = _find_child(connection, node, name)

    return node


def _directories(
    connection: sqlite3.Connection, parent: str, after: str | None, limit: int | None
) -> list[StoredDirectory]:
    node = _find_node(connection, parent)
    if node is None:
        return []

    rows = connection.execute(
        """SELECT n.name, TOTAL(d.files * (NOT d.locked)), TOTAL(d.files * d.locked), COUNT(d.id)
        FROM nodes n LEFT JOIN directories d ON d.node = n.id
        WHERE n.parent = ? AND n.name > ? GROUP BY n.name ORDER BY n.name LIMIT ?""",
        (node, after or '', -1 if limit is None else limit),
    )
    return [StoredDirectory(name, int(files), int(locked), count > 0) for name, files, locked, count in rows]


def _parts(connection: sqlite3.Connection, directory: str, locked: bool) -> list[StoredPart]:
    node = _find_node(connection, directory)
    if node is None:
        return []

    rows = connection.execute(
        """SELECT p.id, d.path, p.files, length(p.data)
        FROM directories d JOIN parts p ON p.id BETWEEN d.first_part AND d.last_part
        WHERE d.node = ? AND d.locked = ? ORDER BY p.id""",
        (node, locked),
    )
    return [StoredPart(*row) for row in rows]


def _delete(path: Path) -> bool:
    """
    :return: whether it is gone
    """
    try:
        path.unlink(missing_ok=True)

    except OSError:
        logger.warning("failed to delete %s, retrying at next start", path, exc_info=True)
        return False

    return True


def _delete_directory(directory: Path) -> None:
    try:
        shutil.rmtree(directory)

    except FileNotFoundError:
        pass

    except OSError:
        logger.warning("failed to delete %s, retrying at next start", directory, exc_info=True)


def _parts_below(connection: sqlite3.Connection, directory: str) -> list[StoredPart]:
    node = _find_node(connection, directory)
    if node is None:
        return []

    # CROSS JOIN keeps the order of the tables: from the few to the many
    rows = connection.execute(
        """WITH RECURSIVE below (id) AS (
            VALUES (?) UNION ALL SELECT n.id FROM below b CROSS JOIN nodes n ON n.parent = b.id
        )
        SELECT p.id, d.path, p.files, length(p.data)
        FROM below b CROSS JOIN directories d ON d.node = b.id
        CROSS JOIN parts p ON p.id BETWEEN d.first_part AND d.last_part
        WHERE NOT d.locked ORDER BY p.id""",
        (node,),
    )
    return [StoredPart(*row) for row in rows]


def _read(connection: sqlite3.Connection, parts: Sequence[StoredPart]) -> list[DirectoryPart]:
    found = []
    for part in parts:
        [data] = connection.execute("SELECT data FROM parts WHERE id = ?", (part.id,)).fetchone()
        found.append(DirectoryPart(part.path, False, 0, True, part.files, data))

    return found
