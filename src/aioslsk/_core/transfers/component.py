"""The transfers as one component: what the client builds, starts and stops

It holds the parts (service, storage, requester, attempts, finisher, progress)
and the operations that the handles of the API are made of. Each operation
that touches a file, or the state that decides what happens to a file, takes
the lock of the transfer, so whoever comes first wins
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Coroutine
import logging
from pathlib import Path
from typing import Any, TypeVar, cast

from ..._model.config import TransferConfig
from ..._model.enums import TransferDirection, TransferState
from ..._model.errors import ClientStoppedError
from ..._model.events import Event
from ..._model.hooks import DestinationPolicy
from ..._model.paths import StrPath, to_path
from ..._model.storage import DownloadStorage, RecoveryKind
from ..._model.transfers import TransferSnapshot
from ..._store.transfer_store import TransferStore
from ..._transport.requests import RequestRegistry
from ..._transport.router import Router
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.tasks import ScopeClosedError, TaskScope
from .attempts import AttemptRegistry
from .destination import DestinationPlanner, PlannedDestination
from .finisher import StorageFinisher
from .handlers import TransferHandlers
from .progress import ProgressReporter
from .record import ACTIVE, FINISHED, InvalidTransition, TransferRecord
from .requester import DownloadRequester, PeerSender, Users
from .service import StaleTransferError, TransferService

__all__ = ['Transfers']

logger = logging.getLogger(__name__)

T = TypeVar('T')

RESUMABLE: frozenset[TransferState] = frozenset({TransferState.PAUSED, TransferState.FAILED})
"""Where a resume continues from, a finished or aborted transfer starts over"""
PAUSABLE: frozenset[TransferState] = frozenset(
    {TransferState.QUEUED, TransferState.CONNECTING, TransferState.TRANSFERRING}
)


class Transfers:
    """The downloads, from the request to the finished file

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
        users: Users,
        peers: PeerSender,
        requests: RequestRegistry,
        storage: DownloadStorage,
        policy: DestinationPolicy | None = None,
        *,
        strict: bool = False,
    ) -> None:
        download = config.select(lambda c: c.download)
        self.storage: DownloadStorage = storage
        self.planner: DestinationPlanner = DestinationPlanner(download, policy)
        self.service: TransferService = TransferService(
            store, publish, clock, scope, destination=self._destination, strict=strict
        )
        self.finisher: StorageFinisher = StorageFinisher(self.service, storage, self.planner, download)
        self.requester: DownloadRequester = DownloadRequester(
            self.service, users, peers, requests, config.select(lambda c: c.retry), scope, clock
        )
        self.attempts: AttemptRegistry = AttemptRegistry(
            self.service, storage, self.finisher, self.requester.attempt_ended, scope, clock
        )
        self.handlers: TransferHandlers = TransferHandlers(self.service, self.attempts, self.requester)
        self.progress: ProgressReporter = ProgressReporter(
            self.service, publish, config.select(lambda c: c.progress_interval), scope, clock
        )
        self._scope: TaskScope = scope
        self._waiting: dict[int, set[asyncio.Future[Any]]] = {}
        self._removing: Counter[int] = Counter()
        self._operations: set[asyncio.Task[Any]] = set()
        self._stopped: bool = False

        # What the parts of the transfers tell each other is wired here: the
        # order of the steps is part of the rules, and a transfers object that
        # lacks one of them looks usable but is not
        self.service.added.connect(self.requester.on_added)
        self.service.changed.connect(self._on_changed)
        self.service.removed.connect(self._on_removed)

    def _destination(self, record: TransferRecord) -> Path | None:
        plan = PlannedDestination(record.layout_dir or '', record.directory_override, record.filename_override)
        return self.planner.target(plan, record.remote_path)

    def register_handlers(self, router: Router) -> None:
        self.handlers.register_handlers(router)

    # Starting and stopping

    async def start(self) -> None:
        """Read the stored transfers and settle what a crash left half way,
        before anything is scheduled
        """
        self._stopped = False
        await self.service.load()
        await self.finisher.recover()
        await self.finisher.cleanup()
        self.requester.resume()
        self.progress.start()

    async def stop(self) -> None:
        """Stop the tries that run and queue their transfers again, with what
        was received kept, and tell whoever waits that the client is going
        """
        self._stopped = True
        self.attempts.close()
        # Nothing is asked of a peer for the transfers that are queued again
        self.requester.session_ended()
        self.progress.stop()
        self._wake_all(ClientStoppedError("the client is stopping"))

        # What the application asked for and is not done is finished first:
        # it uses the storage and the database, which are closed after this
        while self._operations:
            await asyncio.wait(tuple(self._operations))

        for record in tuple(self.service):
            if record.state not in ACTIVE:
                continue

            # A finalisation that is under way is waited for, not cut in half
            async with self.service.lock(record):
                if record.removed or record.state not in ACTIVE:
                    continue

                self.service.move(record, TransferState.QUEUED)
                await self.attempts.stop(record)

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
        self._require_running()
        self._require_destination(directory)
        plan = self.planner.plan(username, remote_path, directory=directory, filename=filename)
        return await self._owned(
            'download',
            self.service.add_download(
                username,
                remote_path,
                directory_override=plan.directory_override,
                filename_override=plan.filename_override,
                layout_dir=plan.layout_dir,
                paused=paused,
            ),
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

    def _require_running(self) -> None:
        if self._stopped:
            raise ClientStoppedError("the transfers are stopped")

    async def _owned(self, name: str, operation: Coroutine[Any, Any, T]) -> T:
        """Run what the application asked for as a task of the scope

        The operation is the scope's, not the caller's: a caller that is
        cancelled does not leave it half done, and :meth:`stop` and the close
        of the storage and the database wait for it. It is admitted before
        anything is awaited, and not at all once the transfers are stopped

        :raise ClientStoppedError: the transfers are stopped, or stop before
            the operation ends
        """
        if self._stopped:
            operation.close()
            raise ClientStoppedError("the transfers are stopped")

        async def run() -> tuple[T | None, Exception | None]:
            # What the operation raises is for the caller, not a failure of the scope
            try:
                return await operation, None

            except Exception as exc:
                return None, exc

        try:
            task = self._scope.spawn(run(), name=f'transfers/{name}', owning=True)

        except ScopeClosedError as exc:
            raise ClientStoppedError("the client is stopping") from exc

        self._operations.add(task)
        task.add_done_callback(self._operations.discard)
        try:
            result, error = await asyncio.shield(task)

        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task.cancelled() and (current is None or not current.cancelling()):
                # The scope was closed under the operation
                raise ClientStoppedError("the client stopped") from None

            raise

        if error is not None:
            raise error

        return cast(T, result)

    # What a handle does

    async def pause(self, record: TransferRecord) -> None:
        """Stop a transfer and keep what was received

        :raise InvalidTransition: the transfer is over
        """
        await self._owned('pause', self._pause(record))

    async def _pause(self, record: TransferRecord) -> None:
        async with self.service.lock(record):
            if record.state is TransferState.PAUSED:
                return

            if record.state not in PAUSABLE:
                raise InvalidTransition(record, TransferState.PAUSED)

            self.service.move(record, TransferState.PAUSED)
            await self.attempts.stop(record)

    async def resume(self, record: TransferRecord) -> None:
        """Continue a paused or failed transfer from what was received

        :raise InvalidTransition: the transfer is complete or aborted, which
            start over
        """
        await self._owned('resume', self._resume(record))

    async def _resume(self, record: TransferRecord) -> None:
        async with self.service.lock(record):
            if record.state in PAUSABLE:
                return

            if record.state not in RESUMABLE:
                raise InvalidTransition(record, TransferState.QUEUED, "only a paused or failed transfer resumes")

            if record.finalisation is not None:
                # A finalisation that was cut short may have put the file in
                # its place, which a new download would not know
                kind = await self.finisher.settle_locked(record)
                if kind is RecoveryKind.COMPLETE:
                    return

                if kind is RecoveryKind.FAILED:
                    reason = record.failure.message if record.failure is not None else "its file is not settled"
                    raise InvalidTransition(record, TransferState.QUEUED, reason)

            self.service.move(record, TransferState.QUEUED)

    async def abort(self, record: TransferRecord) -> None:
        """Stop a transfer for good and delete what was received. Aborting a
        transfer that is aborted does nothing

        :raise InvalidTransition: the transfer is complete, its file is the
            user's
        """
        await self._owned('abort', self.finisher.abort(record, self.attempts.stop))

    async def remove(self, record: TransferRecord) -> None:
        """Forget a transfer. One that is not over is aborted first, a
        finished file is kept
        """
        await self._owned('remove', self._remove(record))

    async def _remove(self, record: TransferRecord) -> None:
        # The abort on the way is not what a waiter is told about, the removal is
        self._removing[record.id] += 1
        try:
            await self.finisher.remove(record, self.attempts.stop)

        finally:
            self._removing[record.id] -= 1
            if not self._removing[record.id]:
                del self._removing[record.id]
                # The removal failed: the transfer is what it is now
                if not record.removed and record.state in FINISHED:
                    self._settle(record)

    async def request_place_in_queue(self, record: TransferRecord) -> int:
        """Ask the peer for the place of the download in its queue

        :raise InvalidTransition: the transfer is not waiting in a queue
        :raise PeerError: the peer could not be reached
        :raise TimeoutError: the peer did not answer in time
        """
        self._require_running()
        if record.direction is not TransferDirection.DOWNLOAD or record.state is not TransferState.QUEUED:
            raise InvalidTransition(record, TransferState.QUEUED, "the transfer is not waiting in a queue")

        # The handler of the reply updates the record, a newer position that
        # came in the meantime must not be overwritten by this one
        place = await self.requester.request_place_in_queue(record)
        self._require_running()
        return place

    async def wait(self, record: TransferRecord) -> TransferSnapshot:
        """Return the transfer as it is when it becomes ``COMPLETE``, ``FAILED``
        or ``ABORTED``. The first of these after the call counts, also when the
        transfer is resumed before the caller runs again

        When the transfer is being removed, the removal is what is waited for:
        the transfer is gone or, when that fails, it is as it was left

        :raise StaleTransferError: the transfer was removed
        :raise ClientStoppedError: the client stops meanwhile
        """
        self._require_running()
        if record.removed:
            raise StaleTransferError(f"transfer {record.id} was removed")

        # A transfer that is being removed is aborted on the way. Whoever
        # asks now waits for the outcome of the removal like the others
        if record.state in FINISHED and record.id not in self._removing:
            return self.service.snapshot(record)

        future = asyncio.get_running_loop().create_future()
        waiting = self._waiting.setdefault(record.id, set())
        waiting.add(future)
        try:
            return cast(TransferSnapshot, await future)

        finally:
            waiting.discard(future)
            if not waiting:
                self._waiting.pop(record.id, None)

    # Told by the service

    def _on_changed(self, record: TransferRecord, previous: TransferState) -> None:
        # The attempt first: a transfer that leaves the active states ends its
        # try before the requester decides what is next. The waiters come last,
        # they are told what everything else settled
        self.attempts.on_changed(record, previous)
        self.requester.on_changed(record, previous)
        self.progress.on_changed(record, previous)
        if record.state in FINISHED and record.id not in self._removing:
            self._settle(record)

    def _on_removed(self, record: TransferRecord) -> None:
        self.attempts.on_removed(record)
        self.requester.on_removed(record)
        self._wake(record.id, StaleTransferError(f"transfer {record.id} was removed"))

    def _settle(self, record: TransferRecord) -> None:
        """Give the waiters the transfer as it is now, all the same"""
        waiting = self._waiting.get(record.id)
        if waiting is None:
            return

        snapshot = self.service.snapshot(record)
        for future in tuple(waiting):
            if not future.done():
                future.set_result(snapshot)

    def _wake(self, transfer_id: int, error: Exception) -> None:
        for future in tuple(self._waiting.get(transfer_id, ())):
            if not future.done():
                future.set_exception(error)

    def _wake_all(self, error: Exception) -> None:
        for transfer_id in tuple(self._waiting):
            self._wake(transfer_id, error)
