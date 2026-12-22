"""Starting, staying connected and stopping, against the mock server

Time is the test's: the delays between reconnect attempts pass with
``clock.advance()``, the sockets are real
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
import logging
from pathlib import Path
import random
import socket
import sys

import pytest
import pytest_asyncio

from aioslsk import Client, ClientState, Config, Credentials, StateReason, StrPath
from aioslsk._model.config import LimitsConfig, NetworkConfig, Reconnect
from aioslsk._model.errors import (
    AuthenticationError,
    ClientStoppedError,
    DataDirLockedError,
    NotConnectedError,
    StoreError,
    StoreVersionError,
)
from aioslsk._model.events import (
    AdminMessageReceived,
    ClientEvent,
    ClientStateChanged,
    ConfigChanged,
    Event,
    Kicked,
)
from aioslsk._transport.errors import ConnectionLost, ListenError
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk.client import LINK_TIMEOUT
from aioslsk.events import EventStream
from aioslsk.protocol.messages import AdminMessage
from tests.e2e.mock.server import MockServer
from tests.e2e.test_mock_server import free_port
from tests.waiting import eventually, let_the_loop_run

LOCALHOST = '127.0.0.1'
S = ClientState

RECONNECT = Reconnect(enabled=True, initial_delay=10, max_delay=100)
ENOUGH = 120
"""Seconds that are more than any delay between attempts, which varies by a fifth"""


class Recording:
    """A client and the events it published"""

    def __init__(self, client: Client) -> None:
        self.client = client
        self.events: list[Event] = []
        client.events.on(Event, self.events.append)

    @property
    def states(self) -> list[tuple[ClientState, StateReason | None]]:
        return [(e.current, e.reason) for e in self.events if isinstance(e, ClientStateChanged)]

    async def delivered(self) -> list[tuple[ClientState, StateReason | None]]:
        """The state changes, once what was published has been delivered"""
        await let_the_loop_run()
        return self.states

    async def forget(self) -> None:
        """Drop what was published so far, once it has been delivered"""
        await let_the_loop_run()
        self.events.clear()

    async def wait_for_state(self, state: ClientState) -> None:
        await eventually(lambda: self.client.state is state)
        await let_the_loop_run()

    async def wait_for_states(self, count: int) -> None:
        await eventually(lambda: len(self.states) >= count)


@pytest_asyncio.fixture
async def mock_server() -> AsyncIterator[tuple[MockServer, int]]:
    port = free_port()
    server = MockServer(hostname=LOCALHOST, ports={port})
    await server.connect(start_serving=True)
    yield server, port
    await server.disconnect()


@pytest.fixture
def make_client(mock_server: tuple[MockServer, int], clock: ManualClock) -> Callable[..., Recording]:
    started: list[Client] = []
    _, server_port = mock_server

    class ManualClient(Client):
        _strict = True

        def _make_clock(self) -> ManualClock:
            return clock

    class LenientClient(ManualClient):
        _strict = False

    def make(
        name: str = 'alice',
        *,
        port: int | None = None,
        strict: bool = True,
        data_dir: StrPath | None = None,
        **network: object,
    ) -> Recording:
        network.setdefault('listening_port', 0)
        network.setdefault('obfuscated_port', 0)
        network.setdefault('reconnect', RECONNECT)
        config = Config(
            Credentials(name, 'secret'),
            NetworkConfig(
                server_host=LOCALHOST,
                server_port=server_port if port is None else port,
                upnp=False,
                **network,  # type: ignore[arg-type]
            ),
            data_dir=data_dir,
        )
        recording = Recording((ManualClient if strict else LenientClient)(config))
        started.append(recording.client)
        return recording

    yield make


@pytest_asyncio.fixture(autouse=True)
async def stopped_clients(make_client: Callable[..., Recording]) -> AsyncIterator[None]:
    yield
    # make_client closes over the list, the clients are stopped by the tests or here
    for cell in make_client.__closure__ or ():
        try:
            contents = cell.cell_contents
        except ValueError:
            continue
        if isinstance(contents, list):
            for client in contents:
                try:
                    await client.stop()
                except Exception:
                    # The stop of a test that made one fail raises the same again
                    if not getattr(client, 'stop_failure_expected', False):
                        raise


async def advance_until_ready(recording: Recording, clock: ManualClock, deadline: float = 30) -> None:
    """Move the clock on until the client is ``READY``, for at most ``deadline``
    real seconds
    """
    loop = asyncio.get_running_loop()
    end = loop.time() + deadline
    while recording.client.state is not S.READY:
        assert loop.time() < end, "the client did not become READY"
        await clock.advance(ENOUGH)
        await let_the_loop_run()
    await let_the_loop_run()


async def drop(server: MockServer, name: str) -> None:
    """The server closes the connection of a user"""
    peer = server.find_peer_by_name(name)
    assert peer is not None
    await peer.disconnect()


class TestStart:
    async def test_the_states_on_the_way_up_and_down(self, make_client):
        alice = make_client()
        assert alice.client.state is S.STOPPED

        await alice.client.start()
        assert alice.client.state is S.READY
        await alice.client.stop()

        assert await alice.delivered() == [
            (S.CONNECTING, None),
            (S.LOGGING_IN, None),
            (S.READY, None),
            (S.STOPPING, StateReason.REQUESTED),
            (S.STOPPED, StateReason.REQUESTED),
        ]
        previous = [e.previous for e in alice.events if isinstance(e, ClientStateChanged)]
        assert previous == [S.STOPPED, S.CONNECTING, S.LOGGING_IN, S.READY, S.STOPPING]

    async def test_async_with_starts_and_stops(self, make_client):
        alice = make_client()

        async with alice.client:
            assert alice.client.state is S.READY

        assert alice.client.state is S.STOPPED

    async def test_the_server_knows_us_after_the_start(self, mock_server, make_client):
        server, _ = mock_server
        alice = make_client()

        await alice.client.start()

        assert server.find_peer_by_name('alice') is not None

    async def test_starting_twice_is_refused(self, make_client):
        alice = make_client()
        await alice.client.start()

        with pytest.raises(RuntimeError, match='started already'):
            await alice.client.start()

    async def test_two_starts_at_once_are_refused(self, make_client):
        alice = make_client()

        first = asyncio.ensure_future(alice.client.start())
        await asyncio.sleep(0)  # it is under way
        with pytest.raises(RuntimeError, match='started already'):
            await alice.client.start()
        await first

    async def test_stopping_twice_is_fine(self, make_client):
        alice = make_client()
        await alice.client.start()

        await alice.client.stop()
        await alice.client.stop()

        assert (await alice.delivered()).count((S.STOPPED, StateReason.REQUESTED)) == 1

    async def test_a_client_that_never_started_stops_without_events(self, make_client):
        alice = make_client()

        await alice.client.stop()

        assert alice.events == []
        assert alice.client.state is S.STOPPED

    async def test_the_client_starts_again_after_it_stopped(self, make_client):
        alice = make_client()
        await alice.client.start()
        await alice.client.stop()
        await alice.forget()

        await alice.client.start()
        assert alice.client.state is S.READY
        await alice.client.stop()

        assert [state for state, _ in await alice.delivered()] == [
            S.CONNECTING,
            S.LOGGING_IN,
            S.READY,
            S.STOPPING,
            S.STOPPED,
        ]

    async def test_subscriptions_survive_a_restart(self, make_client):
        alice = make_client()
        await alice.client.start()
        await alice.client.stop()

        received: list[Event] = []
        alice.client.events.on(ClientStateChanged, received.append)
        await alice.client.start()
        await alice.client.stop()
        await eventually(lambda: len(received) == 5)

        assert [e.current for e in received if isinstance(e, ClientStateChanged)] == [
            S.CONNECTING,
            S.LOGGING_IN,
            S.READY,
            S.STOPPING,
            S.STOPPED,
        ]


class TestStartFailing:
    """Whatever was done is undone before the error is raised"""

    async def test_a_refused_login_leaves_nothing_behind(self, mock_server, make_client):
        server, _ = mock_server
        make_client('bob').client  # the account exists with this password ...
        wrong = make_client('alice')
        await wrong.client.start()
        await wrong.client.stop()
        user = server.find_user_by_name('alice')
        assert user is not None
        user.password = 'another'
        again = make_client('alice')

        with pytest.raises(AuthenticationError) as raised:
            await again.client.start()

        assert raised.value.reason == 'INVALIDPASS'
        assert again.client.state is S.STOPPED
        assert await again.delivered() == [
            (S.CONNECTING, None),
            (S.LOGGING_IN, None),
            (S.STOPPING, None),
            (S.STOPPED, None),
        ]
        assert again.client._run.listener.ports == (0, 0)

    async def test_a_server_that_cannot_be_reached(self, make_client):
        alice = make_client(port=free_port())

        with pytest.raises(NotConnectedError):
            await alice.client.start()

        assert alice.client.state is S.STOPPED
        assert await alice.delivered() == [(S.CONNECTING, None), (S.STOPPING, None), (S.STOPPED, None)]
        assert alice.client._run.listener.ports == (0, 0)

    async def test_a_listening_port_that_is_taken(self, make_client):
        taken = free_port()
        # On the address and with the options of the listener: the systems differ in
        # what a wildcard bind next to a bind to one address is allowed to do
        holder = await asyncio.start_server(
            lambda r, w: None,
            '0.0.0.0',
            taken,
            family=socket.AF_INET,
            reuse_address=sys.platform != 'win32',
        )
        try:
            alice = make_client(listening_port=taken, obfuscated_port=None)

            with pytest.raises(ListenError):
                await alice.client.start()

            assert alice.client.state is S.STOPPED
            assert alice.events == []  # it never got as far as connecting
        finally:
            holder.close()
            await holder.wait_closed()

    async def test_a_start_that_is_cancelled_is_rolled_back(self, make_client):
        alice = make_client()
        starting = asyncio.ensure_future(alice.client.start())
        await eventually(lambda: alice.client.state is S.CONNECTING or alice.client.state is S.LOGGING_IN)

        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting

        assert alice.client.state is S.STOPPED
        assert alice.client._run.listener.ports == (0, 0)

    async def test_a_failed_start_can_be_tried_again(self, mock_server, make_client):
        _, server_port = mock_server
        alice = make_client(port=free_port())
        with pytest.raises(NotConnectedError):
            await alice.client.start()

        await alice.client.update_config(
            Config(
                alice.client.config.credentials,
                NetworkConfig(
                    server_host=LOCALHOST, server_port=server_port, listening_port=0, obfuscated_port=0, upnp=False
                ),
            )
        )
        await alice.client.start()

        assert alice.client.state is S.READY


class TestReconnect:
    async def test_the_client_connects_again_after_the_server_dropped_it(self, mock_server, make_client, clock):
        server, _ = mock_server
        alice = make_client()
        await alice.client.start()
        first_peer = server.find_peer_by_name('alice')
        await alice.forget()

        await drop(server, 'alice')
        await alice.wait_for_state(S.RECONNECTING)
        await clock.advance(ENOUGH)
        await alice.wait_for_state(S.READY)

        assert await alice.delivered() == [(S.RECONNECTING, None), (S.READY, None)]
        new_peer = server.find_peer_by_name('alice')
        assert new_peer is not None and new_peer is not first_peer

    async def test_the_client_keeps_trying_while_the_server_is_away(self, mock_server, make_client, clock):
        server, port = mock_server
        alice = make_client()
        await alice.client.start()

        listening = server.connections[port]
        listening.close()
        await drop(server, 'alice')
        await alice.wait_for_state(S.RECONNECTING)
        await clock.advance(ENOUGH)
        await let_the_loop_run()
        await clock.advance(ENOUGH)
        await let_the_loop_run()
        assert alice.client.state is S.RECONNECTING

        await server.connect(start_serving=True)
        # An attempt that was under way when the server came back can still fail,
        # a refused connection takes seconds to be reported on some systems, and
        # then the next one waits for the clock
        await advance_until_ready(alice, clock)

        assert [state for state, _ in await alice.delivered()][-2:] == [S.RECONNECTING, S.READY]

    async def test_without_reconnect_the_client_is_disconnected_but_keeps_running(
        self, mock_server, make_client, clock
    ):
        server, _ = mock_server
        alice = make_client(reconnect=Reconnect(enabled=False))
        await alice.client.start()
        ports = alice.client._run.listener.ports
        await alice.forget()

        await drop(server, 'alice')
        await alice.wait_for_state(S.DISCONNECTED)
        await clock.advance(10_000)

        assert await alice.delivered() == [(S.DISCONNECTED, StateReason.CONNECTION_LOST)]
        assert alice.client._run.listener.ports == ports  # still listening

    async def test_connect_and_login_lead_out_of_disconnected(self, mock_server, make_client):
        server, _ = mock_server
        alice = make_client(reconnect=Reconnect(enabled=False))
        await alice.client.start()
        await drop(server, 'alice')
        await alice.wait_for_state(S.DISCONNECTED)
        await alice.forget()

        await alice.client.connect()
        assert alice.client.state is S.CONNECTING
        await alice.client.login()

        assert await alice.delivered() == [(S.CONNECTING, None), (S.LOGGING_IN, None), (S.READY, None)]

    async def test_connect_to_a_server_that_is_gone_is_not_connected(self, mock_server, make_client):
        server, port = mock_server
        alice = make_client(reconnect=Reconnect(enabled=False))
        await alice.client.start()
        await drop(server, 'alice')
        await alice.wait_for_state(S.DISCONNECTED)
        server.connections[port].close()
        await server.disconnect()

        with pytest.raises(NotConnectedError) as raised:
            await alice.client.connect()

        assert isinstance(raised.value.__cause__, ConnectionLost)
        assert alice.client.state is S.DISCONNECTED

    async def test_a_peer_can_still_connect_while_disconnected(self, mock_server, make_client):
        from aioslsk._transport.types import PeerKind

        server, _ = mock_server
        alice = make_client(reconnect=Reconnect(enabled=False))
        await alice.client.start()
        await drop(server, 'alice')
        await alice.wait_for_state(S.DISCONNECTED)

        port = alice.client._run.listener.ports[0]
        reader, writer = await asyncio.open_connection(LOCALHOST, port)
        try:
            assert port != 0
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_the_credentials_it_started_with_are_used_to_log_in_again(self, mock_server, make_client, clock):
        server, _ = mock_server
        alice = make_client()
        await alice.client.start()
        config = alice.client.config
        await alice.client.update_config(Config(Credentials('alice', 'a password that is wrong'), config.network))

        await drop(server, 'alice')
        await alice.wait_for_state(S.RECONNECTING)
        await clock.advance(ENOUGH)
        await alice.wait_for_state(S.READY)

        assert alice.client.config.credentials.password == 'a password that is wrong'


class TestRefused:
    async def test_a_server_that_closes_before_the_login_reply_ends_the_start(self, make_client):
        accepted: list[int] = []

        async def refuse(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            accepted.append(1)
            await reader.read(1000)  # the login, closing with it unread resets the connection
            writer.close()

        port = free_port()
        refusing = await asyncio.start_server(refuse, LOCALHOST, port)
        try:
            alice = make_client(port=port)

            with pytest.raises(NotConnectedError) as raised:
                await alice.client.start()

            assert isinstance(raised.value.__cause__, ConnectionLost)
            assert raised.value.__cause__.reason is CloseReason.EOF
            assert alice.client.state is S.STOPPED
        finally:
            refusing.close()
            await refusing.wait_closed()

    async def test_a_server_that_refuses_after_a_reconnect_is_left_alone(self, mock_server, make_client, clock):
        server, port = mock_server
        alice = make_client()
        await alice.client.start()
        await alice.forget()
        accepted: list[int] = []

        async def refuse(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            accepted.append(1)
            await reader.read(1000)  # the login, closing with it unread resets the connection
            writer.close()

        # The mock server goes away and something that refuses us takes its place
        await drop(server, 'alice')
        server.connections[port].close()
        refusing = await asyncio.start_server(refuse, LOCALHOST, port)
        try:
            await alice.wait_for_state(S.RECONNECTING)
            await clock.advance(ENOUGH)
            await alice.wait_for_state(S.DISCONNECTED)
            await clock.advance(10_000)

            assert await alice.delivered() == [(S.RECONNECTING, None), (S.DISCONNECTED, StateReason.REFUSED)]
            assert len(accepted) == 1
        finally:
            refusing.close()
            await refusing.wait_closed()


class TestKicked:
    async def test_the_client_that_is_kicked_stays_disconnected(self, mock_server, make_client, clock):
        server, _ = mock_server
        first = make_client('alice')
        await first.client.start()
        await first.forget()

        second = make_client('alice')
        await second.client.start()
        await first.wait_for_state(S.DISCONNECTED)
        await clock.advance(10_000)

        await let_the_loop_run()
        assert first.events == [Kicked(), ClientStateChanged(S.READY, S.DISCONNECTED, StateReason.KICKED)]
        assert second.client.state is S.READY

    async def test_a_kicked_client_can_connect_again_when_the_application_says_so(self, mock_server, make_client):
        first = make_client('alice')
        await first.client.start()
        second = make_client('alice')
        await second.client.start()
        await first.wait_for_state(S.DISCONNECTED)

        await first.client.connect()
        await first.client.login()

        assert first.client.state is S.READY


class TestReconnectLoginRefused:
    async def test_a_password_that_changed_stops_the_trying(self, mock_server, make_client, clock):
        server, _ = mock_server
        alice = make_client()
        await alice.client.start()
        await alice.forget()
        user = server.find_user_by_name('alice')
        assert user is not None
        user.password = 'changed on the server'

        await drop(server, 'alice')
        await alice.wait_for_state(S.RECONNECTING)
        await clock.advance(ENOUGH)
        await alice.wait_for_state(S.DISCONNECTED)
        await clock.advance(10_000)

        assert await alice.delivered() == [(S.RECONNECTING, None), (S.DISCONNECTED, StateReason.AUTHENTICATION_FAILED)]


class TestMessagesFromTheServer:
    async def test_an_admin_message_is_published(self, mock_server, make_client):
        server, _ = mock_server
        alice = make_client()
        await alice.client.start()

        peer = server.find_peer_by_name('alice')
        assert peer is not None
        await peer.send_message(AdminMessage.Response(message='restarting in a minute'))
        await eventually(lambda: any(isinstance(e, AdminMessageReceived) for e in alice.events))

        assert AdminMessageReceived('restarting in a minute') in alice.events


class TestEvents:
    async def test_a_stream_of_client_events_ends_with_the_stop(self, make_client):
        alice = make_client()
        received: list[Event] = []

        async def read(stream: EventStream[ClientEvent]) -> None:
            async for event in stream:
                received.append(event)

        async with alice.client.events.stream(ClientEvent) as stream:
            reader = asyncio.ensure_future(read(stream))
            await alice.client.start()
            await alice.client.stop()
            await reader

        assert [e.current for e in received if isinstance(e, ClientStateChanged)][-2:] == [S.STOPPING, S.STOPPED]

    async def test_a_callback_receives_the_event_that_ends_the_client(self, make_client):
        alice = make_client()
        await alice.client.start()

        await alice.client.stop()

        assert (await alice.delivered())[-1] == (S.STOPPED, StateReason.REQUESTED)

    async def test_a_handler_sees_the_state_that_goes_with_the_event(self, make_client):
        alice = make_client()
        seen: list[tuple[ClientState, ClientState]] = []
        alice.client.events.on(ClientStateChanged, lambda event: seen.append((event.current, alice.client.state)))

        await alice.client.start()
        await alice.client.stop()

        # The state is at least as new as the event
        assert all(current is state or state in (S.STOPPING, S.STOPPED, S.READY) for current, state in seen)
        assert seen[0][1] in (S.CONNECTING, S.LOGGING_IN, S.READY)

    async def test_waiting_for_a_state(self, make_client):
        alice = make_client()

        waiting = asyncio.ensure_future(
            alice.client.events.wait_for(ClientStateChanged, where=lambda event: event.current is S.READY, timeout=30)
        )
        await let_the_loop_run()
        await alice.client.start()

        assert (await waiting).previous is S.LOGGING_IN


class TestConfig:
    async def test_a_change_is_published_and_applied(self, make_client):
        alice = make_client()
        await alice.client.start()
        previous = alice.client.config
        new = Config(
            previous.credentials,
            NetworkConfig(
                server_host=previous.network.server_host,
                server_port=previous.network.server_port,
                listening_port=previous.network.listening_port,
                obfuscated_port=previous.network.obfuscated_port,
                upnp=False,
                reconnect=previous.network.reconnect,
                limits=LimitsConfig(upload_kbps=50),
            ),
        )

        upload_before = alice.client._run.limits.upload
        await alice.client.update_config(new)
        await eventually(lambda: any(isinstance(e, ConfigChanged) for e in alice.events))

        assert alice.client.config is new
        assert ConfigChanged(new, previous, restart_required=False) in alice.events
        assert alice.client._run.limits.upload is upload_before  # set in place, not replaced

    async def test_a_change_of_the_listening_port_waits_for_a_restart(self, make_client):
        alice = make_client()
        await alice.client.start()
        ports = alice.client._run.listener.ports
        previous = alice.client.config
        new = Config(
            previous.credentials,
            NetworkConfig(
                server_host=previous.network.server_host,
                server_port=previous.network.server_port,
                listening_port=free_port(),
                obfuscated_port=0,
                upnp=False,
                reconnect=previous.network.reconnect,
            ),
        )

        await alice.client.update_config(new)
        await eventually(lambda: any(isinstance(e, ConfigChanged) for e in alice.events))

        event = next(e for e in alice.events if isinstance(e, ConfigChanged))
        assert event.restart_required
        assert alice.client.config.network.listening_port == new.network.listening_port
        assert alice.client._run.listener.ports == ports

        await alice.client.stop()
        await alice.client.start()
        assert alice.client._run.listener.ports[0] == new.network.listening_port

    async def test_two_helpers_changing_different_things_do_not_lose_one(self, make_client):
        import dataclasses

        alice = make_client()
        await alice.client.start()

        def limit(**kwargs: int):
            def transform(config: Config) -> Config:
                limits = dataclasses.replace(config.network.limits, **kwargs)
                return dataclasses.replace(config, network=dataclasses.replace(config.network, limits=limits))

            return transform

        await asyncio.gather(
            alice.client._holder.mutate_config(limit(upload_kbps=10)),
            alice.client._holder.mutate_config(limit(download_kbps=20)),
        )

        assert alice.client.config.network.limits == LimitsConfig(upload_kbps=10, download_kbps=20)
        await eventually(lambda: sum(isinstance(e, ConfigChanged) for e in alice.events) == 2)

    async def test_a_config_that_is_not_one_is_refused(self, make_client):
        alice = make_client()

        with pytest.raises(TypeError):
            await alice.client.update_config('server.slsknet.org')  # type: ignore[arg-type]


class TestStopping:
    async def test_connect_and_login_need_a_running_client(self, make_client):
        alice = make_client()

        with pytest.raises(ClientStoppedError):
            await alice.client.connect()
        with pytest.raises(ClientStoppedError):
            await alice.client.login()

    async def test_stopping_while_waiting_to_reconnect(self, mock_server, make_client, clock):
        server, _ = mock_server
        alice = make_client()
        await alice.client.start()
        await drop(server, 'alice')
        await alice.wait_for_state(S.RECONNECTING)

        await alice.client.stop()
        await clock.advance(10_000)

        assert alice.client.state is S.STOPPED
        assert server.find_peer_by_name('alice') is None

    async def test_a_task_that_owns_something_and_does_not_finish(self, make_client, clock):
        alice = make_client()
        await alice.client.start()
        release = asyncio.Event()
        stuck = asyncio.Event()

        async def hung() -> None:
            stuck.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass  # a thread that cannot be interrupted

        task = alice.client._run.scope.spawn(hung(), name='hung read', owning=True)
        await stuck.wait()

        stopping = asyncio.ensure_future(alice.client.stop())
        await let_the_loop_run()
        # The tasks get their time, then the database is waited for, which waits for them
        for _ in range(10):
            if stopping.done():
                break
            await clock.advance(5)
            await let_the_loop_run()
        await stopping

        assert (await alice.delivered())[-1] == (S.STOPPED, StateReason.STOP_INCOMPLETE)
        assert alice.client._run.database.is_open  # the task may still be using it
        with pytest.raises(ClientStoppedError, match='previous run'):
            await alice.client.start()

        release.set()
        await task
        await eventually(lambda: alice.client._run._steps['the database'].done)
        assert not alice.client._run.database.is_open
        await alice.forget()
        await alice.client.start()
        assert alice.client.state is S.READY

    async def test_a_task_that_is_not_owning_is_given_up(self, make_client, clock):
        alice = make_client()
        await alice.client.start()
        release = asyncio.Event()
        stuck = asyncio.Event()

        async def hung() -> None:
            stuck.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass

        task = alice.client._run.scope.spawn(hung(), name='a network wait')
        await stuck.wait()

        stopping = asyncio.ensure_future(alice.client.stop())
        await let_the_loop_run()
        await clock.advance(5)
        await stopping

        assert (await alice.delivered())[-1] == (S.STOPPED, StateReason.REQUESTED)
        release.set()
        await task


class TestInternalFailure:
    async def test_a_failure_the_library_cannot_recover_from_stops_the_client(self, make_client, caplog):
        alice = make_client()
        await alice.client.start()
        await alice.forget()

        with caplog.at_level(logging.ERROR):
            alice.client._run.fail(RuntimeError("a store thread died"))
            await alice.wait_for_state(S.STOPPED)
            await eventually(lambda: len(alice.states) == 2)

        assert await alice.delivered() == [
            (S.STOPPING, StateReason.INTERNAL_ERROR),
            (S.STOPPED, StateReason.INTERNAL_ERROR),
        ]
        assert 'a store thread died' in caplog.text

    async def test_a_bug_in_the_reconnect_task_stops_the_client(self, mock_server, make_client, clock, caplog):
        server, _ = mock_server
        alice = make_client(strict=False)
        await alice.client.start()
        await alice.forget()

        async def broken() -> None:
            raise RuntimeError("a bug")

        alice.client._run.link.connect = broken  # type: ignore[method-assign]
        with caplog.at_level(logging.ERROR):
            await drop(server, 'alice')
            await alice.wait_for_state(S.RECONNECTING)
            await clock.advance(ENOUGH)
            await alice.wait_for_state(S.STOPPED)

        assert await alice.delivered() == [
            (S.RECONNECTING, None),
            (S.STOPPING, StateReason.INTERNAL_ERROR),
            (S.STOPPED, StateReason.INTERNAL_ERROR),
        ]
        assert 'a bug' in caplog.text

    async def test_a_failure_while_stopping_is_joined_to_that_stop(self, make_client):
        alice = make_client()
        await alice.client.start()

        stopping = asyncio.ensure_future(alice.client.stop())
        alice.client._run.fail(RuntimeError("late"))
        await stopping
        await let_the_loop_run()

        assert (await alice.delivered())[-1] == (S.STOPPED, StateReason.REQUESTED)

    async def test_a_late_failure_of_a_run_that_ended_leaves_the_next_one_alone(self, make_client):
        alice = make_client()
        await alice.client.start()
        ended = alice.client._run
        await alice.client.stop()
        await alice.client.start()
        assert alice.client._run is not ended
        await alice.forget()

        ended.fail(RuntimeError("a thread of the past died"))
        await let_the_loop_run()

        assert alice.client.state is S.READY
        assert await alice.delivered() == []


async def silent_server(port: int) -> asyncio.Server:
    """A server that takes the login and never answers"""

    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(1000)
        await reader.read()  # until the client closes the connection
        writer.close()

    return await asyncio.start_server(silent, LOCALHOST, port)


class TestReconnectingManually:
    async def test_connecting_after_a_refused_login_that_followed_a_loss(self, mock_server, make_client):
        server, _ = mock_server
        alice = make_client(reconnect=Reconnect(enabled=False))
        await alice.client.start()
        await drop(server, 'alice')
        await alice.wait_for_state(S.DISCONNECTED)
        user = server.find_user_by_name('alice')
        user.password = 'changed'
        await alice.client.connect()
        with pytest.raises(AuthenticationError):
            await alice.client.login()

        user.password = 'secret'
        await alice.client.connect()
        await alice.client.login()

        assert alice.client.state is S.READY


class TestStopWhileStarting:
    async def test_the_start_ends_and_nothing_is_left_open(self, mock_server, make_client):
        server, _ = mock_server
        alice = make_client()
        gate = asyncio.Event()
        original = alice.client._run.session._open

        async def paused() -> None:
            await gate.wait()
            await original()

        alice.client._run.session._open = paused  # type: ignore[method-assign]
        starting = asyncio.ensure_future(alice.client.start())
        await eventually(lambda: alice.client.state is S.CONNECTING)

        await alice.client.stop()

        with pytest.raises(ClientStoppedError):
            await starting
        gate.set()
        await let_the_loop_run()
        assert alice.client.state is S.STOPPED
        assert not alice.client._run.link.connected
        assert server.find_peer_by_name('alice') is None
        assert alice.client._run.listener.ports == (0, 0)

    async def test_while_the_server_does_not_answer_the_login(self, make_client):
        port = free_port()
        quiet = await silent_server(port)
        try:
            alice = make_client(port=port)
            starting = asyncio.ensure_future(alice.client.start())
            await eventually(lambda: alice.client.state is S.LOGGING_IN)
            await let_the_loop_run()

            await alice.client.stop()

            with pytest.raises(ClientStoppedError):
                await starting
            assert alice.client.state is S.STOPPED
            assert not alice.client._run.link.connected
        finally:
            quiet.close()

    async def test_the_caller_that_is_cancelled_undoes_the_start(self, make_client):
        port = free_port()
        quiet = await silent_server(port)
        try:
            alice = make_client(port=port)
            starting = asyncio.ensure_future(alice.client.start())
            await eventually(lambda: alice.client.state is S.LOGGING_IN)
            await let_the_loop_run()

            starting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await starting

            assert alice.client.state is S.STOPPED
            assert not alice.client._run.link.connected
            assert alice.client._run.listener.ports == (0, 0)
        finally:
            quiet.close()

    async def test_a_cancelled_start_can_be_followed_by_another(self, mock_server, make_client):
        alice = make_client()
        gate = asyncio.Event()
        original = alice.client._run.session._open

        async def paused() -> None:
            await gate.wait()
            await original()

        alice.client._run.session._open = paused  # type: ignore[method-assign]
        starting = asyncio.ensure_future(alice.client.start())
        await eventually(lambda: alice.client.state is S.CONNECTING)
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting
        await eventually(lambda: alice.client.state is S.STOPPED)

        await alice.client.start()

        assert alice.client.state is S.READY


class TestCancellingManualSteps:
    async def disconnected(self, mock_server, make_client, port: int | None = None) -> Recording:
        server, _ = mock_server
        alice = make_client(reconnect=Reconnect(enabled=False))
        await alice.client.start()
        await drop(server, 'alice')
        await alice.wait_for_state(S.DISCONNECTED)
        return alice

    async def test_a_cancelled_login_closes_the_connection(self, mock_server, make_client):
        server, port = mock_server
        alice = await self.disconnected(mock_server, make_client)
        server.connections[port].close()
        quiet = await silent_server(port)
        try:
            await alice.client.connect()
            task = asyncio.ensure_future(alice.client.login())
            await eventually(lambda: alice.client.state is S.LOGGING_IN)
            await let_the_loop_run()

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert alice.client.state is S.DISCONNECTED
            assert not alice.client._run.link.connected
        finally:
            quiet.close()

    async def test_a_cancelled_connect_goes_back_to_disconnected(self, mock_server, make_client):
        alice = await self.disconnected(mock_server, make_client)
        gate = asyncio.Event()

        async def paused() -> None:
            await gate.wait()

        alice.client._run.link.connect = paused  # type: ignore[method-assign]
        task = asyncio.ensure_future(alice.client.connect())
        await eventually(lambda: alice.client.state is S.CONNECTING)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert alice.client.state is S.DISCONNECTED

    async def test_stopping_while_a_manual_login_waits(self, mock_server, make_client):
        server, port = mock_server
        alice = await self.disconnected(mock_server, make_client)
        server.connections[port].close()
        quiet = await silent_server(port)
        try:
            await alice.client.connect()
            task = asyncio.ensure_future(alice.client.login())
            await eventually(lambda: alice.client.state is S.LOGGING_IN)
            await let_the_loop_run()

            await alice.client.stop()

            with pytest.raises((NotConnectedError, ClientStoppedError)):
                await task
            assert alice.client.state is S.STOPPED
        finally:
            quiet.close()


class TestRestartingTooSoon:
    async def test_the_start_waits_for_the_event_delivery_of_the_last_stop(self, make_client):
        alice = make_client()
        await alice.client.start()
        gate = asyncio.Event()
        original = alice.client._bus.close

        async def slow(timeout: float) -> None:
            await gate.wait()
            await original(timeout)

        alice.client._bus.close = slow  # type: ignore[method-assign]
        stopping = asyncio.ensure_future(alice.client.stop())
        await eventually(lambda: alice.client.state is S.STOPPED)

        with pytest.raises(ClientStoppedError):
            await alice.client.start()

        gate.set()
        await stopping
        await alice.client.start()
        assert alice.client.state is S.READY


class TestStoppingFromACallback:
    async def test_the_callback_awaits_the_stop_without_waiting_for_itself(self, make_client):
        alice = make_client()
        finished = asyncio.Event()

        async def on_state(event: ClientStateChanged) -> None:
            if event.current is S.READY:
                await alice.client.stop()
                finished.set()

        alice.client.events.on(ClientStateChanged, on_state)
        await alice.client.start()

        # Real seconds: the callback does not wait for the delivery deadline
        await asyncio.wait_for(finished.wait(), 5)
        assert alice.client.state is S.STOPPED

    async def test_the_client_can_start_again_when_the_callback_returned(self, make_client):
        alice = make_client()
        finished = asyncio.Event()
        stops: list[int] = []

        async def on_state(event: ClientStateChanged) -> None:
            if event.current is S.READY and not stops:
                stops.append(1)
                await alice.client.stop()
                finished.set()

        alice.client.events.on(ClientStateChanged, on_state)
        await alice.client.start()
        await asyncio.wait_for(finished.wait(), 5)
        await eventually(lambda: alice.client._run._events_closed.done)

        await alice.client.start()

        assert alice.client.state is S.READY

    async def test_the_events_of_the_stop_reach_the_callback_that_asked(self, make_client):
        alice = make_client()
        seen: list[ClientState] = []

        async def on_state(event: ClientStateChanged) -> None:
            seen.append(event.current)
            if event.current is S.READY:
                await alice.client.stop()

        alice.client.events.on(ClientStateChanged, on_state)
        await alice.client.start()

        await eventually(lambda: S.STOPPED in seen)
        assert seen[-2:] == [S.STOPPING, S.STOPPED]

    async def test_a_caller_outside_waits_for_the_delivery(self, make_client):
        alice = make_client()
        await alice.client.start()
        delivered = asyncio.Event()

        async def slow(event: ClientStateChanged) -> None:
            if event.current is S.STOPPED:
                await asyncio.sleep(0.05)
                delivered.set()

        alice.client.events.on(ClientStateChanged, slow)

        await alice.client.stop()

        assert delivered.is_set()


class TestStopDeadlines:
    async def test_a_step_that_does_not_end_does_not_hold_up_the_others(self, make_client, clock, caplog):
        alice = make_client()
        await alice.client.start()
        link = alice.client._run.link
        original = link.close
        gate = asyncio.Event()

        async def stuck(reason: CloseReason = CloseReason.REQUESTED) -> None:
            await gate.wait()
            await original(reason)

        link.close = stuck  # type: ignore[method-assign]
        stopping = asyncio.ensure_future(alice.client.stop())
        await let_the_loop_run()

        await clock.advance(LINK_TIMEOUT + 1)
        await stopping

        assert alice.client.state is S.STOPPED
        assert alice.client._run.decoder._closed  # the steps after it ran
        assert (S.STOPPED, StateReason.STOP_INCOMPLETE) in await alice.delivered()
        assert any('the server link' in record.getMessage() for record in caplog.records)

        gate.set()
        await eventually(lambda: alice.client._run._steps['the server link'].done)

    async def test_the_client_does_not_start_before_the_step_is_done(self, make_client, clock):
        alice = make_client()
        await alice.client.start()
        link = alice.client._run.link
        original = link.close
        gate = asyncio.Event()

        async def stuck(reason: CloseReason = CloseReason.REQUESTED) -> None:
            await gate.wait()
            await original(reason)

        link.close = stuck  # type: ignore[method-assign]
        stopping = asyncio.ensure_future(alice.client.stop())
        await let_the_loop_run()
        await clock.advance(LINK_TIMEOUT + 1)
        await stopping

        with pytest.raises(ClientStoppedError, match='the server link'):
            await alice.client.start()

        gate.set()
        await eventually(lambda: alice.client._run._steps['the server link'].done)
        await alice.client.start()
        assert alice.client.state is S.READY

    async def test_a_failure_of_one_step_does_not_keep_the_others_from_closing(self, make_client):
        alice = make_client()
        await alice.client.start()

        async def failing() -> None:
            raise OSError("broken")

        alice.client._run.pool.close = failing  # type: ignore[method-assign]
        alice.client.stop_failure_expected = True  # type: ignore[attr-defined]

        with pytest.raises(OSError, match='broken'):
            await alice.client.stop()

        assert alice.client.state is S.STOPPED
        assert alice.client._run.decoder._closed
        assert not alice.client._run.link.connected


class TestOverlappingOperations:
    """Random sequences of operations that overlap, from fixed seeds

    Whatever happens, a stop must end in ``STOPPED`` with nothing left open,
    and the operations must end with an error that the API documents. The
    fixtures check that no task, socket or file is left over
    """

    ALLOWED = (
        RuntimeError,
        ClientStoppedError,
        NotConnectedError,
        AuthenticationError,
        ListenError,
        asyncio.CancelledError,
    )
    SEEDS = range(40)
    STEPS = 14

    @pytest.mark.parametrize('seed', SEEDS)
    async def test_sequences(self, seed: int, mock_server, make_client, clock):
        server, _ = mock_server
        rng = random.Random(seed)
        alice = make_client()
        client = alice.client
        running: list[asyncio.Task[None]] = []
        starting: list[asyncio.Task[None]] = []

        def launch(operation: Callable[[], Awaitable[None]], *, is_start: bool = False) -> None:
            task = asyncio.ensure_future(operation())
            running.append(task)
            if is_start:
                starting.append(task)

        async def drop_connection() -> None:
            peer = server.find_peer_by_name('alice')
            if peer is not None:
                await peer.disconnect()

        async def advance() -> None:
            await clock.advance(rng.choice([1, 15, 150]))

        operations: list[tuple[str, Callable[[], Awaitable[None]]]] = [
            ('start', client.start),
            ('stop', client.stop),
            ('connect', client.connect),
            ('login', client.login),
            ('drop', drop_connection),
            ('advance', advance),
            ('update', lambda: client.update_config(client.config)),
        ]

        log: list[str] = []
        for _ in range(self.STEPS):
            name, operation = rng.choice(operations + [('cancel', lambda: asyncio.sleep(0))])
            log.append(name)
            if name == 'cancel':
                if starting:
                    rng.choice(starting).cancel()
            elif name == 'start':
                launch(operation, is_start=True)
            else:
                launch(operation)
            for _ in range(rng.randint(0, 3)):
                await let_the_loop_run()
            assert isinstance(client.state, ClientState), log

        for _ in range(3):
            await clock.advance(ENOUGH)
        await asyncio.wait_for(client.stop(), 30)

        _, pending = await asyncio.wait(running, timeout=10) if running else (set(), set())
        for task in pending:
            task.cancel()
        assert not pending, f"seed {seed}: operations did not end {log}"

        for task in running:
            if not task.cancelled() and task.exception() is not None:
                assert isinstance(task.exception(), self.ALLOWED), f"seed {seed}: {task.exception()!r} {log}"

        await eventually(lambda: client._run._events_closed.done)
        assert client.state is S.STOPPED, f"seed {seed}: {log}"
        assert not client._run.link.connected, f"seed {seed}: {log}"
        assert client._run.listener.ports == (0, 0), f"seed {seed}: {log}"


class TestDataDirectory:
    async def test_the_database_is_made_in_the_data_directory(self, make_client, tmp_path: Path):
        alice = make_client(data_dir=tmp_path / 'data')

        await alice.client.start()

        assert (tmp_path / 'data' / 'aioslsk.db').is_file()
        assert alice.client._run.database.path.parent == tmp_path / 'data'

    async def test_a_second_client_cannot_use_the_directory(self, make_client, tmp_path: Path):
        alice, bob = make_client(data_dir=tmp_path), make_client('bob', data_dir=tmp_path)
        await alice.client.start()

        with pytest.raises(DataDirLockedError) as raised:
            await bob.client.start()

        assert raised.value.path == tmp_path
        assert bob.client.state is S.STOPPED
        assert alice.client.state is S.READY

    async def test_the_directory_is_free_again_after_the_client_stopped(self, make_client, tmp_path: Path):
        alice = make_client(data_dir=tmp_path)
        await alice.client.start()
        await alice.client.stop()

        bob = make_client('bob', data_dir=tmp_path)
        await bob.client.start()

        assert bob.client.state is S.READY

    async def test_the_same_database_after_a_restart(self, make_client, tmp_path: Path):
        alice = make_client(data_dir=tmp_path)
        await alice.client.start()
        store_id = alice.client._run.database.store_id
        await alice.client.stop()

        await alice.client.start()

        assert alice.client._run.database.store_id == store_id

    async def test_without_a_directory_the_database_is_temporary(self, make_client):
        alice = make_client()
        await alice.client.start()
        path = alice.client._run.database.path
        assert path.is_file()

        await alice.client.stop()

        assert not path.exists()
        assert not path.parent.exists()

    async def test_two_clients_without_a_directory_do_not_share(self, make_client):
        alice, bob = make_client(), make_client('bob')

        await alice.client.start()
        await bob.client.start()

        assert alice.client._run.database.path != bob.client._run.database.path

    async def test_a_failed_start_leaves_no_database_open(self, make_client, tmp_path: Path):
        alice = make_client(data_dir=tmp_path, port=free_port())  # nothing listens there

        with pytest.raises(NotConnectedError):
            await alice.client.start()

        assert alice.client.state is S.STOPPED
        assert not alice.client._run.database.is_open
        bob = make_client('bob', data_dir=tmp_path)
        await bob.client.start()

    async def test_changing_the_directory_needs_a_restart(self, make_client, tmp_path: Path):
        alice = make_client(data_dir=tmp_path / 'a')
        await alice.client.start()
        await alice.forget()
        config = alice.client.config

        await alice.client.update_config(replace(config, data_dir=tmp_path / 'b'))
        await let_the_loop_run()

        (changed,) = [e for e in alice.events if isinstance(e, ConfigChanged)]
        assert changed.restart_required
        assert alice.client._run.database.path.parent == tmp_path / 'a'


class TestStoreFailures:
    async def test_the_database_is_closed_when_what_is_queued_cannot_be_written(self, make_client, tmp_path: Path):
        """Regression: a failed flush left the workers running, lock held"""
        alice = make_client(data_dir=tmp_path)
        await alice.client.start()

        async def failing() -> None:
            raise StoreError("the database failed: disk I/O error")

        alice.client._run.transfer_store.flush = failing  # type: ignore[method-assign]
        alice.client.stop_failure_expected = True  # type: ignore[attr-defined]

        with pytest.raises(StoreError, match='disk I/O'):
            await alice.client.stop()

        database = alice.client._run.database
        assert not database.is_open
        assert all(
            worker is None or not worker._thread.is_alive()  # type: ignore[union-attr]
            for worker in (database._writer, database._search, database._listing)
        )
        assert (await alice.delivered())[-1] == (S.STOPPED, StateReason.REQUESTED)
        bob = make_client('bob', data_dir=tmp_path)
        await bob.client.start()  # the lock is free
        assert bob.client.state is S.READY

    async def test_a_failure_to_flush_and_to_close_are_both_reported(self, make_client, tmp_path: Path):
        alice = make_client(data_dir=tmp_path)
        await alice.client.start()

        async def failing_flush() -> None:
            raise StoreError("flush")

        async def failing_close() -> None:
            raise StoreError("close")

        alice.client._run.transfer_store.flush = failing_flush  # type: ignore[method-assign]
        original_close = alice.client._run.database.close

        async def close() -> None:
            await original_close()
            await failing_close()

        alice.client._run.database.close = close  # type: ignore[method-assign]
        alice.client.stop_failure_expected = True  # type: ignore[attr-defined]

        with pytest.raises(ExceptionGroup) as raised:
            await alice.client.stop()

        assert sorted(str(e) for e in raised.value.exceptions) == ['close', 'flush']

    async def test_a_database_of_a_newer_version_is_refused_at_start(self, make_client, tmp_path: Path):
        import sqlite3

        alice = make_client(data_dir=tmp_path)
        await alice.client.start()
        await alice.client.stop()
        connection = sqlite3.connect(tmp_path / 'aioslsk.db')
        connection.execute("PRAGMA user_version = 999")
        connection.close()

        with pytest.raises(StoreVersionError) as raised:
            await alice.client.start()

        assert raised.value.found == 999
        assert alice.client.state is S.STOPPED
        bob = make_client('bob', data_dir=tmp_path)
        with pytest.raises(StoreVersionError):
            await bob.client.start()
