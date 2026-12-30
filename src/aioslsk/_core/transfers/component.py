"""The transfers as one component: what the client builds, starts and stops

It makes the parts, which have the operations that the handles of the API are
made of. Each operation that touches a file, or the state that decides what
happens to a file, takes the lock of the transfer, so whoever comes first wins
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from ..._model.config import TransferConfig
from ..._model.events import Event
from ..._model.hooks import DestinationPolicy
from ..._model.storage import DownloadStorage
from ..._store.transfer_store import TransferStore
from ..._transport.requests import RequestRegistry
from ..._transport.router import Router
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope
from ..ask import PeerSender
from .downloads.destination import DestinationPlanner
from .downloads.placement import DownloadPlacement
from .downloads.readers import DownloadData, Readers
from .handlers import TransferHandlers
from .progress import ProgressReporter
from .record import TransferRecord
from .runtime import TransferRuntime
from .service import Follower, TransferService
from .uploads.workflow import UploadPorts
from .workflow import UserLookup

__all__ = ['TransferUsers', 'Transfers']


class TransferUsers(Follower, UserLookup, Protocol):
    """What the transfers need of the users: their status and following them"""


class Transfers:
    """The downloads, from the request to the finished file, and the uploads

    Shared storage, readers and progress reporting serve both workflows.
    The runtime coordinates startup, shutdown and application commands.

    :param config: the transfer settings, read when they are used
    :param storage: where the bytes go
    :param policy: replaces the layout of the settings when it is given
    """

    def __init__(
        self,
        store: TransferStore,
        publish: Callable[[Event], None],
        clock: Clock,
        scope: TaskScope,
        config: ConfigView[TransferConfig],
        users: TransferUsers,
        peers: PeerSender,
        requests: RequestRegistry,
        uploads: UploadPorts,
        storage: DownloadStorage,
        policy: DestinationPolicy | None = None,
    ) -> None:
        download = config.select(lambda c: c.download)
        self.storage: DownloadStorage = storage
        self.planner: DestinationPlanner = DestinationPlanner(download, policy)
        self.service: TransferService = TransferService(
            store, publish, clock, scope, users, destination=self._destination
        )
        self.progress: ProgressReporter = ProgressReporter(
            self.service, publish, config.select(lambda c: c.progress_interval), scope, clock
        )
        self.runtime: TransferRuntime = TransferRuntime(
            self.service, storage, self.planner, config, users, peers, requests, uploads, self.progress, scope, clock
        )
        self.placement: DownloadPlacement = DownloadPlacement(
            self.runtime, self.runtime.downloads, self.planner, storage
        )
        self.readers: Readers = Readers(self.service, storage, self.runtime, clock, self.runtime.is_removing)
        self.handlers: TransferHandlers = TransferHandlers(self.service, self.runtime.downloads, self.runtime.uploads)

    def _destination(self, record: TransferRecord) -> Path | None:
        return self.planner.target_of(record)

    def register_handlers(self, router: Router) -> None:
        self.handlers.register_handlers(router)

    # Starting and stopping

    async def start(self) -> None:
        """Read the stored transfers and settle what a crash left half way,
        before anything is scheduled
        """
        await self.service.load(keeps_partial=getattr(self.storage, 'persistent', False))
        await self.runtime.start()

    async def stop(self) -> None:
        """Stop the tries that run and queue their transfers again, with what
        was received kept, and tell whoever waits that the client is going
        """
        self.readers.stop()
        await self.runtime.stop()

    def open_reader(self, record: TransferRecord) -> DownloadData:
        """Read the data of a download, also while it is received"""
        self.runtime.require_running()
        return DownloadData(self.readers, record)
