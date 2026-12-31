"""Module defining all data primitives used in the protocol messages

Field metadata:

During (de)serialization the ``metadata`` parameter of the
``dataclasses.field`` function controls how to perform (de)serialization

These metadata keys are implemented:

* 'type': <type_class>

    * defines the primary type of the data

* 'subtype': <type_class>

    * used for arrays: the type of the elements contained in the array

* 'if_true': <field_name>

    * serialization: only pack this field if the value of the field with name
      <field_name> evaluates to True
    * deserialization: only parse this field if the value of the field with
      name <field_name> evaluates to True

* 'if_false': <field_name>

    * serialization: only pack this field if the value of the field with name
      <field_name> evaluates to False
    * deserialization: only parse this field if the value of the field with
      name <field_name> evaluates to False

* 'optional': True

    * serialization: only pack this field if its value is anything other than
      None
    * deserialization: the code determines if the message has been fully
      parsed. If not it will parse this field

Resource limits:

* An array's count prefix is checked against the bytes that are left, given
  the minimum size of its elements, before anything is allocated
* A string or byte array whose length prefix does not fit in the data is
  rejected
* A compressed payload is inflated with an output limit

Anything wrong with the data is raised as a :class:`.ProtocolError`
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, Field, fields, is_dataclass
import enum
import hashlib
import logging
import socket
import struct
from typing import Any, ClassVar, Protocol, Self, TypeVar, cast
import zlib

from .errors import (
    DecompressedTooLargeError,
    ElementCountError,
    MalformedMessageError,
    ProtocolError,
)

logger = logging.getLogger(__name__)


DEFAULT_MAX_DECOMPRESSED_SIZE: int = 1024 * 1024 * 1024
"""Default limit on the size of an inflated payload"""

_UNPARSED_LOG_BYTES: int = 64


class Deserializable(Protocol):
    @classmethod
    def deserialize(cls, pos: int, data: bytes, /) -> tuple[int, Any]: ...


class AttributeKey(enum.Enum):
    BITRATE = 0
    DURATION = 1
    VBR = 2
    ENCODER = 3
    SAMPLE_RATE = 4
    BIT_DEPTH = 5


def decode_string(value: bytes) -> str:
    try:
        return value.decode('utf-8')

    except UnicodeDecodeError:
        pass

    try:
        return value.decode('cp1252')

    except UnicodeDecodeError:
        return value.decode('latin-1')


def decompress_limited(data: bytes | memoryview, max_length: int = DEFAULT_MAX_DECOMPRESSED_SIZE) -> bytes:
    """Inflate a zlib stream, refusing to produce more than ``max_length`` bytes

    The output limit makes ``decompress`` stop early, so a payload that would
    inflate to gigabytes is detected without inflating it

    Bytes after the end of the zlib stream are ignored, as ``zlib.decompress``
    does, because other clients are known to send them

    :raise DecompressedTooLargeError: the output would be over ``max_length``
    :raise MalformedMessageError: not a valid or not a complete zlib stream
    """
    if max_length < 1:
        raise ValueError("max_length must be at least 1")

    inflater = zlib.decompressobj()
    try:
        # Ask for one byte more than allowed: ``max_length=0`` would mean no limit
        output = inflater.decompress(data, max_length + 1)
        if len(output) > max_length:
            raise DecompressedTooLargeError(max_length)

        if inflater.unconsumed_tail:
            # Output limit was reached with input left: more data would follow
            raise DecompressedTooLargeError(max_length)

        if not inflater.eof:
            # All input consumed. Either the stream is cut short or zlib still
            # holds output back, ask for one more byte to tell the two apart
            if inflater.decompress(b'', 1):
                raise DecompressedTooLargeError(max_length)

            raise MalformedMessageError("compressed payload is incomplete")

    except zlib.error as exc:
        raise MalformedMessageError(f"invalid compressed payload : {exc}") from exc

    return output


class uint8(int):
    STRUCT: ClassVar[struct.Struct] = struct.Struct('<B')
    MIN_SIZE: ClassVar[int] = 1

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray) -> None:
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, int]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]  # ty: ignore[unsound-return]


class uint16(int):
    STRUCT: ClassVar[struct.Struct] = struct.Struct('<H')
    MIN_SIZE: ClassVar[int] = 2

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray) -> None:
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, int]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]  # ty: ignore[unsound-return]


class uint32(int):
    STRUCT: ClassVar[struct.Struct] = struct.Struct('<I')
    MIN_SIZE: ClassVar[int] = 4

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray) -> None:
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, int]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]  # ty: ignore[unsound-return]


class uint64(int):
    STRUCT: ClassVar[struct.Struct] = struct.Struct('<Q')
    MIN_SIZE: ClassVar[int] = 8

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray) -> None:
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, int]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]  # ty: ignore[unsound-return]


class int32(int):
    STRUCT: ClassVar[struct.Struct] = struct.Struct('<i')
    MIN_SIZE: ClassVar[int] = 4

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray) -> None:
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, int]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]  # ty: ignore[unsound-return]


class string(str):
    MIN_SIZE: ClassVar[int] = 4

    def serialize(self, encoding: str = 'utf-8') -> bytes:
        byte_string = self.encode(encoding)

        return uint32(len(byte_string)).serialize() + byte_string

    def serialize_into(self, buffer: bytearray, encoding: str = 'utf-8') -> None:
        byte_string = self.encode(encoding)
        uint32(len(byte_string)).serialize_into(buffer)
        buffer.extend(byte_string)

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, str]:
        pos_after_len, length = uint32.deserialize(pos, data)
        end_pos = pos_after_len + length
        value = data[pos_after_len:end_pos]
        if len(value) != length:
            raise MalformedMessageError(f"expected string with length ({length}), got {len(value)}")

        return end_pos, decode_string(value)


class bytearr(bytes):
    MIN_SIZE: ClassVar[int] = 4

    def serialize(self) -> bytes:
        length = len(self)
        return uint32(length).serialize() + bytes(self)

    def serialize_into(self, buffer: bytearray) -> None:
        uint32(len(self)).serialize_into(buffer)
        buffer.extend(self)

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, bytes]:
        pos_after_len, length = uint32.deserialize(pos, data)
        value = data[pos_after_len : pos_after_len + length]
        if len(value) != length:
            raise MalformedMessageError(f"expected byte array with length ({length}), got {len(value)}")

        return pos_after_len + length, value


class rawbytes(bytes):
    """Bytes without a length, contains everything until the end of the message.
    Can only be used for the last field of a message
    """

    MIN_SIZE: ClassVar[int] = 0

    def serialize(self) -> bytes:
        return bytes(self)

    def serialize_into(self, buffer: bytearray) -> None:
        buffer.extend(self)

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, bytes]:
        return len(data), data[pos:]


class ipaddr(str):
    STRUCT: ClassVar[struct.Struct] = struct.Struct('<4s')
    MIN_SIZE: ClassVar[int] = 4

    def serialize(self) -> bytes:
        ip_b = socket.inet_aton(self)
        return self.STRUCT.pack(bytes(reversed(ip_b)))

    def serialize_into(self, buffer: bytearray) -> None:
        ip_b = socket.inet_aton(self)
        buffer.extend(reversed(ip_b))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, str]:
        (value,) = cls.STRUCT.unpack(data[pos : pos + 4])
        ip_addr = socket.inet_ntoa(bytes(reversed(cast(bytes, value))))
        return pos + 4, ip_addr


class boolean(int):
    STRUCT: ClassVar[struct.Struct] = struct.Struct('<?')
    MIN_SIZE: ClassVar[int] = 1

    def serialize(self) -> bytes:
        return self.STRUCT.pack(self)

    def serialize_into(self, buffer: bytearray) -> None:
        buffer.extend(self.STRUCT.pack(self))

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, bool]:
        return pos + cls.STRUCT.size, cls.STRUCT.unpack_from(data, offset=pos)[0]  # ty: ignore[unsound-return]


_MIN_SIZES: dict[Any, int] = {}


def min_size_of(proto_type: Any) -> int:
    """Smallest number of bytes a value of ``proto_type`` takes on the wire"""
    try:
        return _MIN_SIZES[proto_type]
    except KeyError:
        pass

    if isinstance(proto_type, type) and issubclass(proto_type, _FieldCodec):
        size = proto_type.min_size()
    else:
        size = int(proto_type.MIN_SIZE)

    _MIN_SIZES[proto_type] = size
    return size


class array(list[Any]):
    MIN_SIZE: ClassVar[int] = 4

    def serialize(self, element_type: Any) -> bytes:
        buffer = bytearray()
        self.serialize_into(buffer, element_type)
        return bytes(buffer)

    def serialize_into(self, buffer: bytearray, element_type: Any) -> None:
        uint32(len(self)).serialize_into(buffer)
        if is_dataclass(element_type):
            for value in self:
                value.serialize_into(buffer)
        else:
            for value in self:
                # Only reached for primitives, which take the value to wrap
                element_type(value).serialize_into(buffer)

    @classmethod
    def deserialize(cls, pos: int, data: bytes, element_type: Any) -> tuple[int, list[Any]]:
        pos, array_len = uint32.deserialize(pos, data)

        # The count is checked against what could possibly follow before
        # anything is allocated: 4 billion announced elements in a 20 byte
        # message are rejected here
        if array_len == 0:
            return pos, []

        element_min_size = min_size_of(element_type)
        if element_min_size > 0 and array_len * element_min_size > len(data) - pos:
            raise ElementCountError(array_len, element_min_size, len(data) - pos)

        items = []
        func: Callable[[int, bytes], tuple[int, Any]] = element_type.deserialize
        for _ in range(array_len):
            pos, item = func(pos, data)
            items.append(item)
        return pos, items


_CONDITIONAL_KEYS = ('optional', 'if_true', 'if_false')


class _FieldCodec:
    """Shared (de)serialization of the fields of a dataclass according to their
    metadata. Not meant to be used directly: see :class:`.ProtocolDataclass` for
    values that are part of a message and :class:`.MessageDataclass` for
    messages
    """

    _CACHED_FIELDS: ClassVar[tuple[Field[Any], ...] | None] = None
    """Cached version of the ``dataclasses.fields`` return for the current class"""
    _MIN_SIZE: ClassVar[int | None] = None
    """Cached result of :meth:`min_size`"""

    @classmethod
    def _get_fields(cls) -> tuple[Field[Any], ...]:
        # Looked up in the class dict: a subclass must not use its parent's cache
        if '_CACHED_FIELDS' not in cls.__dict__:
            # The intent of this class is to be inherited from by a dataclass.
            # A check would impact performance
            cls._CACHED_FIELDS = fields(cls)  # ty: ignore[invalid-argument-type]
        return cast(tuple[Field[Any], ...], cls._CACHED_FIELDS)

    @classmethod
    def min_size(cls) -> int:
        """Smallest number of bytes the fields of this class take on the wire.
        Fields that can be absent do not count
        """
        if '_MIN_SIZE' not in cls.__dict__:
            cls._MIN_SIZE = sum(
                min_size_of(fld.metadata['type'])
                for fld in cls._get_fields()
                if not any(key in fld.metadata for key in _CONDITIONAL_KEYS)
            )
        return cast(int, cls._MIN_SIZE)

    def _serialize_fields_into(self, buffer: bytearray) -> None:
        for obj_field in self._get_fields():
            value = self._get_value_for_field(obj_field)
            if value is None:
                continue

            # Serialize
            try:
                proto_type = obj_field.metadata['type']
            except KeyError:
                raise ProtocolError(f"no 'type' for field {obj_field.name!r} defined") from None

            if is_dataclass(proto_type):
                value.serialize_into(buffer)
            elif 'subtype' in obj_field.metadata:
                proto_type(value).serialize_into(buffer, obj_field.metadata['subtype'])
            else:
                proto_type(value).serialize_into(buffer)

    @classmethod
    def _deserialize_fields(cls, pos: int, message: bytes) -> tuple[int, Self]:
        field_map: dict[str, Any] = {}
        for obj_field in cls._get_fields():
            if not cls._field_needs_deserialization(obj_field, field_map, pos, message):
                continue

            try:
                proto_type: Any = obj_field.metadata['type']
            except KeyError:
                raise ProtocolError(f"no 'type' for field {obj_field.name!r} defined") from None

            deserialize: Callable[..., tuple[int, Any]] = proto_type.deserialize
            if 'subtype' in obj_field.metadata:
                pos, value = deserialize(pos, message, obj_field.metadata['subtype'])
            else:
                pos, value = deserialize(pos, message)

            field_map[obj_field.name] = value

        return pos, cls(**field_map)

    @classmethod
    def _field_needs_deserialization(
        cls,
        field: Field[Any],
        field_map: dict[str, Any],
        pos: int,
        message: bytes,
    ) -> bool:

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

    def _get_value_for_field(self, fld: Field[Any]) -> Any | None:
        value = getattr(self, fld.name)

        # Order of checking the metadata is important
        if 'optional' in fld.metadata:
            if value is None:
                return None

        if 'if_true' in fld.metadata:
            other_value = getattr(self, fld.metadata['if_true'])
            return value if bool(other_value) else None

        if 'if_false' in fld.metadata:
            other_value = getattr(self, fld.metadata['if_false'])
            return value if not bool(other_value) else None

        return value


class ProtocolDataclass(_FieldCodec):
    """A collection of primitives that can be serialized or deserialized

    Classes inheriting from this class should use the
    ``@dataclass(order=True)`` decorator. The order needs to be kept as the
    field definitions are evaluated during (de)serialization

    Example definition:

    .. code-block:: python

        @dataclass(order=True)
        class CustomDataclass(ProtocolDataclass):
            username: str = field(metadata={'type': string})
            password: str = field(metadata={'type': string})
            has_privileges: bool = field(metadata={'type': boolean})
    """

    def serialize(self) -> bytes:
        buffer = bytearray()
        self.serialize_into(buffer)
        return bytes(buffer)

    def serialize_into(self, buffer: bytearray) -> None:
        self._serialize_fields_into(buffer)

    @classmethod
    def deserialize(cls, pos: int, message: bytes) -> tuple[int, Self]:
        return cls._deserialize_fields(pos, message)


class MessageDataclass(_FieldCodec):
    """Message data class for which protocol messages should inherit from. This
    takes the field handling from :class:`.ProtocolDataclass` but adds:

    * Prepending the message with length and MESSAGE_ID
    * Optionally the message data will (de)compressed

    Unlike :meth:`.ProtocolDataclass.deserialize` the :meth:`deserialize` method
    of a message returns the message and not the position
    """

    MESSAGE_ID: ClassVar[uint8 | uint32] = uint32(0x00)
    COMPRESSED: ClassVar[bool] = False
    """Whether the payload (everything after the message id) is zlib compressed

    Messages with this flag set should be decoded off the event loop
    """

    def serialize(self, compress: bool | None = None) -> bytes:
        """Serializes the current `MessageDataClass` object and prepends the
        message length and ``MESSAGE_ID``

        :param compress: use zlib compression on the message contents, the
            default is the :attr:`COMPRESSED` flag of the class
        """
        buffer = bytearray()
        self.serialize_into(buffer, compress=compress)
        return bytes(buffer)

    def serialize_into(self, buffer: bytearray, compress: bool | None = None) -> None:
        if compress is None:
            compress = self.COMPRESSED

        message_id = self.MESSAGE_ID.serialize()

        message = bytearray()
        self._serialize_fields_into(message)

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
        *,
        max_decompressed: int = DEFAULT_MAX_DECOMPRESSED_SIZE,
    ) -> Self:
        """Deserialize ``message`` into an object of the current type

        :param max_decompressed: limit on the size of the inflated payload of a
            compressed message
        :raise ProtocolError: for anything wrong with the data: a length prefix
            that does not match the data, a different message id, truncated or
            otherwise invalid data, a payload that inflates to more than
            ``max_decompressed``
        :return: an object of the current class
        """
        try:
            return cls._deserialize_message(pos, message, max_decompressed)
        except ProtocolError:
            raise
        except (struct.error, UnicodeDecodeError, ValueError, IndexError, OSError, OverflowError, TypeError) as exc:
            # TypeError: a field type that cannot hold the value read
            raise MalformedMessageError(f"{cls.__qualname__} : invalid data : {exc}") from exc

    @classmethod
    def _deserialize_message(cls, pos: int, message: bytes, max_decompressed: int) -> Self:
        # Parse length and header
        pos, length = uint32.deserialize(pos, message)
        if length != len(message) - pos:
            raise MalformedMessageError(
                f"{cls.__qualname__} : length prefix is {length} but the message has {len(message) - pos} more bytes"
            )

        pos, message_id = type(cls.MESSAGE_ID).deserialize(pos, message)
        if message_id != cls.MESSAGE_ID:
            raise MalformedMessageError(f"message id mismatch {message_id} != {cls.MESSAGE_ID}")

        if cls.COMPRESSED:
            message = decompress_limited(memoryview(message)[pos:], max_decompressed)
            pos = 0

        pos, obj = cls._deserialize_fields(pos, message)

        if pos < len(message):  # check if there's any unparsed bytes left
            logger.warning(
                "%s : message has %d unparsed bytes : %r...",
                cls.__qualname__,
                len(message) - pos,
                message[pos : pos + _UNPARSED_LOG_BYTES],
            )

        return obj


class Serializable(Protocol):
    """What a field's ``type`` needs to implement to be written"""

    def serialize(self) -> bytes: ...

    def serialize_into(self, buffer: bytearray) -> None: ...


_ATTR_STRUCT = struct.Struct('<II')

T = TypeVar('T', bound=Deserializable)


@dataclass(frozen=True, order=True, slots=True)
class Attribute(ProtocolDataclass):
    """For more information on attributes see: :ref:`attribute-information`"""

    key: int = field(metadata={'type': uint32})
    value: int = field(metadata={'type': uint32})

    @classmethod
    def deserialize(cls, pos: int, message: bytes) -> tuple[int, Self]:
        key, value = _ATTR_STRUCT.unpack_from(message, pos)
        obj = object.__new__(cls)
        object.__setattr__(obj, 'key', key)
        object.__setattr__(obj, 'value', value)
        return pos + _ATTR_STRUCT.size, obj

    def serialize(self) -> bytes:
        return _ATTR_STRUCT.pack(self.key, self.value)

    def serialize_into(self, buffer: bytearray) -> None:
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
class RoomTicker(ProtocolDataclass):
    username: str = field(metadata={'type': string})
    ticker: str = field(metadata={'type': string})


@dataclass(frozen=True, order=True, slots=True)
class SearchCorrelation(ProtocolDataclass):
    correlation: str = field(metadata={'type': string})
    rank: int = field(metadata={'type': int32})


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
    def deserialize(cls, pos: int, message: bytes) -> tuple[int, Self]:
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

    def serialize_into(self, buffer: bytearray) -> None:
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
    def deserialize(cls, pos: int, message: bytes) -> tuple[int, Self]:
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
