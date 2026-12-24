"""Reading the files in which version 1 kept its shares and transfers

Version 1 wrote them with ``shelve``: a small database of which every value is a
pickle. A pickle can name any function to be called when it is read, so it is
not read with ``shelve`` here. The values are taken out as bytes, and only the
few classes that version 1 stored are accepted. They become plain records that
only hold what was in the file

Which database it is depends on the Python that wrote it. The one of SQLite is
read directly, because older versions of Python do not know it
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import dbm
import enum
import errno
import io
from pathlib import Path
import pickle
import sqlite3
from typing import Any, NoReturn

__all__ = [
    'V1Direction',
    'V1File',
    'V1Share',
    'V1State',
    'V1Transfer',
    'read_shares',
    'read_transfers',
]

SHARES_KEY: bytes = b'index'
SQLITE_START: bytes = b'SQLite format 3\x00'
MAX_MOMENT: float = 253_402_214_400
"""The year 9999, there are no dates after it"""
SUFFIXES: tuple[str, ...] = ('.db', '.dat', '.dir', '.bak', '.pag')
"""What a database can add to the name that version 1 gave"""


class _ForbiddenError(Exception):
    """A pickle refers to something that version 1 does not store"""


class _Sealed:
    """What a pickle may use but not change"""

    __slots__ = ()

    def __setstate__(self, state: object) -> NoReturn:
        raise pickle.UnpicklingError("it changes something that is not a record")


class _Record:
    """An object of version 1, with the values that were stored of it"""

    __slots__ = ('values',)
    values: dict[str, Any]

    def __new__(cls) -> _Record:
        # Pickle does not call __init__
        record = super().__new__(cls)
        record.values = {}
        return record

    def __setstate__(self, state: object) -> None:
        if not isinstance(state, dict):
            raise pickle.UnpicklingError("a record has no names for its values")

        self.values = state


class _SharedDirectory(_Record):
    __slots__ = ()


class _SharedItem(_Record):
    __slots__ = ()


class _Transfer(_Record):
    __slots__ = ()


class _ShareMode(_Sealed, enum.Enum):
    """Only there to be read, the configuration says who has access"""

    EVERYONE = 'everyone'
    FRIENDS = 'friends'
    USERS = 'users'


class V1Direction(_Sealed, enum.Enum):
    UPLOAD = 0
    DOWNLOAD = 1


class V1State(_Sealed, enum.Enum):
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


class _MemberByName(_Sealed):
    """Stands in for ``getattr``, with which some versions of Python store the
    value of an enum. It gives nothing else
    """

    __slots__ = ()

    def __call__(self, owner: object, name: object) -> enum.Enum:
        for known in ENUMS:
            if owner is known and isinstance(name, str):
                return known[name]

        raise _ForbiddenError("getattr")


ENUMS: tuple[type[enum.Enum], ...] = (_ShareMode, V1Direction, V1State)
ALLOWED: dict[tuple[str, str], object] = {
    ('aioslsk.shares.model', 'SharedDirectory'): _SharedDirectory,
    ('aioslsk.shares.model', 'SharedItem'): _SharedItem,
    ('aioslsk.shares.model', 'DirectoryShareMode'): _ShareMode,
    ('aioslsk.transfer.model', 'Transfer'): _Transfer,
    ('aioslsk.transfer.model', 'TransferDirection'): V1Direction,
    ('aioslsk.transfer.state', 'TransferState.State'): V1State,
    ('builtins', 'getattr'): _MemberByName(),
}
"""Everything that a pickle may refer to, and what it gets"""


class _Unpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str, /) -> Any:
        try:
            return ALLOWED[module, name]

        except KeyError:
            raise _ForbiddenError(f"{module}.{name}") from None


@dataclass(frozen=True, slots=True)
class V1File:
    """A shared file

    :param folder: relative to the share, as a path of the system
    :param modified: seconds since the epoch
    :param attributes: the codes of the protocol with their values, ``None``
        when they were not read
    """

    folder: str
    name: str
    modified: float
    attributes: dict[int, int] | None


@dataclass(frozen=True, slots=True)
class V1Share:
    path: Path
    alias: str
    files: tuple[V1File, ...]
    broken: int
    """Files that are not stored in the way of version 1"""


@dataclass(frozen=True, slots=True)
class V1Transfer:
    """Times are seconds since the epoch"""

    direction: V1Direction
    username: str
    remote_path: str
    state: V1State
    local_path: Path | None
    size: int | None
    transferred: int
    fail_reason: str | None
    started_at: float | None
    finished_at: float | None


def read_shares(path: Path) -> tuple[list[V1Share], list[str]]:
    """
    :param path: the file, with or without what the database added to its name
    :return: the shares, and why others could not be read
    :raise OSError: the file is not there, or cannot be read
    :raise ValueError: it is not a file of version 1, or this Python cannot
        read it
    """
    stored = _read(path).get(SHARES_KEY)
    if stored is None:
        raise ValueError(f"{path} has no shares of version 1")

    try:
        directories = _load(stored, path)

    except pickle.UnpicklingError as exc:
        raise ValueError(f"the shares in {path} are damaged : {exc}") from exc

    if not isinstance(directories, list):
        raise ValueError(f"{path} has no shares of version 1")

    shares: list[V1Share] = []
    skipped: list[str] = []
    for directory in directories:
        share = _share(directory)
        if share is None:
            skipped.append("a shared directory : it is not stored in the way of version 1")

        else:
            shares.append(share)

    return shares, skipped


def read_transfers(path: Path) -> tuple[list[V1Transfer], list[str]]:
    """See :func:`read_shares`"""
    transfers: list[V1Transfer] = []
    skipped: list[str] = []
    for stored in _read(path).values():
        try:
            transfers.append(_transfer(_load(stored, path)))

        except (pickle.UnpicklingError, ValueError) as exc:
            if isinstance(exc.__cause__, _ForbiddenError):
                raise

            skipped.append(f"a transfer : {exc}")

    return transfers, skipped


# The database


def _read(path: Path) -> dict[bytes, bytes]:
    """All values of a database, by their key. It is only read"""
    # The name can be the one of a file that the database made
    names = [path, path.with_suffix('')] if path.suffix in SUFFIXES else [path]
    for name in names:
        if _is_sqlite(name):
            return _read_sqlite(name)

        # Empty when it is of something else, None when there is nothing
        if dbm.whichdb(str(name)) not in (None, ''):
            return _read_dbm(name)

    if not path.exists():
        raise FileNotFoundError(errno.ENOENT, "there is no file of version 1", str(path))

    raise ValueError(f"{path} is not a file of version 1")


def _read_dbm(path: Path) -> dict[bytes, bytes]:
    try:
        with dbm.open(str(path), 'r') as database:
            return {_bytes(key): _bytes(database[key]) for key in database.keys()}

    except (*dbm.error, ValueError, TypeError, SyntaxError) as exc:
        if isinstance(exc, OSError) and exc.errno is not None:
            raise

        raise ValueError(
            f"{path} is damaged, or this Python cannot read it and the one that version 1 was used with can : {exc}"
        ) from exc


def _bytes(value: str | bytes) -> bytes:
    return value.encode() if isinstance(value, str) else value


def _is_sqlite(path: Path) -> bool:
    if not path.is_file():
        return False

    with open(path, 'rb') as file:
        return file.read(len(SQLITE_START)) == SQLITE_START


def _read_sqlite(path: Path) -> dict[bytes, bytes]:
    # Nothing is made next to a file that was closed. When it was not, the last
    # changes are in a file of their own, which is read too
    log = path.with_name(f'{path.name}-wal')
    mode = 'mode=ro' if log.exists() else 'mode=ro&immutable=1'
    try:
        with closing(sqlite3.connect(f'{path.absolute().as_uri()}?{mode}', uri=True)) as connection:
            return {bytes(key): bytes(value) for key, value in connection.execute("SELECT key, value FROM Dict")}

    except (sqlite3.Error, TypeError) as exc:
        raise ValueError(f"{path} is not a file of version 1 : {exc}") from exc


# The values


def _load(data: bytes, path: Path) -> object:
    """
    :raise ValueError: it refers to something that version 1 does not store
    :raise pickle.UnpicklingError: it is damaged
    """
    try:
        return _Unpickler(io.BytesIO(data)).load()

    except _ForbiddenError as exc:
        raise ValueError(f"{path} refers to {exc}, which version 1 does not store") from exc

    except Exception as exc:
        # Damaged data can raise nearly everything
        raise pickle.UnpicklingError(f"it is damaged : {exc}") from exc


def _share(directory: object) -> V1Share | None:
    if not isinstance(directory, _SharedDirectory):
        return None

    path, alias, items = (directory.values.get(name) for name in ('absolute_path', 'alias', 'items'))
    if not isinstance(path, str) or not path or not isinstance(alias, str) or not isinstance(items, set):
        return None

    files = [_file(item) for item in items]
    known = tuple(file for file in files if file is not None)
    return V1Share(Path(path), alias, known, len(files) - len(known))


def _file(item: object) -> V1File | None:
    if not isinstance(item, _SharedItem):
        return None

    folder, name = item.values.get('subdir'), item.values.get('filename')
    modified = item.values.get('modified')
    if not isinstance(folder, str) or not isinstance(name, str) or not name or not isinstance(modified, (int, float)):
        return None

    return V1File(folder, name, modified, _attributes(item.values.get('attributes')))


def _attributes(value: object) -> dict[int, int] | None:
    """What is not a list of pairs is read again from the file"""
    if not isinstance(value, list):
        return None

    attributes: dict[int, int] = {}
    for pair in value:
        match pair:
            case (int(key), int(number)):
                attributes[key] = number

            case _:
                return None

    return attributes


def _transfer(value: object) -> V1Transfer:
    """:raise ValueError: it is not a transfer of version 1"""
    if not isinstance(value, _Transfer):
        raise ValueError("it is not stored in the way of version 1")

    values = value.values
    username, remote_path = values.get('username'), values.get('remote_path')
    direction, state = values.get('direction'), values.get('state')
    if (
        not isinstance(username, str)
        or not username
        or not isinstance(remote_path, str)
        or not remote_path
        or not isinstance(direction, V1Direction)
        or not isinstance(state, V1State)
    ):
        raise ValueError("it is not stored in the way of version 1")

    local_path = _text(values.get('local_path'))
    return V1Transfer(
        direction,
        username,
        remote_path,
        state,
        None if local_path is None else Path(local_path),
        _size(values.get('filesize')),
        _size(values.get('bytes_transfered')) or 0,
        _text(values.get('fail_reason')),
        _moment(values.get('start_time')),
        _moment(values.get('complete_time')),
    )


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _size(value: object) -> int | None:
    return value if isinstance(value, int) and value >= 0 else None


def _moment(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and 0 <= value < MAX_MOMENT else None
