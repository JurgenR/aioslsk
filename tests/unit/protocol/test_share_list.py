"""Reading a list of shares in pieces"""

import random
import struct
import tracemalloc
import zlib

import pytest

from aioslsk.protocol import share_list
from aioslsk.protocol.errors import DecompressedTooLargeError, LimitExceededError, MalformedMessageError, ProtocolError
from aioslsk.protocol.messages import PeerSharesReply
from aioslsk.protocol.primitives import Attribute, AttributeTranslationTableEntry, DirectoryData, FileData
from aioslsk.protocol.share_list import PART_SIZE, STEP, DirectoryPart, ShareListReader

HEADER = 8
"""The length and the message code, which are not part of the payload"""


def payload(message: PeerSharesReply.Request) -> bytes:
    return message.serialize()[HEADER:]


def packed(data: bytes) -> bytes:
    return zlib.compress(data)


def number(value: int) -> bytes:
    return struct.pack('<I', value)


def file(name: str, attributes: int = 2) -> FileData:
    return FileData(1, name, 2**40, 'mp3', [Attribute(key, 320) for key in range(attributes)])


def read(data: bytes, size: int | None = None, reader: ShareListReader | None = None) -> list[DirectoryPart]:
    """Read all of a payload in pieces of ``size`` bytes"""
    reader = reader or ShareListReader()
    parts: list[DirectoryPart] = []
    size = size or len(data) or 1
    for start in range(0, len(data), size):
        for found in reader.feed(data[start : start + size]):
            parts.extend(found)

    reader.end()
    return parts


def joined(parts: list[DirectoryPart]) -> tuple[list[DirectoryData], list[DirectoryData]]:
    """The directories, open and locked, and a check of how the parts are counted"""
    found: tuple[list[DirectoryData], list[DirectoryData]] = ([], [])
    files: list[FileData] = []
    expected = 0
    for part in parts:
        assert part.number == expected
        assert len(part.files()) == part.file_count
        files += part.files()
        expected += 1
        if part.last:
            found[part.locked].append(DirectoryData(part.path, files))
            files, expected = [], 0

    assert expected == 0
    return found


LIST = PeerSharesReply.Request(
    [
        DirectoryData('Music', []),
        DirectoryData('Music\\Añb', [file('one.mp3'), file('', 0), file('três', 5)]),
        DirectoryData('', [file('loose')]),
    ],
    attribute_translation_table=[AttributeTranslationTableEntry(1, 'LAME'), AttributeTranslationTableEntry(2, '')],
    locked_directories=[DirectoryData('Secret', [file('x') for _ in range(50)]), DirectoryData('Empty', [])],
)


class TestReading:
    @pytest.mark.parametrize('size', [1, 2, 3, 7, 64, None])
    @pytest.mark.parametrize('step', [1, 5, 100, share_list.STEP])
    def test_the_size_of_the_pieces_does_not_matter(self, size: int | None, step: int, monkeypatch):
        monkeypatch.setattr(share_list, 'STEP', step)

        assert joined(read(payload(LIST), size)) == (LIST.directories, LIST.locked_directories)

    def test_the_same_as_reading_the_message_as_a_whole(self):
        r = random.Random(5)

        def word() -> str:
            return ''.join(r.choice('aé .B日') for _ in range(r.randrange(9)))

        for _ in range(300):
            directories = [
                DirectoryData(word(), [file(word(), r.randrange(4)) for _ in range(r.choice([0, 1, 3, 40]))])
                for _ in range(r.randrange(6))
            ]
            split = r.randrange(len(directories) + 1)
            data = PeerSharesReply.Request(
                directories[:split], locked_directories=r.choice([None, directories[split:]])
            ).serialize()

            parts = read(data[HEADER:], r.choice([1, 20, 1000]), ShareListReader(part_size=r.choice([100, 500, 10**6])))

            message = PeerSharesReply.Request.deserialize(0, data)
            assert joined(parts) == (message.directories, message.locked_directories or [])

    def test_a_directory_is_given_when_it_is_complete(self):
        """And not when the whole list is there"""
        deflater = zlib.compressobj()
        data = number(2) + DirectoryData('a', [file('1')]).serialize()
        reader = ShareListReader()

        [[part]] = reader.feed(deflater.compress(data) + deflater.flush(zlib.Z_SYNC_FLUSH))

        assert (part.path, part.last, part.file_count) == ('a', True, 1)
        with pytest.raises(MalformedMessageError):
            reader.end()

    def test_a_large_directory_comes_in_parts(self):
        files = [file(f'{index:04}') for index in range(1000)]
        size = len(files[0].serialize())
        data = payload(PeerSharesReply.Request([DirectoryData('a', files)]))

        parts = read(data, 50, ShareListReader(part_size=size * 300 + 1))

        assert [(part.number, part.last, part.file_count) for part in parts] == [
            (0, False, 300), (1, False, 300), (2, False, 300), (3, True, 100),
        ]  # fmt: skip
        assert joined(parts)[0] == [DirectoryData('a', files)]

    def test_what_comes_after_the_list_is_ignored(self):
        whole = LIST.serialize(compress=False)[HEADER:] + b'more'

        assert joined(read(packed(whole) + b'and more', 9))[0] == LIST.directories

    def test_a_name_in_another_encoding(self):
        data = packed(number(1) + number(1) + b'\xe9' + number(0) + number(0))

        [part] = read(data)

        assert part.path == 'é'


class TestDamaged:
    @pytest.mark.parametrize('cut', [0, 1, 10, -1])
    def test_a_list_that_is_cut_off(self, cut: int):
        with pytest.raises(MalformedMessageError):
            read(payload(LIST)[:cut])

    def test_every_place_where_the_content_can_end(self):
        content = LIST.serialize(compress=False)[HEADER:]
        table = LIST.attribute_translation_table
        without_locked = len(PeerSharesReply.Request(LIST.directories, table).serialize(compress=False)[HEADER:])
        # Without an entry only the number of entries is left of the table
        without_table = len(PeerSharesReply.Request(LIST.directories).serialize(compress=False)[HEADER:]) - 4

        for end in range(len(content)):
            if end in (without_table, without_locked):
                assert joined(read(packed(content[:end]))) == (LIST.directories, [])

            else:
                with pytest.raises(MalformedMessageError):
                    read(packed(content[:end]))

    def test_not_a_compressed_payload(self):
        with pytest.raises(MalformedMessageError):
            read(b'this is not it')

    @pytest.mark.parametrize('counts', [number(2**32 - 1), number(1) + number(0) + number(2**32 - 1)])
    def test_a_count_that_lies_costs_nothing(self, counts: bytes):
        with pytest.raises(MalformedMessageError):
            read(packed(counts + b'\0' * 100))

    def test_a_table_with_a_count_that_lies(self):
        with pytest.raises(MalformedMessageError):
            read(packed(number(0) + number(2**32 - 1) + (number(1) + number(0)) * 100))

    def test_a_table_with_a_name_that_is_too_large(self):
        with pytest.raises(LimitExceededError):
            read(packed(number(0) + number(1) + number(1) + number(2**32 - 1)))

    def test_a_name_in_an_unknown_encoding(self):
        [part] = read(packed(number(1) + number(1) + b'\x81' + number(0) + number(0)))
        assert part.path == '\x81'

        strange = b'\1' + number(1) + b'\x81' + bytes(8) + number(0) + number(0)
        [part] = read(packed(number(1) + number(1) + b'a' + number(1) + strange + number(0)))
        assert [file.filename for file in part.files()] == ['\x81']

    def test_anything_ends_in_an_error_of_the_protocol(self):
        r = random.Random(7)
        content = LIST.serialize(compress=False)[HEADER:]
        for _ in range(3000):
            damaged = bytearray(content)
            for _ in range(r.randrange(1, 4)):
                damaged[r.randrange(len(damaged))] = r.randrange(256)

            try:
                for part in read(packed(bytes(damaged)), r.choice([5, None])):
                    part.files()

            except ProtocolError:
                pass


class TestLimits:
    def test_the_whole_list(self):
        size = len(LIST.serialize(compress=False)) - HEADER

        read(payload(LIST), reader=ShareListReader(max_unpacked=size))
        with pytest.raises(DecompressedTooLargeError):
            read(payload(LIST), reader=ShareListReader(max_unpacked=size - 1))

    @pytest.mark.parametrize('where', ['directory', 'file'])
    def test_a_name(self, where: str):
        def data(size: int) -> bytes:
            name = 'x' * size
            directory = DirectoryData(name, []) if where == 'directory' else DirectoryData('a', [file(name)])
            return payload(PeerSharesReply.Request([directory]))

        read(data(100), reader=ShareListReader(max_name=100))
        with pytest.raises(LimitExceededError):
            read(data(101), reader=ShareListReader(max_name=100))

    @pytest.mark.parametrize('size', [1000, 2**32 - 1])
    @pytest.mark.parametrize('files_before', [0, 1])
    @pytest.mark.parametrize('what', ['extension', 'attributes'])
    def test_one_file_that_is_larger_than_a_part(self, size: int, files_before: int, what: str):
        """It is not waited for until all of it is there"""
        start = number(1) + number(1) + b'a' + number(9) + file('b').serialize() * files_before
        start += b'\1' + number(1) + b'b' + bytes(8)
        start += number(size) if what == 'extension' else number(0) + number(size)
        reader = ShareListReader(max_file=999, part_size=999)

        with pytest.raises(LimitExceededError):
            for found in reader.feed(packed(start + bytes(2500))):
                assert [part.file_count for part in found] == [files_before]

    def test_one_large_file_is_a_part_of_its_own(self):
        names = ['a', 'x' * 500, 'b', 'c']
        sent = DirectoryData('d', [file(name) for name in names])
        data = payload(PeerSharesReply.Request([sent]))

        parts = read(data, 7, ShareListReader(part_size=100))

        assert [[found.filename for found in part.files()] for part in parts] == [['a'], ['x' * 500], ['b', 'c']]

    def test_little_that_becomes_a_lot_takes_no_memory(self):
        """Files without a name: 21 MB from 20 KB"""
        count = 1_000_000
        deflater = zlib.compressobj(9)
        data = deflater.compress(number(1) + number(1) + b'a' + number(count))
        for _ in range(100):
            data += deflater.compress(bytes(21 * count // 100))

        data += deflater.compress(number(0)) + deflater.flush()
        tracemalloc.start()
        try:
            found = 0
            reader = ShareListReader()
            for start in range(0, len(data), 1000):
                for parts in reader.feed(data[start : start + 1000]):
                    found += sum(part.file_count for part in parts)

            peak = tracemalloc.get_traced_memory()[1]

        finally:
            tracemalloc.stop()

        assert found == count
        assert peak < 8 * 1024 * 1024

    def test_it_can_be_stopped_inside_a_piece_that_unpacks_to_a_lot(self):
        count = 1_000_000
        data = packed(number(1) + number(1) + b'a' + number(count) + bytes(21) * count + number(0))

        steps = [sum(part.file_count for part in parts) for parts in ShareListReader().feed(data)]

        assert sum(steps) == count
        assert len(steps) >= 21 * count // STEP
        assert max(steps) * 21 <= PART_SIZE + STEP


class TestBeforeDamage:
    """What was complete is given, also when it is in the same step"""

    GOOD = (DirectoryData('a', [file('1')]), DirectoryData('b', [file('2'), file('3')]))

    @pytest.mark.parametrize('step', [30, STEP])
    @pytest.mark.parametrize('what', ['directory', 'file'])
    def test_directories_before_it(self, monkeypatch: pytest.MonkeyPatch, step: int, what: str):
        monkeypatch.setattr(share_list, 'STEP', step)
        start = number(3) + b''.join(directory.serialize() for directory in self.GOOD)
        start += number(2**31) if what == 'directory' else number(1) + b'c' + number(1) + b'\1' + number(2**31)
        found: list[str] = []

        with pytest.raises(LimitExceededError):
            for parts in ShareListReader().feed(packed(start + bytes(100))):
                found.extend(part.path for part in parts if part.last)

        assert found == ['a', 'b']
