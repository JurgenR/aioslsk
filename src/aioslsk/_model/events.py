"""The events of the public event bus

Every event is a frozen value that describes a change after it happened. A
subscription to a class receives its subclasses too, so ``ClientEvent`` is
every event about the client itself
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import Config
from .enums import ClientState, StateReason, TransferState
from .transfers import TransferSnapshot
from .types import TransferId

__all__ = [
    'AdminMessageReceived',
    'ClientEvent',
    'ClientStateChanged',
    'ConfigChanged',
    'Event',
    'Kicked',
    'TransferAdded',
    'TransferEvent',
    'TransferRemoved',
    'TransferStateChanged',
    'TransfersProgressed',
]


@dataclass(frozen=True, slots=True)
class Event:
    """Base class of all events"""


@dataclass(frozen=True, slots=True)
class ClientEvent(Event):
    """Events about the client itself"""


@dataclass(frozen=True, slots=True)
class ClientStateChanged(ClientEvent):
    """The client went from one state to another"""

    previous: ClientState
    current: ClientState
    reason: StateReason | None = None
    """Why, where the change needs an explanation. ``None`` for the ordinary
    progress of connecting
    """


@dataclass(frozen=True, slots=True)
class ConfigChanged(ClientEvent):
    """The configuration was replaced"""

    config: Config
    previous: Config
    restart_required: bool = False
    """Part of the change only takes effect when the client starts again,
    until then the values it started with stay in use
    """


@dataclass(frozen=True, slots=True)
class AdminMessageReceived(ClientEvent):
    """The server sent a message to everyone, for example before it goes down"""

    message: str


@dataclass(frozen=True, slots=True)
class Kicked(ClientEvent):
    """The same account logged in elsewhere and the server ended this session"""


@dataclass(frozen=True, slots=True)
class TransferEvent(Event):
    """Events about transfers"""


@dataclass(frozen=True, slots=True)
class TransferAdded(TransferEvent):
    """A transfer was created"""

    snapshot: TransferSnapshot


@dataclass(frozen=True, slots=True)
class TransferStateChanged(TransferEvent):
    """A transfer went from one state to another"""

    snapshot: TransferSnapshot
    """The transfer in its new state"""
    previous: TransferState


@dataclass(frozen=True, slots=True)
class TransfersProgressed(TransferEvent):
    """The transfers that moved bytes since the last event, in the order that
    they were created
    """

    updates: tuple[TransferSnapshot, ...]


@dataclass(frozen=True, slots=True)
class TransferRemoved(TransferEvent):
    """A transfer was forgotten"""

    transfer_id: TransferId
    snapshot: TransferSnapshot
    """The transfer as it was when it was removed"""
