"""The schema and the migrations

``schema.json`` in the snapshots has what each released migration makes. When a
migration is added, add what it makes::

    UPDATE_SNAPSHOT=1 uv run pytest tests/unit/store/test_schema.py
"""

import inspect
import json
import os
from pathlib import Path
import sqlite3

import pytest

from aioslsk._model.errors import StoreVersionError
from aioslsk._store import schema
from aioslsk._store.schema import INSTALL_ID_LENGTH, MIGRATIONS, migrate, schema_version


SNAPSHOT = Path(__file__).parents[1] / 'snapshots' / 'schema.json'


@pytest.fixture
def connection() -> sqlite3.Connection:
    connection = sqlite3.connect(':memory:', isolation_level=None)
    yield connection
    connection.close()


def tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {name for (name,) in rows}


def columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]


def made(connection: sqlite3.Connection) -> list[str]:
    """What there is in the database, without how the SQL is laid out"""
    rows = connection.execute(
        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    return [' '.join(sql.split()) for (sql,) in rows]


def test_a_released_migration_is_not_edited():
    """Somebody has a database that was made with it, which stays as it is"""
    versions = []
    for number in range(1, len(MIGRATIONS) + 1):
        connection = sqlite3.connect(':memory:', isolation_level=None)
        migrate(connection, MIGRATIONS[:number])
        versions.append(made(connection))
        connection.close()

    released = json.loads(SNAPSHOT.read_text()) if SNAPSHOT.exists() else []
    if os.environ.get('UPDATE_SNAPSHOT'):
        # Only adds: what is there was released
        SNAPSHOT.write_text(json.dumps([*released, *versions[len(released) :]], indent=2) + '\n')

    assert versions == json.loads(SNAPSHOT.read_text()), "a released migration is never edited, add a new one"


class TestFirstVersion:
    def test_a_new_database_gets_every_table(self, connection: sqlite3.Connection):
        assert migrate(connection) == len(MIGRATIONS)

        assert {'meta', 'transfers'} <= tables(connection)
        assert schema_version(connection) == len(MIGRATIONS)

    def test_the_identities_are_made_with_the_database(self, connection: sqlite3.Connection):
        migrate(connection)

        meta = dict(connection.execute("SELECT key, value FROM meta").fetchall())

        assert len(meta['store_id']) == 32 and int(meta['store_id'], 16) >= 0
        assert len(meta['install_id']) == INSTALL_ID_LENGTH
        assert meta['install_id'].isalnum() and '-' not in meta['install_id']

    def test_two_databases_have_other_identities(self):
        ids = set()
        for _ in range(2):
            connection = sqlite3.connect(':memory:', isolation_level=None)
            migrate(connection)
            ids.add(connection.execute("SELECT value FROM meta WHERE key = 'store_id'").fetchone()[0])
            connection.close()

        assert len(ids) == 2

    def test_migrating_again_changes_nothing(self, connection: sqlite3.Connection):
        migrate(connection)
        store_id = connection.execute("SELECT value FROM meta WHERE key = 'store_id'").fetchone()

        assert migrate(connection) == len(MIGRATIONS)

        assert connection.execute("SELECT value FROM meta WHERE key = 'store_id'").fetchone() == store_id

    def test_ids_of_transfers_are_never_given_out_twice(self, connection: sqlite3.Connection):
        """A plain primary key hands out a deleted highest id again"""
        migrate(connection)
        insert = (
            "INSERT INTO transfers (direction, username, remote_path, state, created_at) "
            "VALUES ('download', 'alice', 'x', 'queued', 0)"
        )
        connection.execute(insert)
        connection.execute(insert)
        connection.execute("DELETE FROM transfers WHERE id = 2")

        connection.execute(insert)

        assert connection.execute("SELECT max(id) FROM transfers").fetchone() == (3,)

    def test_the_sql_is_valid_on_the_oldest_supported_sqlite(self, connection: sqlite3.Connection):
        """Nothing newer than 3.34: no RETURNING, no DROP COLUMN"""
        migrate(connection)

        assert 'id' in columns(connection, 'transfers')


def add_column(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE transfers ADD COLUMN note TEXT")


def add_table(connection: sqlite3.Connection) -> None:
    connection.execute("CREATE TABLE extra (x INTEGER)")


class TestUpgrading:
    def test_every_earlier_version_is_brought_up_to_date(self, connection: sqlite3.Connection):
        chain = (*MIGRATIONS, add_column, add_table)
        for start in range(len(chain) + 1):
            database = sqlite3.connect(':memory:', isolation_level=None)
            migrate(database, chain[:start])

            assert migrate(database, chain) == len(chain)

            assert schema_version(database) == len(chain)
            assert 'extra' in tables(database)
            assert 'note' in columns(database, 'transfers')
            database.close()

    def test_what_is_stored_survives(self, connection: sqlite3.Connection):
        migrate(connection)
        connection.execute(
            "INSERT INTO transfers (direction, username, remote_path, state, created_at) "
            "VALUES ('download', 'alice', 'x', 'queued', 1.5)"
        )
        store_id = connection.execute("SELECT value FROM meta WHERE key = 'store_id'").fetchone()

        migrate(connection, (*MIGRATIONS, add_column, add_table))

        assert connection.execute("SELECT username, created_at, note FROM transfers").fetchall() == [
            ('alice', 1.5, None)
        ]
        assert connection.execute("SELECT value FROM meta WHERE key = 'store_id'").fetchone() == store_id

    def test_a_complete_transfer_was_transferred_whole(self, connection: sqlite3.Connection):
        migrate(connection, MIGRATIONS[:1])
        connection.executemany(
            "INSERT INTO transfers (direction, username, remote_path, state, created_at, size) "
            "VALUES ('download', 'alice', ?, ?, 1.5, ?)",
            [('a', 'complete', 300), ('b', 'complete', None), ('c', 'paused', 300)],
        )

        migrate(connection)

        rows = connection.execute("SELECT remote_path, bytes_transferred FROM transfers ORDER BY id").fetchall()
        assert rows == [('a', 300), ('b', 0), ('c', 0)]

    def test_a_database_of_a_newer_version_is_refused(self, connection: sqlite3.Connection):
        migrate(connection, (*MIGRATIONS, add_column))

        with pytest.raises(StoreVersionError) as raised:
            migrate(connection)

        assert (raised.value.found, raised.value.supported) == (len(MIGRATIONS) + 1, len(MIGRATIONS))
        assert 'note' in columns(connection, 'transfers')  # nothing was touched

    def test_a_migration_that_fails_leaves_the_version_before_it(self, connection: sqlite3.Connection):
        def broken(connection: sqlite3.Connection) -> None:
            connection.execute("CREATE TABLE half (x INTEGER)")
            raise RuntimeError("broken")

        migrate(connection)

        with pytest.raises(RuntimeError, match='broken'):
            migrate(connection, (*MIGRATIONS, broken))

        assert schema_version(connection) == len(MIGRATIONS)
        assert 'half' not in tables(connection)
        assert not connection.in_transaction

    def test_a_failure_in_the_first_version_leaves_an_empty_database(self, connection: sqlite3.Connection):
        def broken(connection: sqlite3.Connection) -> None:
            connection.execute("CREATE TABLE half (x INTEGER)")
            raise RuntimeError("broken")

        with pytest.raises(RuntimeError):
            migrate(connection, (broken,))

        assert schema_version(connection) == 0
        assert tables(connection) == set()


class TestCommitFailures:
    def test_a_migration_that_fails_at_the_commit_is_rolled_back(self, connection: sqlite3.Connection):
        """The commit is where a deferred foreign key is checked"""

        def deferred(connection: sqlite3.Connection) -> None:
            connection.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
            connection.execute(
                "CREATE TABLE child (parent INTEGER REFERENCES parent (id) DEFERRABLE INITIALLY DEFERRED)"
            )
            connection.execute("INSERT INTO child VALUES (1)")

        connection.execute("PRAGMA foreign_keys = ON")
        migrate(connection)

        with pytest.raises(sqlite3.IntegrityError):
            migrate(connection, (*MIGRATIONS, deferred))

        assert schema_version(connection) == len(MIGRATIONS)
        assert not {'parent', 'child'} & tables(connection)
        assert not connection.in_transaction

    def test_the_database_can_be_migrated_again_after_a_failure(self, connection: sqlite3.Connection):
        def broken(connection: sqlite3.Connection) -> None:
            raise RuntimeError("broken")

        migrate(connection)
        with pytest.raises(RuntimeError):
            migrate(connection, (*MIGRATIONS, broken))

        assert migrate(connection) == len(MIGRATIONS)

    def test_no_migration_uses_executescript(self):
        """It commits what is open and takes the transaction from the runner"""
        source = inspect.getsource(schema)

        assert 'executescript(' not in source.replace("``executescript()``", '')
