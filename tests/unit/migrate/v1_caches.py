"""Writes the caches of version 1 for a test, with paths that exist

The pickles refer to the same names as the ones of version 1. That they do is
tested with the files that version 1 itself wrote
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import enum
import hashlib
from pathlib import Path
import pickle
import sqlite3
import sys
from types import ModuleType
from typing import Any
from unittest.mock import patch


class DirectoryShareMode(enum.Enum):
    EVERYONE = 'everyone'
    FRIENDS = 'friends'
    USERS = 'users'


class SharedDirectory:
    def __init__(self, path: Path, alias: str, items: Mapping[Path | str, object]) -> None:
        """:param items: files by their path in the directory, with attributes"""
        self.directory = self.absolute_path = str(path)
        self.alias = alias
        self.share_mode = DirectoryShareMode.EVERYONE
        self.users: list[str] = []
        self.items = {SharedItem(path, Path(name), attributes) for name, attributes in items.items()}


class SharedItem:
    def __init__(self, directory: Path, path: Path, attributes: object) -> None:
        file = directory / path
        self.shared_directory = None
        self.subdir = '' if path.parent == Path() else str(path.parent)
        self.filename = path.name
        self.modified: float = file.stat().st_mtime if file.exists() else 0.0
        self.attributes = attributes


class TransferDirection(enum.Enum):
    UPLOAD = 0
    DOWNLOAD = 1


class TransferState:
    class State(enum.Enum):
        UNSET = -1
        VIRGIN = 0
        QUEUED = 1
        INITIALIZING = 3
        INCOMPLETE = 4
        DOWNLOADING = 5
        UPLOADING = 6
        COMPLETE = 7
        FAILED = 8
        ABORTED = 9
        PAUSED = 10


class Transfer:
    def __init__(self, username: str, remote_path: str, state: str, *, upload: bool = False, **values: object) -> None:
        self.username = username
        self.remote_path = remote_path
        self.direction = TransferDirection.UPLOAD if upload else TransferDirection.DOWNLOAD
        self.state = TransferState.State[state]
        self.local_path: str | None = None
        self.filesize: int | None = None
        self.bytes_transfered = 0
        self.fail_reason: str | None = None
        self.abort_reason: str | None = None
        self.start_time: float | None = None
        self.complete_time: float | None = None
        for name, value in values.items():
            assert hasattr(self, name)
            setattr(self, name, str(value) if isinstance(value, Path) else value)

    @property
    def key(self) -> bytes:
        text = self.username + self.remote_path + str(self.direction.value)
        return hashlib.sha256(text.encode()).hexdigest().encode()


PLACES: dict[str, tuple[type, ...]] = {
    'aioslsk.shares.model': (DirectoryShareMode, SharedDirectory, SharedItem),
    'aioslsk.transfer.model': (Transfer, TransferDirection),
    'aioslsk.transfer.state': (TransferState, TransferState.State),
}


@contextmanager
def _version_1() -> Iterator[None]:
    """The classes are where version 1 has them, only while this is open"""
    modules: dict[str, ModuleType] = {'aioslsk.shares': ModuleType('shares'), 'aioslsk.transfer': ModuleType('t')}
    before = [(cls, cls.__module__) for classes in PLACES.values() for cls in classes]
    for place, classes in PLACES.items():
        modules[place] = ModuleType(place)
        for cls in classes:
            cls.__module__ = place
            setattr(modules[place], cls.__name__, cls)

    try:
        with patch.dict(sys.modules, modules):
            yield

    finally:
        for cls, module in before:
            cls.__module__ = module


def dump(value: object) -> bytes:
    with _version_1():
        return pickle.dumps(value, protocol=4)


def write_raw(path: Path, values: Mapping[bytes, bytes]) -> Path:
    """The database that ``shelve`` makes from Python 3.13 on"""
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE Dict (key BLOB UNIQUE NOT NULL, value BLOB NOT NULL)")
    connection.executemany("INSERT INTO Dict VALUES (?, ?)", list(values.items()))
    connection.commit()
    connection.close()
    return path


def write_shares(path: Path, *shares: Any) -> Path:
    return write_raw(path, {b'index': dump(list(shares))})


def write_transfers(path: Path, *transfers: Transfer) -> Path:
    return write_raw(path, {transfer.key: dump(transfer) for transfer in transfers})
