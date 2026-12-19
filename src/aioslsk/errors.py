"""Public re-exports for ``aioslsk.errors``"""

from ._model.errors import AioSlskError, AuthenticationError, PeerError, RequestTimeoutError

__all__ = [
    'AioSlskError',
    'AuthenticationError',
    'PeerError',
    'RequestTimeoutError',
]
