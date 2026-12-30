from dataclasses import dataclass, field
import logging
from typing import ClassVar
import pytest

from aioslsk.protocol.primitives import (
    decode_string,
    Attribute,
    AttributeKey,
    FileData,
    MessageDataclass,
    string,
    uint32,
)


logger = logging.getLogger()


@dataclass(order=True)
class SimpleMessage(MessageDataclass):
    MESSAGE_ID: ClassVar[uint32] = uint32(0x01)


@dataclass(order=True)
class FieldWithoutType(MessageDataclass):
    MESSAGE_ID: ClassVar[uint32] = uint32(0x01)
    username: str = field(metadata={})


class TestPrimitives:
    def test_whenDecodeString_utf8_shouldDecode(self):
        a_string = "test \u4e20"
        assert a_string == decode_string(a_string.encode('utf8'))

    def test_whenDecodeString_cp1252_shouldDecode(self):
        a_string = "test \xf1"
        assert a_string == decode_string(a_string.encode('cp1252'))

    @pytest.mark.parametrize('value', [0x81, 0x8D, 0x8F, 0x90, 0x9D])
    def test_whenDeserializeString_notInCp1252_shouldDecode(self, value: int):
        data = b'a\xf1' + bytes([value])
        expected = 'a\xf1' + chr(value)
        assert decode_string(data) == expected
        assert string.deserialize(0, uint32(len(data)).serialize() + data) == (4 + len(data), expected)

    def test_whenDeserializeString_anyByte_shouldDecode(self):
        data = bytes(range(256))
        assert len(decode_string(data)) == 256

    def test_whenDeserializeFileData_invalidFilename_shouldDecodeOtherFiles(self):
        files = [FileData(1, name, 10, 'mp3', []) for name in ('first.mp3', 'X.mp3', 'last.mp3')]
        data = b''.join(file.serialize() for file in files).replace(b'X.mp3', b'\x81.mp3')

        pos = 0
        filenames = []
        for _ in files:
            pos, file = FileData.deserialize(pos, data)
            filenames.append(file.filename)

        assert filenames == ['first.mp3', '\x81.mp3', 'last.mp3']
        assert pos == len(data)


class TestMessageDataclass:
    def test_whenDeserialize_andHasUnparsedBytes_shouldWarn(self, caplog):
        data = bytes.fromhex('0400000001000000ff')
        SimpleMessage.deserialize(0, data)
        assert len(caplog.records) >= 1
        assert caplog.records[-1].levelname == 'WARNING'
        assert 'message has 1 unparsed bytes' in caplog.records[-1].getMessage()

    def test_whenDeserialize_mismatchMessageId_shouldRaise(self):
        data = bytes.fromhex('0400000002000000')
        with pytest.raises(Exception):
            SimpleMessage.deserialize(0, data)

    def test_whenSerialize_fieldWithoutType_shouldRaise(self):
        with pytest.raises(Exception):
            FieldWithoutType('test').serialize()

    def test_whenDeserialize_fieldWithoutType_shouldRaise(self):
        data = bytes.fromhex('04000000010000000100000030')
        with pytest.raises(Exception):
            FieldWithoutType.deserialize(0, data)


class TestMessageDataclass:
    def test_whenDeserialize_andHasUnparsedBytes_shouldWarn(self, caplog):
        data = bytes.fromhex('0500000001000000ff')
        SimpleMessage.deserialize(0, data)
        assert len(caplog.records) >= 1
        assert caplog.records[-1].levelname == 'WARNING'
        assert 'message has 1 unparsed bytes' in caplog.records[-1].getMessage()

    def test_whenDeserialize_mismatchMessageId_shouldRaise(self):
        data = bytes.fromhex('0400000002000000')
        with pytest.raises(Exception):
            SimpleMessage.deserialize(0, data)

    def test_whenSerialize_fieldWithoutType_shouldRaise(self):
        with pytest.raises(Exception):
            FieldWithoutType('test').serialize()

    def test_whenDeserialize_fieldWithoutType_shouldRaise(self):
        data = bytes.fromhex('04000000010000000100000030')
        with pytest.raises(Exception):
            FieldWithoutType.deserialize(0, data)


class TestFileData:
    def test_getAttributeMap(self):
        attrs = [
            Attribute(0, 320),
            Attribute(1, 120),
            Attribute(2, 1),
            Attribute(4, 44100),
            Attribute(5, 24),
            # Unknown value
            Attribute(10, 10),
        ]
        file_data = FileData(1, 'test', 2, '', attrs)

        assert file_data.get_attribute_map() == {
            AttributeKey.BITRATE: 320,
            AttributeKey.DURATION: 120,
            AttributeKey.VBR: 1,
            AttributeKey.SAMPLE_RATE: 44100,
            AttributeKey.BIT_DEPTH: 24,
        }
