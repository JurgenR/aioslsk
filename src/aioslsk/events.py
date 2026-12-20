"""Public re-exports for ``aioslsk.events``

The events themselves and what is needed to subscribe to them, which is
:attr:`.Client.events`
"""

from ._api.bus import EventStream, Events, Subscription
from ._model.enums import OverflowPolicy
from ._model.events import (
    AdminMessageReceived,
    ClientEvent,
    ClientStateChanged,
    ConfigChanged,
    Event,
    Kicked,
    TransferAdded,
    TransferEvent,
    TransferRemoved,
    TransfersProgressed,
    TransferStateChanged,
)

__all__ = [
    'AdminMessageReceived',
    'ClientEvent',
    'ClientStateChanged',
    'ConfigChanged',
    'Event',
    'EventStream',
    'Events',
    'Kicked',
    'OverflowPolicy',
    'Subscription',
    'TransferAdded',
    'TransferEvent',
    'TransferRemoved',
    'TransferStateChanged',
    'TransfersProgressed',
]
