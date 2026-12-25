"""The replies to somebody who looks at the shares, as the bytes that are sent

A list of all shares can be large. It is made a part at a time in the thread
that reads the index, and never exists as messages: a million of those would
take seconds of the event loop and a lot of memory
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
import struct
import zlib

from ..._store.shares_index import ListedFile, SharesIndex, StoredFile
from ..._util.tasks import give_way, run_uninterruptible
from ...protocol import messages as m
from ...protocol.primitives import MessageDataclass
from ..remote_files import extension_of
from .layout import SEPARATOR

__all__ = [
    'FoundFile',
    'FoundFiles',
    'Moment',
    'Reply',
    'ReplyCache',
    'UploadLoad',
    'encode_directory_reply',
    'encode_search_reply',
    'encode_shares_reply',
]

Folder = tuple[int, str]
"""The id of a share and a folder in it"""

FOLDERS_AT_ONCE: int = 200
"""Folders after which the event loop gets a turn"""
FOLDERS_PER_READ: int = 200
"""Folders that are read in one go, other readers wait for that"""
MAX_UINT32: int = 2**32 - 1
MAX_CACHED: int = 64 * 1024 * 1024
"""Bytes of replies that are kept"""
MAX_REPLY_AGE: float = 600
"""Seconds that a reply can be used after something changed that may wait"""
NO_SHARE: int = 0
"""Of a folder that only has other folders. No share has this id"""

_UINT32 = struct.Struct('<I')
_SIZE = struct.Struct('<Q')
_FILE_START = struct.Struct('<BI')
_NOTHING: bytes = _UINT32.pack(0)


@dataclass(frozen=True, slots=True)
class FoundFile:
    """A file that a search found, and what its path starts with for others"""

    prefix: str
    file: StoredFile


@dataclass(frozen=True, slots=True)
class FoundFiles:
    """What a search found

    :param rules: what the configuration of the shares was then, see
        :meth:`.Shares.is_current`
    """

    files: tuple[FoundFile, ...]
    rules: int


@dataclass(frozen=True, slots=True)
class Reply:
    """A message for a peer, and whether the peer may still have it

    :param is_current: to ask right before the first byte is sent: who may see
        what can change while the message waits for its turn
    """

    data: bytes
    is_current: Callable[[], bool]


@dataclass(frozen=True, slots=True)
class UploadLoad:
    """How busy the uploads are, which goes with every search result

    :param average_speed: in bytes per second
    """

    has_slots_free: bool
    average_speed: int
    queue_size: int


@dataclass(frozen=True, slots=True)
class Moment:
    """When a reply was made or is asked for

    :param replaced: goes up when no reply of before can be used any more
    :param revision: goes up with every change
    :param time: seconds on a clock that only goes forward
    """

    replaced: int
    revision: int
    time: float


class ReplyCache:
    """The last replies with all shares, by what is seen in them. The ones that
    were not used for the longest time go first

    Making one takes seconds when there are many files, and with every finished
    download there is one more. So a reply is used for a while after a change
    like that

    :param limit: bytes to keep. A reply that is larger is not kept
    """

    def __init__(self, limit: int = MAX_CACHED) -> None:
        self._limit: int = limit
        self._replies: OrderedDict[object, tuple[Moment, bytes]] = OrderedDict()
        self._replaced: int = -1
        self.size: int = 0
        self.hits: int = 0
        self.misses: int = 0
        self.evictions: int = 0

    def __len__(self) -> int:
        return len(self._replies)

    def get(self, key: object, now: Moment) -> bytes | None:
        made, reply = self._replies.get(key, (None, b''))
        if (
            made is None
            or made.replaced != now.replaced
            or (made.revision != now.revision and now.time - made.time >= MAX_REPLY_AGE)
        ):
            self.misses += 1
            return None

        self.hits += 1
        self._replies.move_to_end(key)
        return reply

    def put(self, key: object, made: Moment, reply: bytes) -> None:
        """Keep a reply. The ones that cannot be used any more are dropped, and
        so is this one when that goes for it

        :param made: when making it began
        """
        if made.replaced < self._replaced:
            return

        if made.replaced > self._replaced:
            self._replies.clear()
            self.size = 0
            self._replaced = made.replaced

        _, old = self._replies.pop(key, (None, b''))
        self.size -= len(old)
        if len(reply) > self._limit:
            return

        self._replies[key] = made, reply
        self.size += len(reply)
        while self.size > self._limit:
            _, (_, oldest) = self._replies.popitem(last=False)
            self.size -= len(oldest)
            self.evictions += 1


async def encode_shares_reply(
    index: SharesIndex, prefixes: Mapping[int, str], visible: Collection[int], locked: Collection[int]
) -> bytes:
    """The ``PeerSharesReply`` with the files of some shares

    :param prefixes: what the paths in a share start with, by the id of the
        share
    """
    payload = _Payload()
    await _add_directories(index, payload, prefixes, await _directories(index, prefixes, visible))
    payload.add(_NOTHING)  # a field that nobody knows the meaning of
    await _add_directories(index, payload, prefixes, await _directories(index, prefixes, locked))
    # It can be tens of MB, which takes too long for the event loop
    return await run_uninterruptible(None, payload.message, m.PeerSharesReply.Request)


def encode_directory_reply(ticket: int, directory: str, files: Sequence[StoredFile] | None) -> bytes:
    """The ``PeerDirectoryContentsReply`` for one directory, to run in a thread

    :param files: ``None`` when there is no such directory
    """
    payload = _Payload()
    payload.add(_UINT32.pack(ticket) + _string(directory))
    payload.add(_NOTHING if files is None else _UINT32.pack(1) + _directory(directory, files))
    return payload.message(m.PeerDirectoryContentsReply.Request)


def encode_search_reply(
    username: str, ticket: int, load: UploadLoad, visible: Sequence[FoundFile], locked: Sequence[FoundFile]
) -> bytes:
    """The ``PeerSearchReply`` with what a search found, to run in a thread

    :param username: our own name
    """
    payload = _Payload()
    payload.add(_string(username) + _UINT32.pack(ticket) + _found(visible))
    payload.add(bytes([load.has_slots_free]))
    payload.add(_UINT32.pack(min(load.average_speed, MAX_UINT32)) + _UINT32.pack(min(load.queue_size, MAX_UINT32)))
    payload.add(_NOTHING)  # a field that nobody knows the meaning of
    payload.add(_found(locked))
    return payload.message(m.PeerSearchReply.Request)


class _Payload:
    """The contents of a message, compressed while they are made"""

    def __init__(self) -> None:
        self._compressor = zlib.compressobj()
        self._parts: list[bytes] = []

    def add(self, data: bytes) -> None:
        self._parts.append(self._compressor.compress(data))

    def message(self, message: type[MessageDataclass]) -> bytes:
        """The whole message, nothing can be added after this"""
        contents = [message.MESSAGE_ID.serialize(), *self._parts, self._compressor.flush()]
        return b''.join([_UINT32.pack(sum(map(len, contents))), *contents])


async def _directories(index: SharesIndex, prefixes: Mapping[int, str], shares: Collection[int]) -> dict[str, int]:
    """The paths of all directories, also the ones that only have others in
    them, and the ids of the shares that they are in
    """
    folders = [(share_id, await index.folders(share_id)) for share_id in sorted(shares)]
    return await run_uninterruptible(None, _with_parents, prefixes, folders)


def _with_parents(prefixes: Mapping[int, str], folders: list[tuple[int, list[str]]]) -> dict[str, int]:
    """What :func:`_directories` gives, a directory after the one that it is in

    It does not sort: that holds up the event loop from any thread, for as
    long as it takes. So does the garbage collector when it has many objects to
    look at, which it does not do for texts and numbers
    """
    directories: dict[str, int] = {}
    for share_id, names in folders:
        root = prefixes[share_id].removesuffix(SEPARATOR)
        for number, name in enumerate(names, 1):
            if number % FOLDERS_AT_ONCE == 0:
                give_way()

            path = f'{root}{SEPARATOR}{name}' if name else root
            missing: list[str] = []
            end = path.rfind(SEPARATOR)
            while end > 0 and path[:end] not in directories:
                missing.append(path[:end])
                end = path.rfind(SEPARATOR, 0, end)

            for parent in reversed(missing):
                directories[parent] = NO_SHARE

            directories[path] = share_id

    return directories


def _folder(path: str, share_id: int, prefixes: Mapping[int, str]) -> Folder:
    """The folder of a directory that :func:`_with_parents` gave"""
    return share_id, '' if share_id == NO_SHARE else path[len(prefixes[share_id]) :]


async def _add_directories(
    index: SharesIndex, payload: _Payload, prefixes: Mapping[int, str], directories: dict[str, int]
) -> None:
    # How many there are comes first, so a directory that is gone when its turn
    # comes is there without files
    payload.add(_UINT32.pack(len(directories)))
    paths = list(directories)
    for start in range(0, len(paths), FOLDERS_PER_READ):
        batch = paths[start : start + FOLDERS_PER_READ]

        def add(files: Iterable[ListedFile], batch: list[str] = batch) -> None:
            payload.add(_listed(batch, files))

        await index.encode_folders([_folder(path, directories[path], prefixes) for path in batch], add)


def _listed(paths: Sequence[str], files: Iterable[ListedFile]) -> bytes:
    """What :func:`_directory` gives for each of the directories. It makes
    nothing but bytes, as a list can have millions of files
    """
    encoded: list[list[bytes]] = [[] for _ in paths]
    for position, name, size, attributes in files:
        name_bytes = name.encode('utf-8')
        # As extension_of() does, which takes as long as all the rest here
        stem, _, extension = name.rpartition('.')
        encoded[position].append(
            b''.join(
                (
                    _FILE_START.pack(1, len(name_bytes)),
                    name_bytes,
                    _SIZE.pack(size),
                    _extension(extension) if stem.strip('.') else _NOTHING,
                    attributes or _NOTHING,
                )
            )
        )

    parts: list[bytes] = []
    for path, of_directory in zip(paths, encoded, strict=True):
        parts += (_string(path), _UINT32.pack(len(of_directory)), *of_directory)

    return b''.join(parts)


@lru_cache(maxsize=256)
def _extension(extension: str) -> bytes:
    return _string(extension.lower())


def _directory(path: str, files: Iterable[StoredFile]) -> bytes:
    encoded = [_file(file.name, file) for file in files]
    return b''.join([_string(path), _UINT32.pack(len(encoded)), *encoded])


def _found(files: Sequence[FoundFile]) -> bytes:
    encoded = [_file(found.prefix + found.file.path, found.file) for found in files]
    return b''.join([_UINT32.pack(len(encoded)), *encoded])


def _file(name: str, file: StoredFile) -> bytes:
    return b''.join(
        [
            b'\x01',
            _string(name),
            _SIZE.pack(file.size),
            _string(extension_of(file.name)),
            file.attributes or _NOTHING,
        ]
    )


def _string(value: str) -> bytes:
    encoded = value.encode('utf-8')
    return _UINT32.pack(len(encoded)) + encoded
