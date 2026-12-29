"""Module defining all data primitives used in the protocol messages

Field metadata:

During (de)serialization the ``metadata`` parameter of the ``dataclasses.field``
function to control how to perform (de)serialization.

These metadata keys are implemented:

* 'type': <type_class>

    * defines the primary type of the data

* 'subtype': <type_class>

    * used for arrays : the type of the elements contained in the array

* 'if_true': <field_name>

    * serialization : only pack this field if the value of field with name <field_name> evaluates to True
    * deserialization : only parse this field if the value of field with name <field_name> evaluates to True

* 'if_false': <field_name>

    * serialization : only pack this field if the value of field with name <field_name> evaluates to False
    * deserialization : only parse this field if the value of field with name <field_name> evaluates to False

* 'optional': True
    * serialization : only pack this field if its value is anything other than None
    * deserialization : during deserialization the code will determine if the message
      has been fully parsed. If not it will parse this field
"""

from dataclasses import dataclass, field, Field, fields, is_dataclass
import enum
import hashlib
import logging
import socket
import struct
from typing import (
    Any,
    ClassVar,
    Optional,
    Protocol,
    Self,
    TypeVar,
)
import zlib

from ..constants import MAX_DECOMPRESSED_SIZE, MAX_LOGGED_DATA_SIZE

logger = logging.getLogger(__name__)


T = TypeVar('T', bound='Deserializable')


class Deserializable(Protocol):
    @classmethod
    def deserialize(cls, pos: int, data: bytes, /) -> tuple[int, Self]: ...


class Serializable(Protocol):
    def __init__(self, *args: Any, **kwargs: Any) -> None: ...

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, Self]: ...

    def serialize(self, *args, **kwargs) -> bytes: ...

    def serialize_into(self, buffer: bytearray, *args, **kwargs): ...


class AttributeKey(enum.Enum):
    BITRATE = 0
    DURATION = 1
    VBR = 2
    ENCODER = 3
    SAMPLE_RATE = 4
    BIT_DEPTH = 5


def decode_string(value: bytes) -> str:
    """Decodes a string received from the server or a peer. Strings should be
    UTF-8 but older clients send them in the encoding of their system, which is
    not known. This tries cp1252 and then latin-1, the latter accepts any value
    """
    try:
        return value.decode('utf-8')

    except UnicodeDecodeError:
        pass

    try:
        return value.decode('cp1252')

    except UnicodeDecodeError:
        return value.decode('latin-1')


class uint8(int):
    STRUCT = struct.Struct('<B')

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray):
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, int]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]


class uint16(int):
    STRUCT = struct.Struct('<H')

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray):
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, int]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]


class uint32(int):
    STRUCT = struct.Struct('<I')

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray):
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, int]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]


class uint64(int):
    STRUCT = struct.Struct('<Q')

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray):
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, int]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]


class int32(int):
    STRUCT = struct.Struct('<i')

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray):
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, int]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]


class string(str):
    def serialize(self, encoding: str = 'utf-8') -> bytes:
        byte_string = self.encode(encoding)

        return uint32(len(byte_string)).serialize() + byte_string

    def serialize_into(self, buffer: bytearray, encoding: str = 'utf-8'):
        byte_string = self.encode(encoding)
        uint32(len(byte_string)).serialize_into(buffer)
        buffer.extend(byte_string)

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, str]:
        pos_after_len, length = uint32.deserialize(pos, data)
        end_pos = pos_after_len + length
        value = data[pos_after_len:end_pos]
        if len(value) != length:
            raise Exception(f"expected string with length ({length}), got {len(value)}")

        return end_pos, decode_string(value)


class bytearr(bytes):
    def serialize(self) -> bytes:
        length = len(self)
        return uint32(length).serialize() + bytes(self)

    def serialize_into(self, buffer: bytearray):
        uint32(len(self)).serialize_into(buffer)
        buffer.extend(self)

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, bytes]:
        pos_after_len, length = uint32.deserialize(pos, data)
        value = data[pos_after_len : pos_after_len + length]
        return pos_after_len + length, value


class rawbytes(bytes):
    """Bytes without a length, contains everything until the end of the message.
    Can only be used for the last field of a message
    """

    def serialize(self) -> bytes:
        return bytes(self)

    def serialize_into(self, buffer: bytearray):
        buffer.extend(self)

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, bytes]:
        return len(data), data[pos:]


class ipaddr(str):
    STRUCT = struct.Struct('<4s')

    def serialize(self) -> bytes:
        ip_b = socket.inet_aton(self)
        return self.STRUCT.pack(bytes(reversed(ip_b)))

    def serialize_into(self, buffer: bytearray):
        ip_b = socket.inet_aton(self)
        buffer.extend(reversed(ip_b))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, str]:
        value = cls.STRUCT.unpack(data[pos : pos + 4])[0]
        ip_addr = socket.inet_ntoa(bytes(reversed(value)))
        return pos + 4, ip_addr


class boolean(int):
    STRUCT = struct.Struct('<?')

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray):
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, bool]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]


class array(list):
    def serialize(
        self,
        element_type: 'type[Serializable] | type[ProtocolDataclass]',
    ) -> bytes:

        buffer = bytearray()
        self.serialize_into(buffer, element_type)
        return bytes(buffer)

    def serialize_into(
        self,
        buffer: bytearray,
        element_type: 'type[Serializable] | type[ProtocolDataclass]',
    ):

        uint32(len(self)).serialize_into(buffer)
        if is_dataclass(element_type):
            for value in self:
                value.serialize_into(buffer)
        else:
            for value in self:
                # Only reached for primitives, which take the value to wrap
                element_type(value).serialize_into(buffer)  # ty: ignore[too-many-positional-arguments]

    @classmethod
    def deserialize(
        cls,
        pos: int,
        data: bytes,
        element_type: type[T],
    ) -> tuple[int, list[T]]:

        items = []
        pos, array_len = uint32.deserialize(pos, data)
        func = element_type.deserialize
        for _ in range(array_len):
            pos, item = func(pos, data)
            items.append(item)
        return pos, items


class ProtocolDataclass:
    """The :class:`.ProtocolDataclass` defines a collection of primitives that
    can be serialized or deserialized. Classes inheriting from this class should
    use the ``@dataclass(order=True)`` decorator. The order needs to be kept as
    the fields definitions will be evaluated during (de)serialization.

    Example definition:

    .. code-block:: python

        @dataclass(order=True)
        class CustomDataclass(ProtocolDataclass):
            username: str = field(metadata={'type': string})
            password: str = field(metadata={'type': string})
            has_privileges: bool = field(metadata={'type': boolean})
    """

    _CACHED_FIELDS: Optional[tuple[Field, ...]] = None
    """Cache version of the ``dataclasses.fields`` return for the current class
    """

    def serialize(self) -> bytes:
        buffer = bytearray()
        self.serialize_into(buffer)
        return bytes(buffer)

    def serialize_into(self, buffer: bytearray):
        if self.__class__._CACHED_FIELDS is None:
            # Ignoring the typing error because the intent of the class is to
            # be inherited from by a class that is a dataclass. A check could
            # impact performance and letting this class be a dataclass would
            # cause too many issues
            self.__class__._CACHED_FIELDS = fields(self)  # ty: ignore[invalid-argument-type]

        for obj_field in self.__class__._CACHED_FIELDS:
            value = self._get_value_for_field(self, obj_field)
            if value is None:
                continue

            # Serialize
            try:
                proto_type: type[Serializable] = obj_field.metadata['type']
            except KeyError:
                raise Exception(f"no 'type' for field {obj_field.name!r} defined") from None

            if is_dataclass(proto_type):
                value.serialize_into(buffer)
            elif 'subtype' in obj_field.metadata:
                proto_type(value).serialize_into(buffer, obj_field.metadata['subtype'])
            else:
                proto_type(value).serialize_into(buffer)

    @classmethod
    def deserialize(cls, pos: int, message: bytes):
        if cls._CACHED_FIELDS is None:
            # Ignoring the typing error because the intent of the class is to
            # be inherited from by a class that is a dataclass. A check could
            # impact performance and letting this class be a dataclass would
            # cause too many issues
            cls._CACHED_FIELDS = fields(cls)  # ty: ignore[invalid-argument-type]

        field_map: dict[str, Any] = {}
        for obj_field in cls._CACHED_FIELDS:
            if not cls._field_needs_deserialization(obj_field, field_map, pos, message):
                continue

            try:
                proto_type: Serializable = obj_field.metadata['type']
            except KeyError:
                raise Exception(f"no 'type' for field {obj_field.name!r} defined") from None

            if isinstance(proto_type, ProtocolDataclass):
                pos, value = proto_type.deserialize(pos, message)
            elif 'subtype' in obj_field.metadata:
                pos, value = proto_type.deserialize(pos, message, obj_field.metadata['subtype'])  # ty: ignore[too-many-positional-arguments]
            else:
                pos, value = proto_type.deserialize(pos, message)

            field_map[obj_field.name] = value

        return pos, cls(**field_map)

    @classmethod
    def _field_needs_deserialization(
        cls,
        field: Field,
        field_map: dict[str, Any],
        pos: int,
        message: bytes,
    ):

        # For if_true and if_false we need to return only if the condition is
        # is false as we still want to check the 'optional' field
        if 'if_true' in field.metadata:
            if not field_map[field.metadata['if_true']]:
                return False

        if 'if_false' in field.metadata:
            if field_map[field.metadata['if_false']]:
                return False

        if 'optional' in field.metadata:
            return pos < len(message)  # check if there are unparsed bytes left

        return True

    def _get_value_for_field(self, obj, fld: Field) -> Optional[Serializable]:
        value = getattr(obj, fld.name)

        # Order of checking the metadata is important
        if 'optional' in fld.metadata:
            if value is None:
                return None

        if 'if_true' in fld.metadata:
            other_value = getattr(obj, fld.metadata['if_true'])
            return value if bool(other_value) else None

        if 'if_false' in fld.metadata:
            other_value = getattr(obj, fld.metadata['if_false'])
            return value if not bool(other_value) else None

        return value


def decompress_data(data: bytes | memoryview, max_size: int) -> bytes:
    """Decompresses ``data`` without using more memory than needed to determine
    that the result is larger than ``max_size``

    :param max_size: maximum size of the decompressed data in bytes
    :raise ValueError: if the decompressed data is larger than ``max_size``
    :raise zlib.error: if the data is invalid or incomplete
    """
    decompressor = zlib.decompressobj()
    decompressed = decompressor.decompress(data, max_size + 1)

    if len(decompressed) > max_size:
        raise ValueError(f"decompressed data is larger than the maximum of {max_size} bytes")

    if not decompressor.eof:
        raise zlib.error("incomplete or truncated data")

    return decompressed


class MessageDataclass(ProtocolDataclass):
    """Message data class for which protocol messages should inherit from. This
    takes all behaviour from the :class:`.ProtocolDataclass` class but adds:

    * Prepending the message with length and MESSAGE_ID
    * Optionally the message data will (de)compressed
    """

    MESSAGE_ID: ClassVar[uint8 | uint32] = uint32(0x00)
    MAX_DECOMPRESSED_SIZE: ClassVar[int] = MAX_DECOMPRESSED_SIZE

    def serialize(self, compress: bool = False) -> bytes:
        """Serializes the current `MessageDataClass` object and prepends the
        message length and ``MESSAGE_ID``

        In case the message needs to be compressed just override this method
        in the subclass and simply call the super method with ``compress=True``

        :param compress: use gzip compression on the message contents
        """
        buffer = bytearray()
        self.serialize_into(buffer, compress=compress)
        return bytes(buffer)

    def serialize_into(self, buffer: bytearray, compress: bool = False):
        message_id = self.MESSAGE_ID.serialize()

        message = bytearray()
        # Parametered super call due to issue: https://github.com/python/cpython/issues/90562
        super(MessageDataclass, self).serialize_into(message)

        if compress:
            message = bytearray(zlib.compress(message))

        uint32(len(message_id) + len(message)).serialize_into(buffer)
        buffer.extend(message_id)
        buffer.extend(message)

    @classmethod
    def deserialize(
        cls,
        pos: int,
        message: bytes,
        decompress: bool = False,
    ) -> Self:
        """Deserializes the passed ``message`` into an object of the current type

        In case the message needs to be decompressed just override this method
        in the subclass and simply call the super method with
        ``decompress=True``

        :param decompress: use gzip decompression on the message contents
        :raise ValueError: if the message_id found the data does not match the
            ``MESSAGE_ID`` defined in the current class or if the decompressed
            contents are larger than ``MAX_DECOMPRESSED_SIZE``
        :return: an object of the current class
        """
        # Parse length and header
        pos, _ = uint32.deserialize(pos, message)
        pos, message_id = type(cls.MESSAGE_ID).deserialize(pos, message)
        if message_id != cls.MESSAGE_ID:
            raise ValueError(f"message id mismatch {message_id} != {cls.MESSAGE_ID}")

        # Parametered super call due to issue: https://github.com/python/cpython/issues/90562
        if decompress:
            message = decompress_data(memoryview(message)[pos:], cls.MAX_DECOMPRESSED_SIZE)
            pos, obj = super(MessageDataclass, cls).deserialize(0, message)
        else:
            pos, obj = super(MessageDataclass, cls).deserialize(pos, message)

        if pos < len(message):  # check if there's any unparsed bytes left
            logger.warning("message has %d unparsed bytes : %r", len(message) - pos, message[:MAX_LOGGED_DATA_SIZE])

        return obj


_ATTR_STRUCT = struct.Struct('<II')


@dataclass(frozen=True, order=True, slots=True)
class Attribute(ProtocolDataclass):
    """For more information on attributes see: :ref:`attribute-information`"""

    key: int = field(metadata={'type': uint32})
    value: int = field(metadata={'type': uint32})

    @classmethod
    def deserialize(cls, pos: int, message: bytes):
        key, value = _ATTR_STRUCT.unpack_from(message, pos)
        obj = object.__new__(cls)
        object.__setattr__(obj, 'key', key)
        object.__setattr__(obj, 'value', value)
        return pos + _ATTR_STRUCT.size, obj

    def serialize(self) -> bytes:
        return _ATTR_STRUCT.pack(self.key, self.value)

    def serialize_into(self, buffer: bytearray):
        buffer.extend(_ATTR_STRUCT.pack(self.key, self.value))


@dataclass(frozen=True, order=True, slots=True)
class SimilarUser(ProtocolDataclass):
    username: str = field(metadata={'type': string})
    score: int = field(metadata={'type': uint32})


@dataclass(frozen=True, order=True, slots=True)
class Recommendation(ProtocolDataclass):
    recommendation: str = field(metadata={'type': string})
    score: int = field(metadata={'type': int32})


@dataclass(frozen=True, order=True, slots=True)
class SearchCorrelation(ProtocolDataclass):
    correlation: str = field(metadata={'type': string})
    rank: int = field(metadata={'type': int32})


@dataclass(frozen=True, order=True, slots=True)
class RoomTicker(ProtocolDataclass):
    username: str = field(metadata={'type': string})
    ticker: str = field(metadata={'type': string})


@dataclass(frozen=True, order=True, slots=True)
class RoomInfo(ProtocolDataclass):
    """Room as used by client versions 115 and below, rooms had a numeric ID and
    could contain other rooms
    """

    parent_id: int = field(metadata={'type': uint32})
    id: int = field(metadata={'type': uint32})
    name: str = field(metadata={'type': string})
    is_temporary: bool = field(metadata={'type': boolean})
    permanent_rooms: int = field(metadata={'type': uint32})
    temporary_rooms: int = field(metadata={'type': uint32})
    user_count: int = field(metadata={'type': uint32})


@dataclass(frozen=True, order=True, slots=True)
class DistributedNode(ProtocolDataclass):
    username: str = field(metadata={'type': string})
    ip: str = field(metadata={'type': ipaddr})
    port: int = field(metadata={'type': uint32})
    parent_ip: str = field(metadata={'type': ipaddr})


@dataclass(frozen=True, order=True, slots=True)
class DistributedPathEntry(ProtocolDataclass):
    ip: str = field(metadata={'type': ipaddr})
    port: int = field(metadata={'type': uint32})
    accept_children: bool = field(metadata={'type': boolean})


@dataclass(frozen=True, order=True, slots=True)
class PotentialParent(ProtocolDataclass):
    username: str = field(metadata={'type': string})
    ip: str = field(metadata={'type': ipaddr})
    port: int = field(metadata={'type': uint32})


@dataclass(frozen=True, order=True, slots=True)
class UserStats(ProtocolDataclass):
    avg_speed: int = field(metadata={'type': uint32})
    uploads: int = field(metadata={'type': uint64})
    shared_file_count: int = field(metadata={'type': uint32})
    shared_folder_count: int = field(metadata={'type': uint32})


@dataclass(frozen=True, order=True, slots=True)
class FileData(ProtocolDataclass):
    unknown: int = field(metadata={'type': uint8})
    filename: str = field(metadata={'type': string})
    filesize: int = field(metadata={'type': uint64})
    extension: str = field(metadata={'type': string})
    attributes: list[Attribute] = field(metadata={'type': array, 'subtype': Attribute})

    @classmethod
    def deserialize(cls, pos: int, message: bytes):
        pos, unknown = uint8.deserialize(pos, message)
        pos, filename = string.deserialize(pos, message)
        pos, filesize = uint64.deserialize(pos, message)
        pos, ext = string.deserialize(pos, message)
        pos, attrs = array.deserialize(pos, message, Attribute)

        obj = object.__new__(cls)
        set_attr = object.__setattr__
        set_attr(obj, 'unknown', unknown)
        set_attr(obj, 'filename', filename)
        set_attr(obj, 'filesize', filesize)
        set_attr(obj, 'extension', ext)
        set_attr(obj, 'attributes', attrs)
        return pos, obj

    def serialize(self) -> bytes:
        return (
            uint8(self.unknown).serialize()
            + string(self.filename).serialize()
            + uint64(self.filesize).serialize()
            + string(self.extension).serialize()
            + array(self.attributes).serialize(Attribute)
        )

    def serialize_into(self, buffer: bytearray):
        uint8(self.unknown).serialize_into(buffer)
        string(self.filename).serialize_into(buffer)
        uint64(self.filesize).serialize_into(buffer)
        string(self.extension).serialize_into(buffer)
        array(self.attributes).serialize_into(buffer, Attribute)

    def get_attribute_map(self) -> dict[AttributeKey, int]:
        """Converts the attribute list to a dictionary. The resulting dictionary
        will only contain known attributes and attributes present in the list
        """
        attribute_dict = {}
        for attr in self.attributes:
            try:
                attribute_dict[AttributeKey(attr.key)] = attr.value
            except ValueError:
                pass

        return attribute_dict


@dataclass(frozen=True, order=True, slots=True)
class DirectoryData(ProtocolDataclass):
    name: str = field(metadata={'type': string})
    files: list[FileData] = field(metadata={'type': array, 'subtype': FileData})

    @classmethod
    def deserialize(cls, pos: int, message: bytes):
        pos, name = string.deserialize(pos, message)
        pos, files = array.deserialize(pos, message, element_type=FileData)
        return pos, cls(name, files)

    def serialize(self) -> bytes:
        return string(self.name).serialize() + array(self.files).serialize(FileData)


@dataclass(frozen=True, order=True, slots=True)
class AttributeTranslationTableEntry(ProtocolDataclass):
    """Used for translating the values of an :class:`.Attribute` to a string"""

    value: int = field(metadata={'type': uint32})
    name: str = field(metadata={'type': string})


def has_unparsed_bytes(pos: int, message: bytes) -> bool:
    return pos < len(message)


def calc_md5(value: str) -> str:
    return hashlib.md5(value.encode('utf-8')).hexdigest()
