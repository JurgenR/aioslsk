"""One transaction on a connection in autocommit mode"""

from __future__ import annotations

from collections.abc import Callable
import sqlite3
from typing import TypeVar

__all__ = ['transaction']

T = TypeVar('T')


def transaction(connection: sqlite3.Connection, fn: Callable[[sqlite3.Connection], T], *, durable: bool = False) -> T:
    """Run ``fn`` between ``BEGIN IMMEDIATE`` and ``COMMIT``

    Everything that can fail, the commit included, is rolled back before the
    error is raised, so the connection is never left inside a transaction

    :param durable: commit with ``synchronous = FULL``, so the commit survives
        a power loss. The setting is made back to ``NORMAL`` afterwards
    """
    if durable:
        # Not possible inside a transaction
        connection.execute("PRAGMA synchronous = FULL")

    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            value = fn(connection)
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise

        return value
    finally:
        if durable:
            connection.execute("PRAGMA synchronous = NORMAL")
