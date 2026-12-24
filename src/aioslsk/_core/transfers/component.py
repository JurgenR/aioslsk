"""The transfers as one component: what the client builds, starts and stops

It holds the parts (service, storage, requester, attempts, finisher, progress)
and the operations that the handles of the API are made of. Each operation
that touches a file, or the state that decides what happens to a file, takes
the lock of the transfer, so whoever comes first wins
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from ..._model.config import TransferConfig
from ..._model.events import Event
from ..._model.hooks import DestinationPolicy
from ..._model.paths import StrPath, to_path
from ..._model.storage import DownloadStorage
from ..._store.transfer_store import TransferStore
from ..._transport.requests import RequestRegistry
from ..._transport.router import Router
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope
from .controller import TransferController, UploadPorts
from .controller import TransferUsers as ControllerUsers
from .destination import DestinationPlanner
from .handlers import TransferHandlers
from .progress import ProgressReporter
from .record import TransferRecord
from .requester import PeerSender
from .service import Follower, TransferService

__all__ = ['TransferUsers', 'Transfers']


class TransferUsers(Follower, ControllerUsers, Protocol):
    """What the transfers need of the users: their status and following them"""


class Transfers:
    """The downloads, from the request to the finished file, and the uploads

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
        self.controller: TransferController = TransferController(
            self.service, storage, self.planner, config, users, peers, requests, uploads, self.progress, scope, clock
        )
        self.handlers: TransferHandlers = TransferHandlers(self.service, self.controller)

    def _destination(self, record: TransferRecord) -> Path | None:
        return self.planner.target_of(record)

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

    async def set_destination(
        self, record: TransferRecord, *, directory: StrPath | None = None, filename: str | None = None
    ) -> None:
        """Change where the file of a download goes, ``None`` leaves that part
        as it is

        :raise ValueError: ``directory`` is relative and there is no download
            directory in the settings
        :raise UnsafeDownloadPathError: ``directory`` leaves the download
            directory
        :raise InvalidTransition: the download is complete, or it is an upload
        """
        self.controller.require_running()
        override = None
        if directory is not None:
            self._require_destination(directory)
            override = self.planner.override(directory)

        await self.controller.set_destination(record, override, filename)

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
