"""Public re-exports for ``aioslsk.errors``"""

from ._model.errors import (
    AioSlskError,
    AuthenticationError,
    ClientStoppedError,
    DataDirLockedError,
    ListenError,
    PeerError,
    RequestTimeoutError,
    StoreError,
    StoreVersionError,
    SubscriptionOverflowError,
)

__all__ = [
    'AioSlskError',
    'AuthenticationError',
    'ClientStoppedError',
    'DataDirLockedError',
    'ListenError',
    'PeerError',
    'RequestTimeoutError',
    'StoreError',
    'StoreVersionError',
    'SubscriptionOverflowError',
]
