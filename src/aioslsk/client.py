"""The composition root

Everything is built here and nothing does I/O until :meth:`Client.start`. What
lives as long as the client (the configuration, the event bus and the facades)
is in :class:`Client`, what is built again for every start is in the run
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import inspect
import logging
from pathlib import Path
from types import TracebackType
from typing import ClassVar, Self

from ._api.bus import EventBus, Events
from ._api.chat import Chat as ChatApi
from ._api.config_holder import ConfigHolder, ConfigHook
from ._api.interests import Interests as InterestsApi
from ._api.raw import Raw as RawApi, RawObservers
from ._api.rooms import Rooms as RoomsApi
from ._api.run import RunAccess
from ._api.search import Searches as SearchesApi
from ._api.session import Session as SessionApi
from ._api.shares import Shares as SharesApi
from ._api.transfers import Transfers as TransfersApi
from ._api.users import Users as UsersApi
from ._core.ask import not_connected, to_not_connected
from ._core.chat import Chat
from ._core.distributed import Distributed
from ._core.interests import Interests
from ._core.peer_info import PeerInfo
from ._core.raw import RawMessages
from ._core.rooms import Rooms
from ._core.search.responder import SearchResponder
from ._core.search.service import SearchService
from ._core.session import Session
from ._core.shares.component import SharedDirectories
from ._core.shares.metadata import mutagen_extractor
from ._core.shares.replies import UploadLoad
from ._core.transfers.component import Transfers
from ._core.transfers.controller import UploadPorts
from ._core.transfers.progress import merge_progress
from ._core.transfers.upload_rules import DefaultUploadPolicy
from ._core.storage.filesystem import FileSystemDownloadStorage
from ._core.users.registry import UserRegistry
from ._core.users.service import UserService
from ._core.users.tracker import Tracker
from ._model.config import Config
from ._model.enums import ClientState, StateReason
from ._model.errors import ClientStoppedError
from ._model.events import ScanProgressed, ShareEvent, TransferEvent, TransfersProgressed
from ._model.hooks import AttributeExtractor, DestinationPolicy, UploadPolicy
from ._model.storage import DownloadStorage
from ._store.db import Database
from ._model.transfers import TransferStats
from ._store.remote_shares import RemoteShareFiles
from ._store.shares_index import SharesIndex
from ._store.transfer_store import TransferStore
from ._transport.connector import PeerConnector
from ._transport.decoder import Decoder
from ._transport.errors import ConnectionLost
from ._transport.limits import RateLimits
from ._transport.listener import Listener
from ._transport.pool import PeerPool
from ._transport.requests import RequestRegistry
from ._transport.router import Router
from ._transport.server_link import ServerLink
from ._transport.types import CloseReason, PeerKind
from ._util.clock import Clock, SystemClock
from ._util.tasks import Once, ScopeClosedError, TaskScope
from ._util.tickets import TicketGenerator

__all__ = ["Client"]

logger = logging.getLogger(__name__)

STARTUP_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` gives a start that is in progress to end"""
TRANSFERS_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` gives the tries that run to end and their
transfers to be queued again
"""
SHARES_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` waits for the scan to stop, which reads one
file to the end
"""
LISTENER_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` waits for the listening ports to close"""
POOL_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` waits for the peer connections to close"""
LINK_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` waits for the server connection to close"""
TASKS_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` gives the tasks to finish before they are
cancelled
"""
TASKS_MARGIN: float = 1
"""Seconds that the step of the tasks is given on top of the above, for what
cancelling takes
"""
FILES_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` waits for the download storage to close,
which waits for the tasks that own a file
"""
STORE_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` waits for the database to close, which
waits for the tasks that own a resource
"""
DECODER_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` waits for the running decodes"""
EVENT_DELIVERY_TIMEOUT: float = 5
"""Seconds that :meth:`Client.stop` gives the event callbacks to receive what
is queued
"""


def _data_dir(config: Config) -> Path | None:
    return None if config.data_dir is None else Path(config.data_dir)


class _ClientRun:
    """What lives from one start of the client to the stop after it

    It is built before the start and does no I/O until then, and it stays to
    be read until the next start replaces it. It is stopped once and never
    started again. The configuration and the event bus are the client's

    :param opened: the transfers of the run before this one, which the handles
        read until this run opened its own
    :param observers: who wants to see the messages that come in
    """

    def __init__(
        self,
        bus: EventBus,
        holder: ConfigHolder,
        clock: Clock,
        *,
        strict: bool,
        destination_policy: DestinationPolicy | None,
        upload_policy: UploadPolicy,
        download_storage: DownloadStorage | None,
        attribute_extractor: AttributeExtractor,
        opened: tuple[Transfers, str] | None,
        observers: RawObservers,
    ) -> None:
        self._bus: EventBus = bus
        self._observers: RawObservers = observers
        self._holder: ConfigHolder = holder
        self._clock: Clock = clock
        self._destination_policy: DestinationPolicy | None = destination_policy
        self._upload_policy: UploadPolicy = upload_policy
        self._download_storage: DownloadStorage | None = download_storage
        self._owned_storage: FileSystemDownloadStorage | None = None
        self._startup: asyncio.Task[Exception | None] | None = None
        self._stop_reason: StateReason | None = None
        self._shutdown: Once = Once(self._close_everything, name='client/stop')
        self._events_closed: Once = Once(self._close_events, name='client/stop/events')
        self._steps: dict[str, Once] = {}
        """The steps of the shutdown, by name, for the ones that overran"""
        self.scope: TaskScope = TaskScope('client', strict=strict, clock=clock)
        # Stopping because of a failure cannot be a task of the scope it closes
        self._supervisor: TaskScope = TaskScope('client/supervisor', strict=strict, clock=clock)

        publish = bus.publish
        effective = holder.effective
        network = effective.select(lambda c: c.network)
        credentials = effective.select(lambda c: c.credentials)

        self.database: Database = Database(effective.select(_data_dir), on_failure=self.fail)
        self.transfer_store: TransferStore = TransferStore(self.database)

        self.requests: RequestRegistry = RequestRegistry(clock, strict=strict)
        self.router: Router = Router(self.requests, strict=strict)
        self.decoder: Decoder = Decoder()
        self.limits: RateLimits = RateLimits(network.select(lambda n: n.limits), clock)
        self.tickets: TicketGenerator = TicketGenerator()

        self.link: ServerLink = ServerLink(
            network, self.router, self.requests, self.decoder, self.scope.child('server'), clock
        )
        self.connector: PeerConnector = PeerConnector(
            network,
            credentials,
            self.link,
            self.requests,
            self.limits,
            self.tickets,
            self.decoder,
            self.scope.child('connector'),
            clock,
        )
        self.listener: Listener = Listener(network, self.connector, self.link, self.scope.child('listener'), clock)
        self.pool: PeerPool = PeerPool(self.connector, self.router, self.requests, self.scope.child('pool'))
        users_config = effective.select(lambda c: c.users)
        users_scope = self.scope.child('users')
        self.tracker: Tracker = Tracker(self.link, self.requests, users_scope, clock)
        self.users: UserRegistry = UserRegistry(self.tracker, users_config, publish, clock)
        self.remote_share_files: RemoteShareFiles = RemoteShareFiles()
        self.user_service: UserService = UserService(
            self.users,
            self.link,
            self.pool,
            self.requests,
            self.tickets,
            publish,
            users_scope,
            clock,
            self.remote_share_files,
        )
        self.shares: SharedDirectories = SharedDirectories(
            SharesIndex(self.database),
            self.link,
            effective.select(lambda c: c.shares),
            users_config,
            effective.select(lambda c: c.transfers.download),
            effective.select(lambda c: c.search),
            attribute_extractor,
            publish,
            self.scope.child('shares'),
            clock,
        )
        self.peer_info: PeerInfo = PeerInfo(
            self.shares.service,
            effective.select(lambda c: c.info),
            self._transfer_stats,
            self.pool,
            self.scope.child('peer_info'),
        )
        self.searches: SearchService = SearchService(
            self.link,
            self.pool,
            self.tickets,
            effective.select(lambda c: c.search),
            publish,
            self.scope.child('searches'),
        )
        self.search_responder: SearchResponder = SearchResponder(
            self.shares.service,
            self.pool,
            effective.select(lambda c: c.search),
            publish,
            self.scope.child('search_responder'),
            clock,
            load=self._upload_load,
        )
        self.distributed: Distributed = Distributed(
            self.link, self.connector, self.search_responder, self.router, self.scope.child('distributed'), clock
        )
        self.users.set_speed_listener(self.distributed.speed_changed)
        self.chat: Chat = Chat(self.link, users_config, publish)
        self.interests: Interests = Interests(self.link, effective.select(lambda c: c.interests), publish)
        self.rooms: Rooms = Rooms(
            self.link,
            self.requests,
            self.users,
            effective.select(lambda c: c.rooms),
            users_config,
            publish,
            self.scope.child('rooms'),
            clock,
        )
        self.raw: RawMessages = RawMessages(self.link, self.pool, self.requests, self.router, observers.seen)
        self.session: Session = Session(
            self.link,
            self.listener,
            credentials,
            network.select(lambda n: n.reconnect),
            publish,
            self.scope.child('session'),
            clock,
            on_failure=self.fail,
        )

        for component in (
            self.connector,
            self.session,
            self.users,
            self.user_service,
            self.peer_info,
            self.searches,
            self.search_responder,
            self.distributed,
            self.chat,
            self.interests,
            self.rooms,
        ):
            component.register_handlers(self.router)

        # The order in which the services start their session, and the reverse
        # order in which they end it
        self.session.participants.extend(
            [
                self.users,
                self.shares.service,
                self.distributed,
                self.interests,
                self.rooms,
                self.searches,
                self.search_responder,
            ]
        )
        self.connector.set_acceptor(PeerKind.PEER, self.pool.adopt)
        self.connector.set_acceptor(PeerKind.DISTRIBUTED, self.distributed.accept)
        self.link.set_close_handler(self.session.on_server_closed)
        self.session.set_status_listener(self.users.own_status_changed)
        self.session.set_privileges_listener(self.users.own_privileges_told)
        self.session.set_password_listener(holder.password_changed)
        holder.set_validator(self.shares.check_config)
        self._hooks: list[ConfigHook] = [self.limits, self.users, self.interests, self.shares]
        holder.set_hooks(self._hooks)

        self.transfers: Transfers | None = None
        """The transfers of this run, once the database is open"""
        self.opened_transfers: tuple[Transfers, str] | None = opened
        """The transfers that can be read and the identity of their database,
        they stay for the handles after the client stopped
        """

    @property
    def state(self) -> ClientState:
        return self.session.state

    @property
    def starting(self) -> bool:
        """A caller of :meth:`start` has not returned yet"""
        return self._startup is not None

    @property
    def ended(self) -> bool:
        """The run was asked to stop, it may still be busy with it"""
        return self._shutdown.started

    def require_finished(self) -> None:
        """Refuse a new run while anything of this one is busy: it could
        still use what the new run opens

        :raise ClientStoppedError: something is busy
        """
        busy = [name for name, step in self._steps.items() if not step.done]
        if self.scope.unfinished_owning:
            busy.append('the tasks that own a resource')
        if not self._events_closed.done:
            busy.append('the event delivery')
        if busy:
            raise ClientStoppedError(f"the previous run has not finished stopping: {', '.join(busy)}")

    # Starting

    async def start(self) -> None:
        """Do the steps of :meth:`Client.start`, and undo them when one fails
        or the caller is cancelled
        """
        self._holder.capture()
        # A task of its own, so that stop() can end it while this waits
        task = self._supervisor.spawn(self._open(), name='client/start')
        self._startup = task
        try:
            try:
                await asyncio.wait([task])

            except BaseException:
                task.cancel()
                try:
                    await asyncio.wait([task])

                finally:
                    await self.stop(None)

                raise

            if task.cancelled():
                raise ClientStoppedError("the client was stopped while it was starting")

            failure = task.result()
            if failure is not None:
                await self.stop(None)
                if isinstance(failure, ConnectionLost):
                    raise to_not_connected(failure) from failure

                raise failure

        finally:
            self._startup = None

    async def _open(self) -> Exception | None:
        """The steps of :meth:`start`, the failure is the result"""
        try:
            await self.database.open()
            await self.remote_share_files.start(self.database.path.parent)
            await self._open_transfers()
            await self.shares.start()
            await self.listener.bind()
            await self.session.connect()
            await self.session.login()
            self.listener.start_upnp()

        except Exception as exc:
            return exc

        return None

    async def _open_transfers(self) -> None:
        """Build the transfers, wire them and bring them up to date with the
        database, before anything can start a try

        The transfers wire their own parts, what is left here is what they
        share with the rest of the client. It runs after the database opened
        because the files of the partial downloads carry the id of this
        installation
        """
        storage = self._download_storage
        if storage is None:
            effective = self._holder.effective.select(lambda c: c.transfers.download)
            self._owned_storage = default = FileSystemDownloadStorage(effective, self.database.install_id)
            storage = default

        transfers = Transfers(
            self.transfer_store,
            self._bus.publish,
            self._clock,
            self.scope.child('transfers'),
            self._holder.effective.select(lambda c: c.transfers),
            self.users,
            self.pool,
            self.requests,
            UploadPorts(self.shares.service, self._upload_policy, self.connector, self.link, self.tickets),
            storage,
            self._destination_policy,
        )
        self.users.set_status_listener(transfers.controller.user_status_changed)
        self.connector.set_acceptor(PeerKind.FILE, transfers.controller.attempts.accept_file_connection)
        transfers.controller.set_finished_listener(self.shares.file_added)
        transfers.register_handlers(self.router)
        self.session.participants.append(transfers.controller)
        self.shares.set_change_listener(transfers.controller.shares_changed)
        # After the shares: the uploads that wait are checked against them
        self._holder.set_hooks([*self._hooks, transfers.controller])

        self.transfers = transfers
        self.opened_transfers = (transfers, self.database.store_id)
        await transfers.start()

    def _transfer_stats(self) -> TransferStats:
        if self.transfers is not None:
            return self.transfers.controller.stats()

        slots = self._holder.effective().transfers.upload_slots
        return TransferStats(0.0, 0.0, 0.0, slots, slots, 0)

    def _upload_load(self) -> UploadLoad:
        stats = self._transfer_stats()
        return UploadLoad(stats.free_upload_slots > 0, int(stats.average_upload_speed), stats.queued_uploads)

    # Stopping

    async def stop(self, reason: StateReason | None) -> None:
        """Stop the run, see :meth:`Client.stop`. The first reason counts"""
        if not self._shutdown.started:
            self._stop_reason = reason

        failure: Exception | None = None
        try:
            await self._shutdown.run()

        except Exception as exc:
            failure = exc

        # The callback that asked is what the delivery would wait for
        if not self._bus.delivering():
            await self._events_closed.run()

        if failure is not None:
            raise failure

    def fail(self, exc: BaseException | None) -> None:
        """A task that the client cannot do without failed"""
        logger.error("stopping the client because of an internal error", exc_info=exc)
        try:
            self._supervisor.spawn(self.stop(StateReason.INTERNAL_ERROR), name='stop')

        except ScopeClosedError:
            pass

    async def _close_everything(self) -> None:
        """Close the components, every one of them within its own time

        A component that is not done in time is not waited for any more, but
        it is not given up either: its step goes on, the client does not start
        again before it is done, and the client stops with ``STOP_INCOMPLETE``.
        What a step owns is closed by that step, never by the deadline
        """
        failures: list[Exception] = []

        self.session.stopping(self._stop_reason)
        try:
            # The start first, or it opens what the next steps are closing
            await self._step('the start', self._cancel_start, STARTUP_TIMEOUT, failures)
            # The tries first: a connection that is closed under a try counts
            # as a failure of it
            await self._step('the transfers', self._stop_transfers, TRANSFERS_TIMEOUT, failures)
            await self._step('the shares', self.shares.stop, SHARES_TIMEOUT, failures)
            await self._step('the searches', self.searches.stop, TASKS_TIMEOUT, failures)
            await self._step('the lists of shares', self.user_service.remote_lists.stop, TASKS_TIMEOUT, failures)
            # Nothing new comes in, then what is there is closed, then what runs
            await self._step('the listener', self.listener.close, LISTENER_TIMEOUT, failures)
            # Who waits for a peer hears that the client stops, and not that the
            # connection was lost
            self.requests.fail_peers(ClientStoppedError("the client stopped"))
            await self._step('the peer pool', self.pool.close, POOL_TIMEOUT, failures)
            await self._step('the distributed network', self.distributed.close, POOL_TIMEOUT, failures)
            # Nothing answers any more: whoever waits for a peer is told so now
            # and not when the request times out
            self.requests.fail_peers(ClientStoppedError("the client stopped"))
            await self._step('the server link', lambda: self.link.close(CloseReason.REQUESTED), LINK_TIMEOUT, failures)
            await self._step(
                'the tasks', lambda: self.scope.close(TASKS_TIMEOUT), TASKS_TIMEOUT + TASKS_MARGIN, failures
            )
            await self._step('the decoder', self.decoder.close, DECODER_TIMEOUT, failures)
            await self._step('the download storage', self._close_storage, FILES_TIMEOUT, failures)
            # Last: nothing that uses the database is running any more, or the
            # step waits for it, see _close_store
            await self._step('the database', self._close_store, STORE_TIMEOUT, failures)

            # A step that is not done keeps what it owns open
            unfinished = [name for name, step in self._steps.items() if not step.done]
            unfinished += [task.get_name() for task in self.scope.unfinished_owning]
            incomplete = bool(unfinished)
            if incomplete:
                logger.warning("the client stopped, but not everything is closed yet : %s", ', '.join(unfinished))
            self._holder.release()
            self.session.stopped(StateReason.STOP_INCOMPLETE if incomplete else self._stop_reason)

        finally:
            self._events_closed.start()

        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise ExceptionGroup("failed to stop the client", failures)

    async def _step(
        self,
        name: str,
        operation: Callable[[], Awaitable[object] | None],
        deadline: float,
        failures: list[Exception],
    ) -> None:
        """Run a step of the shutdown, and stop waiting for it after
        ``deadline`` seconds
        """

        async def run() -> None:
            try:
                result = operation()
                if inspect.isawaitable(result):
                    await result

            except Exception as exc:
                logger.debug("closing %s failed : %r", name, exc)
                failures.append(exc)

        step = Once(run, name=f'client/stop/{name}')
        self._steps[name] = step
        try:
            async with self._clock.timeout(deadline):
                await step.run()

        except TimeoutError:
            logger.warning("closing %s is not done after %s seconds, going on without waiting for it", name, deadline)

    async def _stop_transfers(self) -> None:
        if self.transfers is not None:
            await self.transfers.stop()

    async def _owning_tasks_ended(self) -> None:
        """Wait for the tasks that own a resource, which the deadline of the
        tasks does not end
        """
        owning = self.scope.unfinished_owning
        if owning:
            await asyncio.wait(owning)

    async def _close_storage(self) -> None:
        """Close the storage that the client made, once the tasks that own a
        file are done. A storage that was given is its owner's
        """
        await self._owning_tasks_ended()

        storage, self._owned_storage = self._owned_storage, None
        if storage is not None:
            await storage.close()

    async def _close_store(self) -> None:
        """Write what is queued and close the database

        A task that owns a resource may still be using the connection: this
        waits for it, and the deadline of the step only ends the waiting of
        the shutdown, not this. The database is closed also when what is
        queued cannot be written, then the step fails with that error: the
        changes are lost and the caller has to know
        """
        await self._owning_tasks_ended()
        # They are in the data directory, which is free for others after this
        await self._steps['the lists of shares'].run()

        failures: list[Exception] = []
        try:
            if self.database.is_open:
                await self.transfer_store.flush()

        except Exception as exc:
            logger.error("the transfer changes were not written, they are lost", exc_info=exc)
            failures.append(exc)

        try:
            await self.database.close()

        except Exception as exc:
            failures.append(exc)

        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise ExceptionGroup("failed to close the database", failures)

    async def _cancel_start(self) -> None:
        task = self._startup
        if task is None or task.done() or task is asyncio.current_task():
            return

        task.cancel()
        await asyncio.wait([task])

    async def _close_events(self) -> None:
        try:
            await self._observers.close()
            await self._bus.close(EVENT_DELIVERY_TIMEOUT)

        except Exception:
            logger.exception("closing the event delivery failed")


class Client:
    """Entry point of the library

    The client is started with :meth:`start` or ``async with``, and stopped
    with :meth:`stop` or by leaving the block. It can be started again after it
    stopped

    :param config: the configuration, change it with :meth:`update_config`
    :param destination_policy: decides where a download goes, in place of the
        layout of the settings. Hooks are code, so they are not in ``Config``
    :param upload_policy: decides who can have our files and who goes first,
        the default is :class:`.hooks.DefaultUploadPolicy`
    :param download_storage: where the bytes of downloads go, the default
        keeps files. The client does not close a storage that it was given
    :param attribute_extractor: reads the attributes of the shared audio files,
        the default is :func:`.hooks.mutagen_extractor`
    """

    _strict: ClassVar[bool] = False
    """Raise what is only logged otherwise, tests switch this on"""

    def __init__(
        self,
        config: Config,
        *,
        destination_policy: DestinationPolicy | None = None,
        upload_policy: UploadPolicy | None = None,
        download_storage: DownloadStorage | None = None,
        attribute_extractor: AttributeExtractor | None = None,
    ) -> None:
        self._destination_policy: DestinationPolicy | None = destination_policy
        self._download_storage: DownloadStorage | None = download_storage
        self._upload_policy: UploadPolicy = upload_policy or DefaultUploadPolicy()
        self._attribute_extractor: AttributeExtractor = attribute_extractor or mutagen_extractor
        self._clock: Clock = self._make_clock()
        self._bus: EventBus = EventBus(self._clock, strict=self._strict)
        self._events: Events = Events(self._bus)
        self._holder: ConfigHolder = ConfigHolder(config, self._bus.publish, strict=self._strict)
        self._observers: RawObservers = RawObservers()
        self._run: _ClientRun = self._new_run(None)
        access: RunAccess[_ClientRun] = RunAccess(lambda: self._run, self._is_running)
        self._access: RunAccess[_ClientRun] = access
        mutate = self._holder.mutate_config
        self._transfers_api: TransfersApi = TransfersApi(access)
        self._users_api: UsersApi = UsersApi(access, mutate, lambda: self._holder.current)
        self._search_api: SearchesApi = SearchesApi(access, mutate, lambda: self._holder.current)
        self._shares_api: SharesApi = SharesApi(access, mutate)
        self._session_api: SessionApi = SessionApi(access)
        self._raw_api: RawApi = RawApi(access, self._observers)
        self._chat_api: ChatApi = ChatApi(access)
        self._rooms_api: RoomsApi = RoomsApi(access, mutate, lambda: self._holder.current)
        self._interests_api: InterestsApi = InterestsApi(access, mutate)
        # Progress of transfers is merged in the queues that coalesce, and
        # nothing about a transfer overtakes another event about transfers
        self._bus.set_subject(TransferEvent, lambda event: 'transfers')
        self._bus.set_coalescing(TransfersProgressed, merge_progress)
        self._bus.set_subject(ShareEvent, lambda event: 'shares')
        self._bus.set_coalescing(ScanProgressed)

    def _make_clock(self) -> Clock:
        """The clock of every timer, tests replace it"""
        return SystemClock()

    def _new_run(self, opened: tuple[Transfers, str] | None) -> _ClientRun:
        return _ClientRun(
            self._bus,
            self._holder,
            self._clock,
            strict=self._strict,
            destination_policy=self._destination_policy,
            upload_policy=self._upload_policy,
            download_storage=self._download_storage,
            attribute_extractor=self._attribute_extractor,
            opened=opened,
            observers=self._observers,
        )

    # What the application can see

    @property
    def state(self) -> ClientState:
        """Where the client is, see ``ClientStateChanged``"""
        return self._run.state

    @property
    def config(self) -> Config:
        """The configuration as it is now"""
        return self._holder.current

    @property
    def events(self) -> Events:
        """Subscriptions to what happens, see :class:`.Events`"""
        return self._events

    @property
    def session(self) -> SessionApi:
        """Our own account, and what the server told about itself"""
        return self._session_api

    @property
    def transfers(self) -> TransfersApi:
        """Downloads, uploads and how busy they are"""
        return self._transfers_api

    @property
    def shares(self) -> SharesApi:
        """The shared directories and their scans"""
        return self._shares_api

    @property
    def search(self) -> SearchesApi:
        """Searching the files of others, and the wishlist"""
        return self._search_api

    @property
    def users(self) -> UsersApi:
        """Who is followed and what is known about them, friends and blocking"""
        return self._users_api

    @property
    def chat(self) -> ChatApi:
        """Private messages"""
        return self._chat_api

    @property
    def rooms(self) -> RoomsApi:
        """The rooms that exist and the ones that we joined"""
        return self._rooms_api

    @property
    def interests(self) -> InterestsApi:
        """What we like and what the server recommends"""
        return self._interests_api

    @property
    def raw(self) -> RawApi:
        """The messages of the protocol themselves, provisional"""
        return self._raw_api

    def _is_running(self) -> bool:
        return self.state not in (ClientState.STOPPED, ClientState.STOPPING)

    async def update_config(self, config: Config) -> None:
        """Replace the configuration

        The change is applied when this returns and ``ConfigChanged`` has been
        published. What can only take effect when the client starts again
        (the credentials and the listening ports) is applied then, the event
        says so with ``restart_required``. The library never writes the
        configuration anywhere, saving it is for the application to do when
        it receives ``ConfigChanged``

        :raise TypeError: ``config`` is not a :class:`.Config`
        :raise ShareError: the alias of a shared directory is in use by another
            one
        """
        await self._holder.update_config(config)

    # Lifecycle

    async def start(self) -> None:
        """Open the listening ports, connect to the server and log in

        When it fails, or this is cancelled, whatever was done is undone before
        it raises

        :raise ClientStoppedError: the client is stopping or was stopped
            meanwhile, or something of the previous run is still busy
        :raise RuntimeError: the client has been started already
        :raise AuthenticationError: the server refused the login
        :raise NotConnectedError: the server could not be reached, or closed
            the connection before it answered the login. The reason is the
            ``__cause__``
        :raise ListenError: the listening ports could not be opened
        :raise ShareError: the alias of a shared directory is the name that
            another one got before
        """
        if self.state is ClientState.STOPPING:
            raise ClientStoppedError("the client is stopping")
        if self.state is not ClientState.STOPPED or self._run.starting:
            raise RuntimeError("the client has been started already")

        if self._run.ended:
            self._run.require_finished()
            self._run = self._new_run(self._run.opened_transfers)
            self._users_api._replay_watches()  # the facade is part of the client

        await self._run.start()

    async def connect(self) -> None:
        """Connect to the server again after the client became
        ``DISCONNECTED``, with :meth:`login` as the next step

        :raise ClientStoppedError: the client is stopped or stopping
        :raise RuntimeError: the client is not ``DISCONNECTED``
        :raise NotConnectedError: the server could not be reached
        """
        run = self._access.current()
        with not_connected():
            await run.session.connect()

    async def login(self) -> None:
        """Log in on the connection that :meth:`connect` opened

        :raise ClientStoppedError: the client is stopped or stopping
        :raise RuntimeError: the client has not just connected
        :raise AuthenticationError: the server refused the login
        :raise NotConnectedError: the server closed the connection before it
            answered
        """
        run = self._access.current()
        with not_connected():
            await run.session.login()

    async def stop(self) -> None:
        """Close every connection and stop every task

        Callers that ask while the client is stopping wait for that stop, and
        a caller that is cancelled does not interrupt it. A component that
        fails to close does not keep the others from closing: the failure is
        raised when all of them are done

        This also waits for the event callbacks to receive what is queued,
        unless it is called from a callback: that one waits for the client
        to be closed, not for itself

        :raise ExceptionGroup: more than one component failed to close
        """
        await self._run.stop(StateReason.REQUESTED)

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()
