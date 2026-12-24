"""Where the bytes of downloads go, for code that extends the library

This module is provisional: the signatures of the protocol may change in a
minor release, with an entry in the changelog. The two storages that are
shipped, and the ``download_storage`` argument of :class:`.Client`, are
stable
"""

from ._core.storage.memory import MemoryDownloadStorage
from ._core.storage.filesystem import FileSystemDownloadStorage
from ._model.storage import DownloadStorage, FinalisationLog, PartialWriter, Recovery, RecoveryKind, StoredBytes

__all__ = [
    'DownloadStorage',
    'FileSystemDownloadStorage',
    'FinalisationLog',
    'MemoryDownloadStorage',
    'PartialWriter',
    'Recovery',
    'RecoveryKind',
    'StoredBytes',
]
