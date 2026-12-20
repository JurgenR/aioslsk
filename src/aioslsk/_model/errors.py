"""Errors that the public API raises"""

from __future__ import annotations

__all__ = [
    'AioSlskError',
    'AuthenticationError',
    'ClientStoppedError',
    'ListenError',
    'PeerError',
    'RequestTimeoutError',
    'SubscriptionOverflowError',
]


class AioSlskError(Exception):
    """Base class of the errors of this library"""


class AuthenticationError(AioSlskError):
    """The server refused the login"""

    def __init__(self, reason: str = '') -> None:
        super().__init__(f"login refused by the server: {reason or 'no reason given'}")
        self.reason: str = reason


class RequestTimeoutError(AioSlskError):
    """A reply did not come in time"""

    def __init__(self, request: str) -> None:
        super().__init__(f"no reply to {request}")
        self.request: str = request


class PeerError(AioSlskError):
    """A peer could not be reached or the connection to it failed"""


class ClientStoppedError(AioSlskError):
    """The client is stopped, or stopping, and cannot do what was asked"""


class SubscriptionOverflowError(AioSlskError):
    """An event stream was not read fast enough and lost its events

    Read the state again and subscribe again
    """

    def __init__(self, maxsize: int) -> None:
        super().__init__(f"the event stream fell behind by more than {maxsize} events and was closed")
        self.maxsize: int = maxsize


class ListenError(AioSlskError):
    """The listening ports could not be opened as the settings require"""
