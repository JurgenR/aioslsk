"""Reading a :class:`.PeerSharesReply` while it comes in

A list of shares can have a million files. This takes the compressed payload in
pieces of any size and gives the directories as soon as they are complete,
without ever having the whole list in memory. It does no I/O and knows nothing
of what becomes of the directories
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import enum
import struct
from typing import NoReturn
import zlib

from .errors import DecompressedTooLargeError, LimitExceededError, MalformedMessageError, ProtocolError
from .primitives import DEFAULT_MAX_DECOMPRESSED_SIZE, FileData, decode_string

__all__ = ['DirectoryPart', 'ShareListReader']

MAX_NAME: int = 64 * 1024
"""Bytes of the name of a directory or a file"""
MAX_FILE: int = 1024 * 1024
"""Bytes of what is said about one file"""
PART_SIZE: int = 64 * 1024
"""Bytes of files that are given at once, a directory with more comes in parts.
One file that is larger is a part of its own
"""
STEP: int = 256 * 1024
"""Bytes that are unpacked at a time"""
BATCH: int = 4
"""Steps that the users of the reader do in a thread at once"""

_NUMBER = struct.Struct('<I')


class _Section(enum.Enum):
    DIRECTORIES = 'directories'
    TABLE = 'attribute translation table'
    LOCKED = 'locked directories'
    DONE = 'done'


@dataclass(frozen=True, slots=True)
class DirectoryPart:
    """A directory, or a part of one that has many files

    :param number: counts the parts of the directory, from 0
    :param last: the directory is complete with this part
    :param file_count: the files in this part
    :param data: these files, as they were sent
    """

    path: str
    locked: bool
    number: int
    last: bool
    file_count: int
    data: bytes

    def files(self) -> list[FileData]:
        """
        :raise MalformedMessageError: a file is invalid
        """
        files: list[FileData] = []
        pos = 0
        try:
            for _ in range(self.file_count):
                pos, file = FileData.deserialize(pos, self.data)
                files.append(file)

        except (struct.error, ValueError) as exc:
            raise MalformedMessageError(f"a file in {self.path!r} is invalid : {exc}") from exc

        return files


class ShareListReader:
    """Finds the directories in the payload of a :class:`.PeerSharesReply`

    :param max_unpacked: limit on the size of the whole list, unpacked
    """

    def __init__(
        self,
        *,
        max_unpacked: int = DEFAULT_MAX_DECOMPRESSED_SIZE,
        max_name: int = MAX_NAME,
        max_file: int = MAX_FILE,
        part_size: int = PART_SIZE,
    ) -> None:
        self._max_unpacked: int = max_unpacked
        self._max_name: int = max_name
        self._max_file: int = max_file
        self._part_size: int = part_size
        self._inflater = zlib.decompressobj()
        self._unpacked: int = 0

        self._buffer: bytes = b''
        """What is unpacked and not given yet"""
        self._pos: int = 0
        """How far the buffer was looked at"""
        self._section: _Section = _Section.DIRECTORIES
        self._directories_left: int | None = None
        """Of the section, ``None`` when the count is still to come"""
        self._entries_left: int | None = None
        """Of the attribute translation table"""
        self._path: str | None = None
        """The directory that is being read"""
        self._start: int = 0
        """Where the files that are not given yet begin"""
        self._files_found: int = 0
        """The files from there that are complete"""
        self._files_left: int = 0
        self._part_is_full: bool = False
        self._number: int = 0

    def feed(self, data: bytes) -> Iterator[list[DirectoryPart]]:
        """Take the next piece of the payload. What it gives has to be used up
        before the next piece

        A small piece can unpack to a lot. So this gives what was found, which
        can be nothing, after every :data:`STEP` bytes that were unpacked. The
        caller can stop there or do something else first

        :raise LimitExceededError: the list or something in it is too large
        :raise MalformedMessageError: this is not a list of shares
        """
        inflater = self._inflater
        while not inflater.eof:
            try:
                output = inflater.decompress(data, STEP)

            except zlib.error as exc:
                raise MalformedMessageError(f"invalid compressed payload : {exc}") from exc

            data = inflater.unconsumed_tail
            self._unpacked += len(output)
            if self._unpacked > self._max_unpacked:
                raise DecompressedTooLargeError(self._max_unpacked)

            parts: list[DirectoryPart] = []
            error: ProtocolError | None = None
            try:
                for part in self._parse(output):
                    parts.append(part)

            except ProtocolError as exc:
                error = exc

            # What came before the damage is good
            if parts or error is None:
                yield parts

            if error is not None:
                raise error

            if not data and len(output) < STEP:
                return

    def end(self) -> None:
        """The payload is over

        :raise MalformedMessageError: the list is not complete
        """
        if not self._inflater.eof:
            raise MalformedMessageError("compressed payload is incomplete")

        # Not everybody sends the table and the locked directories
        at_boundary = not self._buffer and (
            (self._section is _Section.TABLE and self._entries_left is None)
            or (self._section is _Section.LOCKED and self._directories_left is None)
        )
        if self._section is not _Section.DONE and not at_boundary:
            raise MalformedMessageError(f"the list ends before the end of the {self._section.value}")

    def _parse(self, data: bytes) -> Iterator[DirectoryPart]:
        if self._section is _Section.DONE:
            # Other clients can send more than is known
            return

        self._buffer += data
        while True:
            if self._path is None:
                if not self._start_directory():
                    break

            else:
                complete = self._find_files()
                if complete or self._part_is_full:
                    yield self._take_part(last=complete)

                else:
                    break

        # Once for all that was unpacked: a copy for each directory would take
        # most of the time
        keep = self._pos if self._path is None else self._start
        self._buffer = self._buffer[keep:]
        self._pos -= keep
        self._start = 0

    def _start_directory(self) -> bool:
        """Read what comes before the files of the next directory

        :return: whether something was read, otherwise more has to come
        """
        buffer, pos = self._buffer, self._pos
        if self._section is _Section.DONE or len(buffer) - pos < _NUMBER.size:
            return False

        (number,) = _NUMBER.unpack_from(buffer, pos)
        pos += _NUMBER.size
        if self._section is _Section.TABLE:
            if self._entries_left is None:
                self._entries_left = number

            else:
                # The value of the entry comes before its name, neither is used
                if len(buffer) - pos < _NUMBER.size:
                    return False

                size = _NUMBER.unpack_from(buffer, pos)[0]
                self._check_name(size)
                pos += _NUMBER.size + size
                if len(buffer) < pos:
                    return False

                self._entries_left -= 1

            if not self._entries_left:
                self._section = _Section.LOCKED

        elif self._directories_left is None:
            self._directories_left = number
            self._end_section()

        else:
            self._check_name(number)
            end = pos + number
            if len(buffer) - end < _NUMBER.size:
                return False

            self._path = decode_string(buffer[pos:end])
            self._files_left = _NUMBER.unpack_from(buffer, end)[0]
            self._start = pos = end + _NUMBER.size

        self._pos = pos
        return True

    def _find_files(self) -> bool:
        """Move on over the files that are complete, until the part is full

        :return: whether that is all of the directory
        """
        buffer, size, left = self._buffer, len(self._buffer), self._files_left
        number, max_name = _NUMBER.unpack_from, self._max_name
        pos, full = self._pos, self._start + self._part_size
        before = left
        try:
            while left:
                # A byte that is not used, the name, 8 bytes for the size, the
                # extension and the attributes of 8 bytes each
                name = number(buffer, pos + 1)[0]
                if name > max_name:
                    self._check_name(name)

                end = pos + 13 + name
                end += 4 + number(buffer, end)[0]
                end += 4 + 8 * number(buffer, end)[0]
                if end > full:
                    if pos != self._start:
                        self._part_is_full = True
                        break

                    if end - pos > self._max_file:
                        self._refuse_file()

                if end > size:
                    break

                pos = end
                left -= 1

        except struct.error:
            # Not all of the file is there. What it says about its size can be
            # a lie, so it is not waited for without an end
            if size - pos > self._max_file:
                self._refuse_file()

        self._files_left = left
        self._files_found += before - left
        self._pos = pos
        return left == 0

    def _take_part(self, *, last: bool) -> DirectoryPart:
        assert self._path is not None
        data = self._buffer[self._start : self._pos]
        part = DirectoryPart(self._path, self._section is _Section.LOCKED, self._number, last, self._files_found, data)
        self._start = self._pos
        self._files_found = 0
        self._part_is_full = False
        self._number += 1
        if last:
            assert self._directories_left is not None
            self._path = None
            self._number = 0
            self._directories_left -= 1
            self._end_section()

        return part

    def _end_section(self) -> None:
        """Go to the next section when no directory is left in this one"""
        if self._directories_left == 0:
            self._directories_left = None
            self._section = _Section.TABLE if self._section is _Section.DIRECTORIES else _Section.DONE

    def _refuse_file(self) -> NoReturn:
        raise LimitExceededError(f"a file has more than {self._max_file} bytes")

    def _check_name(self, size: int) -> None:
        if size > self._max_name:
            raise LimitExceededError(f"a name has {size} bytes, the limit is {self._max_name}")
