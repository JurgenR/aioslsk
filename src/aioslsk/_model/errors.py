"""Errors that the public API raises"""

from __future__ import annotations

__all__ = [
    'AioSlskError',
    'AuthenticationError',
    'PeerError',
    'RequestTimeoutError',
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
