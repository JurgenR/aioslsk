"""Errors of the transport"""

from __future__ import annotations

from .._model.errors import AioSlskError
from .types import CloseReason

__all__ = [
    'ConnectionLost',
    'ConnectionOverloaded',
    'DuplicateOwnerError',
    'ListenError',
]


class ConnectionLost(AioSlskError):
    """The connection is closed, or closed while it was being used"""

    def __init__(self, reason: CloseReason, detail: str = '') -> None:
        super().__init__(f"connection lost ({reason.value}){': ' + detail if detail else ''}")
        self.reason: CloseReason = reason


class ConnectionOverloaded(ConnectionLost):
    """The peer does not read what is sent to it"""

    def __init__(self, buffered: int, limit: int) -> None:
        super().__init__(CloseReason.OVERLOADED, f"{buffered} bytes waiting to be sent, limit is {limit}")


class DuplicateOwnerError(RuntimeError):
    """A message type already has an owner"""


class ListenError(AioSlskError):
    """The listening ports could not be opened as the settings require"""
