"""Where the files of downloads go, decided when they are queued and when the
application changes it
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Sequence

from ...._model.paths import REMOTE_SEPARATOR, StrPath, to_path
from ...._model.storage import DownloadStorage
from ...._util.tasks import run_to_completion, run_uninterruptible
from ...._util.turns import Turns
from ..record import TransferRecord
from ..service import TransferService
from ..workflow import WorkflowHost
from .destination import DestinationPlanner, PlannedDestination
from .workflow import Downloads

__all__ = ['DownloadPlacement']

QUEUE_BATCH: int = 200
"""Files of a folder that are stored together"""


class DownloadPlacement:
    """Queues downloads with the place that their files get"""

    def __init__(
        self,
        host: WorkflowHost,
        downloads: Downloads,
        planner: DestinationPlanner,
        storage: DownloadStorage,
    ) -> None:
        self._host = host
        self._service: TransferService = host.service
        self._downloads = downloads
        self._planner = planner
        self._storage = storage
        self._folders: Turns[str] = Turns()
        """The folder downloads of a user are queued one after the other"""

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
        self._host.require_running()
        self._require_destination(directory)
        plan = self._planner.plan(username, remote_path, directory=directory, filename=filename)
        return await self._downloads.download(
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
        self._host.require_running()
        self._require_destination(directory)
        return None if directory is None else self._planner.override(directory)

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
            existing = self._service.planned_directories(username)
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
        return self._planner.plan_below(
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
                self._downloads.download(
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
        self._host.require_running()
        override = None
        if directory is not None:
            self._require_destination(directory)
            override = self._planner.override(directory)

        await self._downloads.set_destination(record, override, filename)

    def _require_destination(self, directory: StrPath | None) -> None:
        if not getattr(self._storage, 'needs_target', True):
            return

        if directory is not None and to_path(directory).is_absolute():
            return

        try:
            self._planner.download_directory()

        except OSError as exc:
            raise ValueError(
                "there is no download directory: set Config.transfers.download.directory or give an absolute directory"
            ) from exc


def _directory_of(remote_path: str) -> str:
    return remote_path.rpartition(REMOTE_SEPARATOR)[0]
