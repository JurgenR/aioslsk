"""The transfers as one component: what the client builds, starts and stops

It holds the parts (service, storage, requester, attempts, finisher, progress)
and the operations that the handles of the API are made of. Each operation
that touches a file, or the state that decides what happens to a file, takes
the lock of the transfer, so whoever comes first wins
"""

from __future__ import annotations

from collections.abc import Callable
import logging
from pathlib import Path
from typing import Protocol

from ..._model.config import TransferConfig
from ..._model.events import Event
from ..._model.hooks import DestinationPolicy
from ..._model.paths import StrPath, to_path
from ..._model.storage import DownloadStorage
from ..._model.transfers import TransferSnapshot
from ..._store.transfer_store import TransferStore
from ..._transport.requests import RequestRegistry
from ..._transport.router import Router
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope
from .attempts import AttemptRunner
from .controller import TransferController
from .destination import DestinationPlanner, PlannedDestination
from .finisher import StorageFinisher
from .handlers import TransferHandlers
from .progress import ProgressReporter
from .record import TransferRecord
from .requester import PeerSender, Users
from .service import Follower, TransferService

__all__ = ['TransferUsers', 'Transfers']

logger = logging.getLogger(__name__)


class TransferUsers(Follower, Users, Protocol):
    """What the transfers need of the users: their status and following them"""


class Transfers:
    """The downloads, from the request to the finished file

    It builds the parts and hands the operations that the handles of the API
    are made of to the controller, which decides what happens to a transfer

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
        self.controller: TransferController = TransferController(
            self.service, storage, self.planner, config, users, peers, requests, self.progress, scope, clock
        )
        self.attempts: AttemptRunner = self.controller.attempts
        self.finisher: StorageFinisher = self.controller.finisher
        self.handlers: TransferHandlers = TransferHandlers(self.service, self.controller)

    def _destination(self, record: TransferRecord) -> Path | None:
        plan = PlannedDestination(
            record.data.layout_dir or '', record.data.directory_override, record.data.filename_override
        )
        return self.planner.target(plan, record.remote_path)

    def register_handlers(self, router: Router) -> None:
        self.handlers.register_handlers(router)

    # Starting and stopping

    async def start(self) -> None:
        """Read the stored transfers and settle what a crash left half way,
        before anything is scheduled
        """
        await self.service.load()
        await self.controller.start()

    async def stop(self) -> None:
        """Stop the tries that run and queue their transfers again, with what
        was received kept, and tell whoever waits that the client is going
        """
        await self.controller.stop()

    # Downloading

    async def download(
        self,
        username: str,
        remote_path: str,
        *,
        directory: StrPath | None = None,
        filename: str | None = None,
        paused: bool = False,
    ) -> TransferRecord:
        """Queue a download, or find the one that exists for this file

        :raise ValueError: nothing says where a download goes: there is no
            download directory in the settings and ``directory`` is not an
            absolute path
        :raise UnsafeDownloadPathError: ``directory`` or the policy lead out of
            the download directory
        """
        self.controller.require_running()
        self._require_destination(directory)
        plan = self.planner.plan(username, remote_path, directory=directory, filename=filename)
        return await self.controller.download(
            username,
            remote_path,
            directory_override=plan.directory_override,
            filename_override=plan.filename_override,
            layout_dir=plan.layout_dir,
            paused=paused,
        )

    def _require_destination(self, directory: StrPath | None) -> None:
        if not getattr(self.storage, 'needs_target', True):
            return

        if directory is not None and to_path(directory).is_absolute():
            return

        try:
            self.planner.download_directory()

        except OSError as exc:
            raise ValueError(
                "there is no download directory: set Config.transfers.download.directory or give an absolute directory"
            ) from exc

    # What a handle does

    async def pause(self, record: TransferRecord) -> None:
        """Stop a transfer and keep what was received

        :raise InvalidTransition: the transfer is over
        """
        await self.controller.pause(record)

    async def resume(self, record: TransferRecord) -> None:
        """Continue a paused or failed transfer from what was received

        :raise InvalidTransition: the transfer is complete or aborted, which
            start over
        """
        await self.controller.resume(record)

    async def abort(self, record: TransferRecord) -> None:
        """Stop a transfer for good and delete what was received. Aborting a
        transfer that is aborted does nothing

        :raise InvalidTransition: the transfer is complete, its file is the
            user's
        """
        await self.controller.abort(record)

    async def remove(self, record: TransferRecord) -> None:
        """Forget a transfer. One that is not over is aborted first, a
        finished file is kept
        """
        await self.controller.remove(record)

    async def request_place_in_queue(self, record: TransferRecord) -> int:
        """Ask the peer for the place of the download in its queue

        :raise InvalidTransition: the transfer is not waiting in a queue
        :raise PeerError: the peer could not be reached
        :raise TimeoutError: the peer did not answer in time
        """
        return await self.controller.request_place_in_queue(record)

    async def wait(self, record: TransferRecord) -> TransferSnapshot:
        """Return the transfer as it is when it becomes ``COMPLETE``, ``FAILED``
        or ``ABORTED``

        :raise StaleTransferError: the transfer was removed
        :raise ClientStoppedError: the client stops meanwhile
        """
        return await self.controller.wait(record)
