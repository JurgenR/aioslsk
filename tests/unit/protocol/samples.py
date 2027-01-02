"""Sample messages generated from the field metadata of the message classes

Nothing here is written per message, except for :const:`FIXED_VALUES`: a new message class is covered as soon as it
exists. ``variant='full'`` sets every boolean and optional field, ``'minimal'``
clears them, so both sides of every ``if_true``, ``if_false`` and ``optional`` are
exercised
"""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from typing import Any

from aioslsk.protocol import codec
from aioslsk.protocol.codec import Channel
from aioslsk.protocol.distributed import (
    SEARCH_APPLICATION_CODE,
    DistributedSearchRequest,
    DistributedServerSearchRequest,
)
from aioslsk.protocol.primitives import (
    MessageDataclass,
    array,
    boolean,
    bytearr,
    int32,
    ipaddr,
    rawbytes,
    string,
    uint8,
    uint16,
    uint32,
    uint64,
)

PRIMITIVE_SAMPLES: dict[type, Any] = {
    uint8: 7,
    uint16: 4000,
    uint32: 123456,
    uint64: 2**40 + 5,
    int32: -42,
    string: 'héllo wörld ♪',
    bytearr: b'\x00\x01\xfe\xff',
    rawbytes: b'\x02\x00\xff',
    ipaddr: '10.20.30.40',
}
# Values that decide which class a message is decoded to
FIXED_VALUES: dict[type, dict[str, Any]] = {
    DistributedSearchRequest.Request: {'code': SEARCH_APPLICATION_CODE},
    DistributedServerSearchRequest.Request: {'distributed_code': 3, 'code': SEARCH_APPLICATION_CODE},
}


def sample_value(proto_type: Any, subtype: Any, variant: str) -> Any:
    if proto_type is boolean:
        return variant == 'full'

    if proto_type is array:
        return [sample_value(subtype, None, variant) for _ in range(2)]

    for base, value in PRIMITIVE_SAMPLES.items():
        if isinstance(proto_type, type) and issubclass(proto_type, base):
            return value

    if is_dataclass(proto_type):
        return build(proto_type, variant)

    raise AssertionError(f"no sample for {proto_type!r}")


def build(cls: Any, variant: str = 'full') -> Any:
    kwargs: dict[str, Any] = {}
    flags: dict[str, bool] = {}
    for fld in fields(cls):
        meta = fld.metadata
        value_needed = True
        if 'optional' in meta and variant == 'minimal':
            value_needed = False
        if 'if_true' in meta and not flags[meta['if_true']]:
            value_needed = False
        if 'if_false' in meta and flags[meta['if_false']]:
            value_needed = False

        if not value_needed:
            continue

        fixed = FIXED_VALUES.get(cls, {})
        value = fixed.get(fld.name, sample_value(meta['type'], meta.get('subtype'), variant))
        kwargs[fld.name] = value
        if meta['type'] is boolean:
            flags[fld.name] = bool(value)

    return cls(**kwargs)


def all_message_classes() -> list[tuple[Channel, bool, int, type[MessageDataclass]]]:
    """Every message: (channel, sent by the server, code, class)"""
    result: list[tuple[Channel, bool, int, type[MessageDataclass]]] = []
    for channel, from_server in (
        (Channel.SERVER, True),
        (Channel.SERVER, False),
        (Channel.PEER_INIT, False),
        (Channel.PEER, False),
        (Channel.DISTRIBUTED, False),
    ):
        for message_id, cls in codec.message_classes(channel, from_server=from_server).items():
            result.append((channel, from_server, message_id, cls))
    return result


def decode(channel: Channel, from_server: bool, frame: bytes, **kwargs: Any) -> MessageDataclass:
    match channel:
        case Channel.SERVER:
            return (codec.decode_server_response if from_server else codec.decode_server_request)(frame, **kwargs)
        case Channel.PEER_INIT:
            return codec.decode_peer_init(frame, **kwargs)
        case Channel.PEER:
            return codec.decode_peer(frame, **kwargs)
        case Channel.DISTRIBUTED:
            return codec.decode_distributed(frame, **kwargs)


def sample_params() -> list[Any]:
    import pytest

    return [
        pytest.param(
            channel, from_server, cls, id=f"{channel.name.lower()}-{'rx' if from_server else 'tx'}-{cls.__qualname__}"
        )
        for channel, from_server, _, cls in all_message_classes()
    ]
