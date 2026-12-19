"""Public re-exports for ``aioslsk.errors``"""

from ._model.errors import (
    AioSlskError,
    AuthenticationError,
    ClientStoppedError,
    ListenError,
    PeerError,
    RequestTimeoutError,
    SubscriptionOverflowError,
)

__all__ = [
    'AioSlskError',
    'AuthenticationError',
    'ClientStoppedError',
    'ListenError',
    'PeerError',
    'RequestTimeoutError',
    'SubscriptionOverflowError',
]
