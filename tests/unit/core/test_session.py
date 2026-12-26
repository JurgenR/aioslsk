"""The session: states, logging in, and what happens when the server goes"""

import asyncio
from collections.abc import Callable
import logging

import pytest

from aioslsk._core.session import Session, SessionInfo
from aioslsk._model.config import Credentials, Reconnect
from aioslsk._model.enums import ClientState, StateReason, UserStatus
from aioslsk._model.errors import AuthenticationError, ClientStoppedError
from aioslsk._model.events import AdminMessageReceived, ClientStateChanged, Event, Kicked, PrivilegesChanged
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._transport.server_link import LoginResult
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from tests.unit.transport.helpers import FakeConnection
from tests.waiting import eventually, let_the_loop_run

CREDENTIALS = Credentials('alice', 'secret')
S = ClientState


class FakeLink:
    """A server link whose steps are scripted by the test"""

    def __init__(self) -> None:
        self.on_closed: Callable[[CloseReason], None] | None = None
        self.calls: list[str] = []
        self.sent: list[object] = []
        self.connect_errors: list[Exception] = []
        self.login_errors: list[Exception] = []
        self.reading = False
        self.connected = False

    async def connect(self) -> None:
        self.calls.append('connect')
        await asyncio.sleep(0)
        if self.connect_errors:
            raise self.connect_errors.pop(0)
        self.connected = True

    async def login(self, credentials: Credentials) -> LoginResult:
        self.calls.append('login')
        await asyncio.sleep(0)
        if self.login_errors:
            self.connected = False
            raise self.login_errors.pop(0)
        return LoginResult(greeting='hello', ip='1.2.3.4', privileged=True)

    def send_nowait(self, *messages: object) -> None:
        if not self.connected:
            raise ConnectionLost(CloseReason.UNKNOWN, "not connected")
        self.sent.extend(messages)

    def start_reading(self) -> None:
        self.calls.append('start_reading')
        self.reading = True

    async def close(self, reason: CloseReason = CloseReason.REQUESTED) -> None:
        self.calls.append(f'close {reason.name}')
        self.connected = False

    def drop(self, reason: CloseReason = CloseReason.EOF) -> None:
        """The server ends the connection while we are reading it"""
        self.connected = False
        self.reading = False
        assert self.on_closed is not None
        self.on_closed(reason)


class FakeListener:
    ports = (60000, 60001)


class Participant:
    def __init__(self, name: str, log: list[str], session: Session | None = None) -> None:
        self.name = name
        self.log = log
        self.session = session
        self.state_at_end: list[ClientState] = []
        self.infos: list[SessionInfo] = []

    def session_started(self, info: SessionInfo) -> None:
        self.infos.append(info)
        self.log.append(f'{self.name} started')

    def session_ended(self) -> None:
        self.log.append(f'{self.name} ended')
        if self.session is not None:
            self.state_at_end.append(self.session.state)


class Setup:
    def __init__(self, scope: TaskScope, clock: ManualClock) -> None:
        self.clock = clock
        self.link = FakeLink()
        self.events: list[Event] = []
        self.reconnect = Reconnect(enabled=True, initial_delay=10, max_delay=100)
        self.failures: list[BaseException | None] = []
        self.session = Session(
            self.link,  # type: ignore[arg-type]
            FakeListener(),  # type: ignore[arg-type]
            ConfigView.fixed(CREDENTIALS),
            ConfigView(lambda: self.reconnect),
            self.events.append,
            scope,
            clock,
            on_failure=self.failures.append,
            jitter=lambda: 0.0,
        )
        self.link.on_closed = self.session.on_server_closed
        self.router = Router(RequestRegistry(strict=True), strict=True)
        self.session.register_handlers(self.router)

    @property
    def states(self) -> list[tuple[ClientState, StateReason | None]]:
        return [(e.current, e.reason) for e in self.events if isinstance(e, ClientStateChanged)]

    async def start(self) -> None:
        await self.session.connect()
        await self.session.login()

    async def dispatch(self, message: object) -> None:
        await self.router.dispatch(message, FakeConnection())  # type: ignore[arg-type]

    async def wait_for_state(self, state: ClientState) -> None:
        await eventually(lambda: self.session.state is state)

    async def disconnected(self, reason: CloseReason = CloseReason.EOF) -> None:
        """Start, then lose the connection with reconnecting turned off"""
        self.reconnect = Reconnect(enabled=False)
        await self.start()
        self.link.drop(reason)
        assert self.session.state is ClientState.DISCONNECTED
        self.reconnect = Reconnect(enabled=True, initial_delay=10, max_delay=100)
        self.events.clear()


@pytest.fixture
def setup(scope: TaskScope, clock: ManualClock) -> Setup:
    return Setup(scope, clock)


class TestStarting:
    async def test_the_states_on_the_way_to_ready(self, setup: Setup):
        await setup.start()

        assert setup.session.state is S.READY
        assert setup.states == [(S.CONNECTING, None), (S.LOGGING_IN, None), (S.READY, None)]
        previous = [e.previous for e in setup.events if isinstance(e, ClientStateChanged)]
        assert previous == [S.STOPPED, S.CONNECTING, S.LOGGING_IN]

    async def test_the_listening_port_and_status_go_out_right_after_the_login(self, setup: Setup):
        await setup.start()

        port, status, privileges = setup.link.sent
        assert isinstance(port, m.SetListenPort.Request)
        assert (port.port, port.obfuscated_port_amount, port.obfuscated_port) == (60000, 1, 60001)
        assert isinstance(status, m.SetStatus.Request)
        assert status.status == 2
        assert isinstance(privileges, m.CheckPrivileges.Request)

    async def test_reading_starts_before_the_participants_run(self, setup: Setup):
        log: list[str] = []
        setup.session.participants.append(Participant('users', log))
        original = setup.link.start_reading
        setup.link.start_reading = lambda: (log.append('reading'), original())[1]  # type: ignore[method-assign]

        await setup.start()

        assert log == ['reading', 'users started']

    async def test_participants_start_in_order_and_know_the_login(self, setup: Setup):
        log: list[str] = []
        participants = [Participant(name, log) for name in ('users', 'shares', 'rooms')]
        setup.session.participants.extend(participants)

        await setup.start()

        assert log == ['users started', 'shares started', 'rooms started']
        assert participants[0].infos == [SessionInfo('alice', 'hello', '1.2.3.4', True)]

    async def test_ready_is_reached_after_the_participants(self, setup: Setup):
        seen: list[ClientState] = []

        class Watching:
            def session_started(self, info: SessionInfo) -> None:
                seen.append(setup.session.state)

            def session_ended(self) -> None:
                pass

        setup.session.participants.append(Watching())
        await setup.start()

        assert seen == [S.LOGGING_IN]

    async def test_a_failing_participant_does_not_stop_the_others(self, setup: Setup, caplog):
        log: list[str] = []

        class Failing:
            def session_started(self, info: SessionInfo) -> None:
                raise RuntimeError("participant")

            def session_ended(self) -> None:
                pass

        setup.session.participants.extend([Failing(), Participant('after', log)])
        with pytest.raises(RuntimeError, match='participant'):  # strict scope
            await setup.start()

        # the others started, and end with the session that was given up
        assert log == ['after started', 'after ended']

    async def test_a_login_that_fails_with_the_connection_ends_the_start(self, setup: Setup):
        setup.link.login_errors.append(AuthenticationError('INVALIDPASS'))

        with pytest.raises(AuthenticationError):
            await setup.start()

        # Stopping the client is up to the caller
        assert setup.states == [(S.CONNECTING, None), (S.LOGGING_IN, None)]

    async def test_a_connection_that_cannot_be_made_ends_the_start(self, setup: Setup):
        setup.link.connect_errors.append(ConnectionLost(CloseReason.CONNECT_FAILED))

        with pytest.raises(ConnectionLost):
            await setup.start()

        assert setup.states == [(S.CONNECTING, None)]

    async def test_a_link_that_dies_right_after_the_login_is_closed(self, setup: Setup):
        original = setup.link.login

        async def login(credentials: Credentials) -> LoginResult:
            result = await original(credentials)
            setup.link.connected = False
            return result

        setup.link.login = login  # type: ignore[method-assign]

        with pytest.raises(ConnectionLost):
            await setup.start()

        assert 'close UNKNOWN' in setup.link.calls


class TestSteps:
    async def test_connect_needs_a_stopped_or_disconnected_client(self, setup: Setup):
        await setup.start()

        with pytest.raises(RuntimeError, match='READY'):
            await setup.session.connect()

    async def test_login_needs_a_connection(self, setup: Setup):
        with pytest.raises(RuntimeError, match='connect first'):
            await setup.session.login()

    async def test_a_stopping_client_cannot_connect(self, setup: Setup):
        await setup.start()
        setup.session.stopping(StateReason.REQUESTED)

        with pytest.raises(ClientStoppedError):
            await setup.session.connect()

    async def test_connect_and_login_are_separate_steps_out_of_disconnected(self, setup: Setup):
        await setup.disconnected()

        await setup.session.connect()
        assert setup.session.state is S.CONNECTING
        assert setup.link.calls[-1] == 'connect'
        await setup.session.login()

        assert setup.session.state is S.READY
        assert setup.states == [(S.CONNECTING, None), (S.LOGGING_IN, None), (S.READY, None)]

    async def test_a_failed_connect_out_of_disconnected_is_disconnected_again(self, setup: Setup):
        await setup.disconnected()
        setup.link.connect_errors.append(ConnectionLost(CloseReason.CONNECT_FAILED))

        with pytest.raises(ConnectionLost):
            await setup.session.connect()

        assert setup.states == [(S.CONNECTING, None), (S.DISCONNECTED, StateReason.CONNECTION_LOST)]

    async def test_a_refused_login_out_of_disconnected_says_why(self, setup: Setup):
        await setup.disconnected()
        setup.link.login_errors.append(AuthenticationError('INVALIDPASS'))
        await setup.session.connect()

        with pytest.raises(AuthenticationError):
            await setup.session.login()

        assert setup.states[-1] == (S.DISCONNECTED, StateReason.AUTHENTICATION_FAILED)

    async def test_a_banned_address_out_of_disconnected_says_why(self, setup: Setup):
        await setup.disconnected()
        setup.link.login_errors.append(ConnectionLost(CloseReason.EOF))
        await setup.session.connect()

        with pytest.raises(ConnectionLost):
            await setup.session.login()

        assert setup.states[-1] == (S.DISCONNECTED, StateReason.REFUSED)


class TestWhenTheServerGoes:
    async def test_the_session_reconnects_by_default(self, setup: Setup, clock: ManualClock):
        await setup.start()
        setup.events.clear()

        setup.link.drop()

        assert setup.session.state is S.RECONNECTING
        assert setup.states == [(S.RECONNECTING, None)]

        await clock.advance(10)
        await setup.wait_for_state(S.READY)
        assert setup.link.calls.count('connect') == 2
        assert setup.states == [(S.RECONNECTING, None), (S.READY, None)]

    async def test_the_state_stays_reconnecting_while_trying(self, setup: Setup, clock: ManualClock):
        await setup.start()
        setup.events.clear()
        setup.link.connect_errors.extend([ConnectionLost(CloseReason.CONNECT_FAILED)] * 2)

        setup.link.drop()
        await clock.advance(10)
        await clock.advance(20)
        await setup.wait_for_state(S.RECONNECTING)
        await clock.advance(40)
        await setup.wait_for_state(S.READY)

        assert setup.states == [(S.RECONNECTING, None), (S.READY, None)]

    async def test_the_delay_doubles_up_to_the_maximum_and_starts_over_after_a_login(
        self, setup: Setup, clock: ManualClock
    ):
        await setup.start()
        setup.link.connect_errors.extend([ConnectionLost(CloseReason.CONNECT_FAILED)] * 6)
        setup.link.drop()

        attempts: list[float] = []
        for expected in (10, 20, 40, 80, 100, 100):
            before = setup.link.calls.count('connect')
            await clock.advance(expected - 1)
            assert setup.link.calls.count('connect') == before, f"attempted before {expected} s"
            await clock.advance(1)
            await eventually(lambda: setup.link.calls.count('connect') == before + 1)
            attempts.append(expected)

        await clock.advance(100)
        await setup.wait_for_state(S.READY)

        # The next loss starts at the initial delay again
        before = setup.link.calls.count('connect')
        setup.link.drop()
        await clock.advance(10)
        await eventually(lambda: setup.link.calls.count('connect') == before + 1)
        await setup.wait_for_state(S.READY)

    async def test_the_delay_varies_by_a_fifth_either_way(self, scope: TaskScope, clock: ManualClock):
        setup = Setup(scope, clock)
        await setup.start()
        setup.session._jitter = lambda: -1.0
        setup.link.drop()

        await clock.advance(7.9)
        assert setup.link.calls.count('connect') == 1
        await clock.advance(0.1)
        await setup.wait_for_state(S.READY)

    async def test_the_delay_is_never_longer_than_the_maximum(self, scope: TaskScope, clock: ManualClock):
        setup = Setup(scope, clock)
        setup.reconnect = Reconnect(enabled=True, initial_delay=55, max_delay=60)
        await setup.start()
        setup.session._jitter = lambda: 1.0  # 20% longer would be 66 s
        setup.link.drop()

        await clock.advance(59.9)
        assert setup.link.calls.count('connect') == 1
        await clock.advance(0.1)
        await setup.wait_for_state(S.READY)

    async def test_the_participants_end_in_reverse_after_the_state_changed(self, setup: Setup):
        log: list[str] = []
        participants = [Participant(name, log, setup.session) for name in ('users', 'shares', 'rooms')]
        setup.session.participants.extend(participants)
        await setup.start()
        log.clear()

        setup.link.drop()

        assert log == ['rooms ended', 'shares ended', 'users ended']
        assert all(p.state_at_end == [S.RECONNECTING] for p in participants)

    async def test_the_participants_start_again_after_a_reconnect(self, setup: Setup, clock: ManualClock):
        log: list[str] = []
        setup.session.participants.extend([Participant('users', log), Participant('rooms', log)])
        await setup.start()
        log.clear()

        setup.link.drop()
        await clock.advance(10)
        await setup.wait_for_state(S.READY)

        assert log == ['rooms ended', 'users ended', 'users started', 'rooms started']

    async def test_without_reconnect_the_client_is_disconnected(self, setup: Setup, clock: ManualClock):
        setup.reconnect = Reconnect(enabled=False)
        await setup.start()
        setup.events.clear()

        setup.link.drop()
        await clock.advance(1000)

        assert setup.states == [(S.DISCONNECTED, StateReason.CONNECTION_LOST)]
        assert setup.link.calls.count('connect') == 1

    async def test_turning_reconnect_off_while_waiting_ends_the_waiting(self, setup: Setup, clock: ManualClock):
        await setup.start()
        setup.link.drop()
        await clock.advance(5)

        setup.reconnect = Reconnect(enabled=False)
        await clock.advance(5)
        await setup.wait_for_state(S.DISCONNECTED)

        assert setup.states[-1] == (S.DISCONNECTED, StateReason.CONNECTION_LOST)
        assert setup.link.calls.count('connect') == 1

    async def test_the_delay_is_read_when_it_is_used(self, setup: Setup, clock: ManualClock):
        await setup.start()
        setup.link.connect_errors.append(ConnectionLost(CloseReason.CONNECT_FAILED))
        setup.link.drop()
        await clock.advance(10)
        await eventually(lambda: setup.link.calls.count('connect') == 2)
        await let_the_loop_run()  # the attempt failed and the next wait started

        setup.reconnect = Reconnect(enabled=True, initial_delay=1, max_delay=3)
        await clock.advance(20)
        await setup.wait_for_state(S.READY)

    async def test_a_login_that_is_refused_after_the_server_came_back_stops_the_trying(
        self, setup: Setup, clock: ManualClock
    ):
        await setup.start()
        setup.events.clear()
        setup.link.login_errors.append(AuthenticationError('INVALIDPASS'))

        setup.link.drop()
        await clock.advance(10)
        await setup.wait_for_state(S.DISCONNECTED)
        await clock.advance(1000)

        assert setup.states == [(S.RECONNECTING, None), (S.DISCONNECTED, StateReason.AUTHENTICATION_FAILED)]
        assert setup.link.calls.count('connect') == 2

    async def test_a_server_that_closes_before_the_login_reply_is_not_tried_again(
        self, setup: Setup, clock: ManualClock
    ):
        await setup.start()
        setup.events.clear()
        setup.link.login_errors.append(ConnectionLost(CloseReason.EOF))

        setup.link.drop()
        await clock.advance(10)
        await setup.wait_for_state(S.DISCONNECTED)
        await clock.advance(1000)

        assert setup.states == [(S.RECONNECTING, None), (S.DISCONNECTED, StateReason.REFUSED)]
        assert setup.link.calls.count('connect') == 2

    async def test_a_login_that_times_out_is_tried_again(self, setup: Setup, clock: ManualClock):
        await setup.start()
        setup.link.login_errors.append(ConnectionLost(CloseReason.TIMEOUT))

        setup.link.drop()
        await clock.advance(10)
        await clock.advance(20)
        await setup.wait_for_state(S.READY)

        assert setup.link.calls.count('connect') == 3

    async def test_a_failure_of_the_reconnect_task_is_reported(self, clock: ManualClock):
        setup = Setup(TaskScope('lenient', strict=False, clock=clock), clock)
        await setup.start()
        setup.link.connect_errors.append(RuntimeError("a bug"))  # type: ignore[arg-type]

        setup.link.drop()
        await clock.advance(10)
        await eventually(lambda: setup.failures)

        assert isinstance(setup.failures[0], RuntimeError)
        await setup.session._scope.close(1)


class TestKicked:
    async def test_after_a_kick_the_client_is_disconnected_and_stays_so(self, setup: Setup, clock: ManualClock):
        await setup.start()
        setup.events.clear()

        await setup.dispatch(m.Kicked.Response())
        setup.link.drop()
        await clock.advance(10_000)

        assert setup.events == [Kicked(), ClientStateChanged(S.READY, S.DISCONNECTED, StateReason.KICKED)]
        assert setup.link.calls.count('connect') == 1

    async def test_a_kick_does_not_count_for_the_next_session(self, setup: Setup, clock: ManualClock):
        await setup.start()
        await setup.dispatch(m.Kicked.Response())
        setup.link.drop()
        assert setup.session.state is S.DISCONNECTED

        await setup.session.connect()
        await setup.session.login()
        setup.link.drop()

        assert setup.session.state is S.RECONNECTING
        await clock.advance(10)
        await setup.wait_for_state(S.READY)

    async def test_the_participants_end_after_a_kick(self, setup: Setup):
        log: list[str] = []
        setup.session.participants.append(Participant('users', log, setup.session))
        await setup.start()

        await setup.dispatch(m.Kicked.Response())
        setup.link.drop()

        assert log == ['users started', 'users ended']


class TestStopping:
    async def test_stopping_while_waiting_to_reconnect_ends_the_waiting(self, setup: Setup, clock: ManualClock):
        await setup.start()
        setup.link.drop()
        await clock.advance(5)

        setup.session.stopping(StateReason.REQUESTED)
        await let_the_loop_run()
        await clock.advance(1000)

        assert setup.session.state is S.STOPPING
        assert setup.link.calls.count('connect') == 1

    async def test_the_close_of_a_stopping_client_is_not_a_loss(self, setup: Setup):
        await setup.start()
        setup.events.clear()

        setup.session.stopping(StateReason.REQUESTED)
        setup.link.drop(CloseReason.REQUESTED)
        setup.session.stopped(StateReason.REQUESTED)

        assert setup.states == [(S.STOPPING, StateReason.REQUESTED), (S.STOPPED, StateReason.REQUESTED)]

    async def test_the_participants_end_when_the_client_stops(self, setup: Setup):
        log: list[str] = []
        setup.session.participants.extend([Participant('users', log), Participant('rooms', log)])
        await setup.start()
        log.clear()

        setup.session.stopping(None)
        setup.session.stopping(None)

        assert log == ['rooms ended', 'users ended']

    async def test_a_session_that_never_started_has_nothing_to_end(self, setup: Setup):
        log: list[str] = []
        setup.session.participants.append(Participant('users', log))

        setup.session.stopping(None)
        setup.session.stopped(None)

        assert log == []
        assert setup.events == []


class TestLog:
    async def test_only_what_does_not_solve_itself_is_a_warning(
        self, setup: Setup, clock: ManualClock, caplog: pytest.LogCaptureFixture
    ):
        caplog.set_level(logging.INFO, logger='aioslsk')
        await setup.start()
        setup.link.drop()
        await clock.advance(10)
        await setup.wait_for_state(S.READY)
        assert {record.levelno for record in caplog.records} == {logging.INFO}
        said = [record.getMessage() for record in caplog.records]
        assert said.count("client state changed to ready") == 2
        assert "client state changed to reconnecting" in said

        await setup.dispatch(m.Kicked.Response())
        setup.link.drop()

        assert caplog.records[-1].levelno == logging.WARNING
        assert caplog.records[-1].getMessage() == "client state changed to disconnected : kicked"


class TestMessages:
    async def test_the_admin_message_is_published(self, setup: Setup):
        await setup.dispatch(m.AdminMessage.Response(message='the server restarts at noon'))

        assert setup.events == [AdminMessageReceived('the server restarts at noon')]

    async def test_a_kick_is_published_as_it_arrives(self, setup: Setup):
        await setup.start()
        setup.events.clear()

        await setup.dispatch(m.Kicked.Response())

        assert setup.events == [Kicked()]
        assert setup.session.state is S.READY


class TestStatus:
    async def test_it_is_told_once_and_again_after_a_reconnect(self, setup: Setup, clock: ManualClock):
        told: list[UserStatus] = []
        setup.session.set_status_listener(told.append)
        await setup.start()
        setup.link.sent.clear()

        setup.session.set_status(UserStatus.AWAY)
        setup.session.set_status(UserStatus.AWAY)

        assert setup.link.sent == [m.SetStatus.Request(1)]
        assert told == [UserStatus.AWAY]

        setup.link.drop()
        setup.link.sent.clear()
        await clock.advance(10)
        await setup.wait_for_state(S.READY)
        assert m.SetStatus.Request(1) in setup.link.sent

    async def test_without_a_session_it_waits_for_the_login(self, setup: Setup):
        told: list[UserStatus] = []
        setup.session.set_status_listener(told.append)
        infos = Participant('users', [])
        setup.session.participants.append(infos)
        await setup.session.connect()

        setup.session.set_status(UserStatus.AWAY)

        assert (setup.link.sent, told) == ([], [])
        await setup.session.login()
        assert setup.link.sent[1] == m.SetStatus.Request(1)
        assert infos.infos[0].status is UserStatus.AWAY

    async def test_it_ends_with_the_client(self, setup: Setup):
        await setup.start()
        setup.session.set_status(UserStatus.AWAY)

        setup.session.stopping(None)
        setup.session.stopped(None)

        assert setup.session.status is UserStatus.ONLINE

    async def test_offline_is_refused(self, setup: Setup):
        with pytest.raises(ValueError, match='ONLINE or AWAY'):
            setup.session.set_status(UserStatus.OFFLINE)


class TestPrivileges:
    def changes(self, setup: Setup) -> list[tuple[int, int | None]]:
        found = [event for event in setup.events if isinstance(event, PrivilegesChanged)]
        setup.events.clear()
        return [
            (round(e.time_left.total_seconds()), None if e.previous is None else round(e.previous.total_seconds()))
            for e in found
        ]

    async def answer(self, setup: Setup, seconds: int) -> list[tuple[int, int | None]]:
        await setup.dispatch(m.CheckPrivileges.Response(seconds))
        return self.changes(setup)

    async def test_the_first_answer_is_published_and_time_that_passes_is_not(self, setup: Setup, clock: ManualClock):
        await setup.start()

        assert await self.answer(setup, 10_000) == [(10_000, None)]
        await clock.advance(1_000)
        assert await self.answer(setup, 9_000) == []
        assert await self.answer(setup, 8_945) == []

    async def test_what_changes_them_is(self, setup: Setup, clock: ManualClock):
        await setup.start()
        assert await self.answer(setup, 0) == [(0, None)]

        assert await self.answer(setup, 0) == []
        assert await self.answer(setup, 30) == [(30, 0)]
        assert await self.answer(setup, 86_400) == [(86_400, 30)]
        await clock.advance(400)
        assert await self.answer(setup, 40_000) == [(40_000, 86_000)]
        assert await self.answer(setup, 0) == [(0, 40_000)]

    async def test_the_end_of_them_is_not_a_change_when_it_was_expected(self, setup: Setup, clock: ManualClock):
        await setup.start()
        await self.answer(setup, 100)
        await clock.advance(500)

        assert await self.answer(setup, 0) == []

    async def test_every_session_starts_over(self, setup: Setup, clock: ManualClock):
        await setup.start()
        await self.answer(setup, 100)
        setup.link.drop()
        await clock.advance(10)
        await setup.wait_for_state(S.READY)
        setup.events.clear()

        assert await self.answer(setup, 90) == [(90, None)]


class TestPassword:
    async def test_the_answer_is_told_whoever_waits_for_it(self, setup: Setup):
        told: list[str] = []
        setup.session.set_password_listener(told.append)
        await setup.start()

        await setup.dispatch(m.NewPassword.Response('new'))

        assert told == ['new']

    async def test_an_empty_one_is_refused(self, setup: Setup):
        with pytest.raises(ValueError, match='empty'):
            await setup.session.change_password('')
