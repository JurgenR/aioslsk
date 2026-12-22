"""The schema of the database and the steps that bring a database up to it

``PRAGMA user_version`` holds the number of the last migration that was
applied. A migration runs in a transaction together with the change of the
version, so a database is always at a complete version. Migrations are only
ever added at the end: one that was released is never edited
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import logging
import secrets
import sqlite3
import string

from .._model.errors import StoreVersionError
from .transaction import transaction

__all__ = [
    'MIGRATIONS',
    'Migration',
    'migrate',
    'schema_version',
]

logger = logging.getLogger(__name__)

Migration = Callable[[sqlite3.Connection], None]

STORE_ID_BYTES: int = 16
INSTALL_ID_LENGTH: int = 6
INSTALL_ID_ALPHABET: str = string.ascii_lowercase + string.digits


def _initial(connection: sqlite3.Connection) -> None:
    """The first version: the meta table and the transfers

    The identity of the store and of this installation are made here, with the
    database: ``store_id`` tells a handle that it belongs to this database,
    ``install_id`` is the prefix of the partial files this installation owns
    """
    connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID")
    connection.execute(
        """
        CREATE TABLE transfers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            direction TEXT NOT NULL,
            username TEXT NOT NULL,
            remote_path TEXT NOT NULL,
            state TEXT NOT NULL,
            size INTEGER,
            failure TEXT,
            failure_remote_reason TEXT,
            failure_message TEXT,
            retry_attempts INTEGER NOT NULL DEFAULT 0,
            retry_next_at REAL,
            retry_last_failure TEXT,
            created_at REAL NOT NULL,
            started_at REAL,
            finished_at REAL,
            directory_override TEXT,
            filename_override TEXT,
            layout_dir TEXT,
            incomplete_path TEXT,
            partial_size INTEGER,
            finalisation TEXT,
            local_path TEXT
        )
        """
    )
    connection.execute("CREATE INDEX transfers_peer ON transfers (username, remote_path, direction)")

    install_id = ''.join(secrets.choice(INSTALL_ID_ALPHABET) for _ in range(INSTALL_ID_LENGTH))
    connection.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        [
            ('store_id', secrets.token_hex(STORE_ID_BYTES)),
            ('install_id', install_id),
        ],
    )


def _shared_files(connection: sqlite3.Connection) -> None:
    """The shares, their folders and their files

    The tables of the search terms are not here: which ones there are depends
    on what SQLite can do, so the index makes them when it opens. An id of a
    share or a file is never used again, somebody may still hold the old one
    """
    connection.execute(
        """
        CREATE TABLE shares (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT NOT NULL UNIQUE,
            generation INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE folders (
            id INTEGER PRIMARY KEY,
            share_id INTEGER NOT NULL REFERENCES shares (id),
            remote_path TEXT NOT NULL,
            local_path TEXT,
            UNIQUE (share_id, remote_path)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            folder_id INTEGER NOT NULL REFERENCES folders (id),
            name TEXT NOT NULL,
            local_name TEXT,
            size INTEGER NOT NULL,
            modified INTEGER NOT NULL,
            attributes BLOB,
            UNIQUE (folder_id, name)
        )
        """
    )


def _default_names(connection: sqlite3.Connection) -> None:
    """The names of the shares that the configuration does not name"""
    connection.execute("ALTER TABLE shares ADD COLUMN default_name TEXT")


def _scans(connection: sqlite3.Connection) -> None:
    """When a share was scanned and with which rules, and finding the files that are not read yet"""
    connection.execute("ALTER TABLE shares ADD COLUMN scanned_at REAL")
    connection.execute("ALTER TABLE shares ADD COLUMN scanned_with TEXT")
    connection.execute("CREATE INDEX files_unread ON files (id) WHERE attributes IS NULL")


MIGRATIONS: tuple[Migration, ...] = (_initial, _shared_files, _default_names, _scans)
"""Every migration, the first one creates the database"""


def schema_version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def migrate(connection: sqlite3.Connection, migrations: Sequence[Migration] = MIGRATIONS) -> int:
    """Bring the database up to date

    The connection has to be in autocommit mode (``isolation_level=None``).
    A migration runs in one transaction, with the new version: when it fails,
    also at the commit, it is rolled back and the database stays at the
    version before it. A migration must not use ``executescript()``, which
    commits what is open and takes the transaction out of the hands of the
    runner

    :return: the version of the database
    :raise StoreVersionError: the database was written by a newer version
    """
    version = schema_version(connection)
    if version > len(migrations):
        raise StoreVersionError(version, len(migrations))

    for number in range(version + 1, len(migrations) + 1):
        migration = migrations[number - 1]

        def step(connection: sqlite3.Connection, migration: Migration = migration, number: int = number) -> None:
            migration(connection)
            # No parameters in a PRAGMA, the number is ours
            connection.execute(f"PRAGMA user_version = {number}")

        transaction(connection, step)
        logger.info("the database is at schema version %d", number)

    return len(migrations)
