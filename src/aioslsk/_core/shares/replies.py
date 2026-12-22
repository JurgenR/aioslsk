"""The replies to somebody who looks at the shares, as the bytes that are sent

A list of all shares can be large. It is made a part at a time in the thread
that reads the index, and never exists as messages: a million of those would
take seconds of the event loop and a lot of memory
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Collection, Iterable, Mapping, Sequence
import struct
import zlib

from ..._store.shares_index import SharesIndex, StoredFile
from ...protocol import messages as m
from .layout import SEPARATOR, extension_of

__all__ = ['Folder', 'ReplyCache', 'encode_directory_reply', 'encode_shares_reply']

Folder = tuple[int, str]
"""The id of a share and a folder in it"""

FOLDERS_PER_READ: int = 200
"""Folders that are read in one go, other readers wait for that"""
MAX_CACHED: int = 64 * 1024 * 1024
"""Bytes of replies that are kept"""
NO_FOLDER: Folder = (0, '')
"""Of a folder that only has other folders. No share has this id"""

_UINT32 = struct.Struct('<I')
_SIZE = struct.Struct('<Q')
_NOTHING: bytes = _UINT32.pack(0)


class ReplyCache:
    """The last replies with all shares, by what is seen in them. The ones that
    were not used for the longest time go first

    :param limit: bytes to keep. A reply that is larger is not kept
    """

    def __init__(self, limit: int = MAX_CACHED) -> None:
        self._limit: int = limit
        self._replies: OrderedDict[object, bytes] = OrderedDict()
        self._revision: int = -1
        self.size: int = 0
        self.hits: int = 0
        self.misses: int = 0
        self.evictions: int = 0

    def __len__(self) -> int:
        return len(self._replies)

    def get(self, key: object, revision: int) -> bytes | None:
        reply = self._replies.get(key) if revision == self._revision else None
        if reply is None:
            self.misses += 1
            return None

        self.hits += 1
        self._replies.move_to_end(key)
        return reply

    def put(self, key: object, revision: int, reply: bytes) -> None:
        """Keep a reply. The ones of an older revision are dropped, and so is
        this one when it is the older
        """
        if revision < self._revision:
            return

        if revision > self._revision:
            self._replies.clear()
            self.size = 0
            self._revision = revision

        if len(reply) > self._limit or key in self._replies:
            return

        self._replies[key] = reply
        self.size += len(reply)
        while self.size > self._limit:
            _, oldest = self._replies.popitem(last=False)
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
    await _add_directories(index, payload, await _directories(index, prefixes, visible))
    payload.add(_NOTHING)  # a field that nobody knows the meaning of
    await _add_directories(index, payload, await _directories(index, prefixes, locked))
    return payload.message(m.PeerSharesReply.Request)


def encode_directory_reply(ticket: int, directory: str, files: Sequence[StoredFile] | None) -> bytes:
    """The ``PeerDirectoryContentsReply`` for one directory, to run in a thread

    :param files: ``None`` when there is no such directory
    """
    payload = _Payload()
    payload.add(_UINT32.pack(ticket) + _string(directory))
    payload.add(_NOTHING if files is None else _UINT32.pack(1) + _directory(directory, files))
    return payload.message(m.PeerDirectoryContentsReply.Request)


class _Payload:
    """The contents of a message, compressed while they are made"""

    def __init__(self) -> None:
        self._compressor = zlib.compressobj()
        self._parts: list[bytes] = []

    def add(self, data: bytes) -> None:
        self._parts.append(self._compressor.compress(data))

    def message(self, message: type[m.PeerSharesReply.Request | m.PeerDirectoryContentsReply.Request]) -> bytes:
        """The whole message, nothing can be added after this"""
        contents = b''.join([message.MESSAGE_ID.serialize(), *self._parts, self._compressor.flush()])
        return _UINT32.pack(len(contents)) + contents


async def _directories(index: SharesIndex, prefixes: Mapping[int, str], shares: Collection[int]) -> dict[str, Folder]:
    """The paths of all directories, also the ones that only have others in
    them, and the folders that they are
    """
    directories: dict[str, Folder] = {}
    for share_id in sorted(shares):
        root = prefixes[share_id].removesuffix(SEPARATOR)
        for folder in await index.folders(share_id):
            path = f'{root}{SEPARATOR}{folder}' if folder else root
            directories[path] = (share_id, folder)
            end = path.rfind(SEPARATOR)
            while end > 0 and path[:end] not in directories:
                directories[path[:end]] = NO_FOLDER
                end = path.rfind(SEPARATOR, 0, end)

    return dict(sorted(directories.items()))


async def _add_directories(index: SharesIndex, payload: _Payload, directories: dict[str, Folder]) -> None:
    # How many there are comes first, so a directory that is gone when its turn
    # comes is there without files
    payload.add(_UINT32.pack(len(directories)))
    paths = list(directories)
    for start in range(0, len(paths), FOLDERS_PER_READ):
        batch = paths[start : start + FOLDERS_PER_READ]

        def add(contents: Sequence[tuple[StoredFile, ...]], batch: list[str] = batch) -> None:
            payload.add(b''.join(map(_directory, batch, contents)))

        await index.encode_folders([directories[path] for path in batch], add)


def _directory(path: str, files: Iterable[StoredFile]) -> bytes:
    encoded = [_file(file) for file in files]
    return b''.join([_string(path), _UINT32.pack(len(encoded)), *encoded])


def _file(file: StoredFile) -> bytes:
    return b''.join(
        [
            b'\x01',
            _string(file.name),
            _SIZE.pack(file.size),
            _string(extension_of(file.name)),
            file.attributes or _NOTHING,
        ]
    )


def _string(value: str) -> bytes:
    encoded = value.encode('utf-8')
    return _UINT32.pack(len(encoded)) + encoded
