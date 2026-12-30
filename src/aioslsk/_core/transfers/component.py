"""The transfers as one component: what the client builds, starts and stops

It holds the parts (service, storage, requester, attempts, finisher, progress)
and the operations that the handles of the API are made of. Each operation
that touches a file, or the state that decides what happens to a file, takes
the lock of the transfer, so whoever comes first wins
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Protocol

from ..._model.config import TransferConfig
from ..._model.events import Event
from ..._model.hooks import DestinationPolicy
from ..._model.paths import REMOTE_SEPARATOR, StrPath, to_path
from ..._model.storage import DownloadStorage
from ..._store.transfer_store import TransferStore
from ..._transport.requests import RequestRegistry
from ..._transport.router import Router
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope, run_to_completion, run_uninterruptible
from ..._util.turns import Turns
from ..ask import PeerSender
from .downloads.destination import DestinationPlanner, PlannedDestination
from .downloads.readers import DownloadData, Readers
from .handlers import TransferHandlers
from .progress import ProgressReporter
from .record import TransferRecord
from .runtime import TransferRuntime
from .service import Follower, TransferService
from .uploads.uploads import UploadPorts
from .workflow import TransferUsers as WorkflowUsers

__all__ = ['TransferUsers', 'Transfers']

QUEUE_BATCH: int = 200
"""Files of a folder that are stored together"""


class TransferUsers(Follower, WorkflowUsers, Protocol):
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
        self._folders: Turns[str] = Turns()
        """The folder downloads of a user are queued one after the other"""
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

    # Downloading

    def open_reader(self, record: TransferRecord) -> DownloadData:
        """Read the data of a download, also while it is received"""
        self.runtime.require_running()
        return DownloadData(self.readers, record)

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
        self.runtime.require_running()
        self._require_destination(directory)
        plan = self.planner.plan(username, remote_path, directory=directory, filename=filename)
        return await self.runtime.downloads.download(
            username,
            remote_path,
            directory_override=plan.directory_override,
            filename_override=plan.filename_override,
            layout_dir=plan.layout_dir,
            paused=paused,
        )

    def check_directory(self, directory: StrPath | None) -> str | None:
        """Raise what :meth:`download` would raise for this directory

        :return: the directory as it is stored with a transfer
        """
        self.runtime.require_running()
        self._require_destination(directory)
        return None if directory is None else self.planner.override(directory)

    async def download_files(
        self,
        username: str,
        remote_paths: Sequence[str],
        depth: int,
        queued: Callable[[Sequence[TransferRecord]], None],
        *,
        directory: StrPath | None = None,
    ) -> None:
        """Queue the files of a folder, see :meth:`.DestinationPlanner.plan_below`

        When it fails or the caller is cancelled half way, what was queued
        stays

        :param depth: how many of the first folders are left out
        :param queued: told which are queued, in order. Also of the last ones
            before an error or a cancellation is raised
        """
        base = self.check_directory(directory)
        # Until its transfers are there, the next one does not see the names
        # that this one gives
        async with self._folders.take(username):
            existing = self.service.planned_directories(username)
            planned = await run_uninterruptible(None, self._plan_folders, remote_paths, depth, base, existing)
            for start in range(0, len(remote_paths), QUEUE_BATCH):
                batch = remote_paths[start : start + QUEUE_BATCH]
                plans = [planned[_directory_of(path)] for path in batch]
                # The transfers are made whether or not the caller waits, so
                # who leaves waits for this batch to know them
                await run_to_completion(self._queue(username, batch, plans, queued))

    def _plan_folders(
        self,
        remote_paths: Sequence[str],
        depth: int,
        base: str | None,
        existing: Iterable[tuple[str, str | None, str | None]],
    ) -> dict[str, PlannedDestination]:
        # Most files are in a folder with others
        places = dict.fromkeys((_directory_of(path), override, layout) for path, override, layout in existing)
        return self.planner.plan_below(
            dict.fromkeys(map(_directory_of, remote_paths)),
            depth,
            base,
            [(directory, PlannedDestination(layout or '', override)) for directory, override, layout in places],
        )

    async def _queue(
        self,
        username: str,
        remote_paths: Sequence[str],
        plans: Sequence[PlannedDestination],
        queued: Callable[[Sequence[TransferRecord]], None],
    ) -> None:
        outcomes = await asyncio.gather(
            *(
                self.runtime.downloads.download(
                    username, path, directory_override=plan.directory_override, layout_dir=plan.layout_dir
                )
                for path, plan in zip(remote_paths, plans, strict=True)
            ),
            return_exceptions=True,
        )
        queued([outcome for outcome in outcomes if isinstance(outcome, TransferRecord)])
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome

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
        self.runtime.require_running()
        override = None
        if directory is not None:
            self._require_destination(directory)
            override = self.planner.override(directory)

        await self.runtime.downloads.set_destination(record, override, filename)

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


def _directory_of(remote_path: str) -> str:
    return remote_path.rpartition(REMOTE_SEPARATOR)[0]
