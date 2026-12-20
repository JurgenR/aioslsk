"""Where the bytes of downloads go, for code that extends the library

This module is provisional: the signatures of the protocol may change in a
minor release, with an entry in the changelog. The two storages that are
shipped, and the ``download_storage`` argument of :class:`.Client`, are
stable
"""

from ._core.transfers.memory import MemoryDownloadStorage
from ._core.transfers.storage import FileSystemDownloadStorage
from ._model.storage import DownloadStorage, FinalisationLog, PartialWriter, Recovery, RecoveryKind

__all__ = [
    'DownloadStorage',
    'FileSystemDownloadStorage',
    'FinalisationLog',
    'MemoryDownloadStorage',
    'PartialWriter',
    'Recovery',
    'RecoveryKind',
]
