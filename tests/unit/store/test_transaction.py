"""One transaction"""

import sqlite3
from pathlib import Path

import pytest

from aioslsk._store.transaction import transaction


@pytest.fixture
def connection(tmp_path: Path):
    connection = sqlite3.connect(tmp_path / 'x.db', isolation_level=None)
    connection.execute("CREATE TABLE t (x INTEGER)")
    yield connection
    connection.close()


def synchronous(connection: sqlite3.Connection) -> int:
    return connection.execute("PRAGMA synchronous").fetchone()[0]


class TestTransaction:
    def test_it_commits_and_returns_the_value(self, connection: sqlite3.Connection):
        value = transaction(connection, lambda c: c.execute("INSERT INTO t VALUES (1)").rowcount)

        assert value == 1
        assert connection.execute("SELECT x FROM t").fetchall() == [(1,)]
        assert not connection.in_transaction

    def test_it_rolls_back_when_the_function_fails(self, connection: sqlite3.Connection):
        def fail(c: sqlite3.Connection) -> None:
            c.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("no")

        with pytest.raises(RuntimeError):
            transaction(connection, fail)

        assert connection.execute("SELECT count(*) FROM t").fetchone()[0] == 0
        assert not connection.in_transaction

    def test_a_durable_commit_is_made_with_full_and_normal_again_after(self, connection: sqlite3.Connection):
        connection.execute("PRAGMA synchronous = NORMAL")
        levels: list[int] = []

        transaction(connection, lambda c: levels.append(synchronous(c)), durable=True)

        assert levels == [2]  # FULL, in the transaction
        assert synchronous(connection) == 1

    def test_normal_is_restored_after_a_failure_too(self, connection: sqlite3.Connection):
        connection.execute("PRAGMA synchronous = NORMAL")

        def fail(c: sqlite3.Connection) -> None:
            raise RuntimeError("no")

        with pytest.raises(RuntimeError):
            transaction(connection, fail, durable=True)

        assert synchronous(connection) == 1
