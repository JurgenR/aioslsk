"""The session with the server: state, login, reconnecting

The session owns the :class:`.ClientState`. It connects and logs in, tells the
services that take part in the session (see :class:`SessionParticipant`), and
decides what happens when the connection to the server ends:

* the application asked for it: nothing, the client is stopping
* the server said :class:`Kicked` first: the same account logged in
  elsewhere and connecting again would kick that login in turn, so the client
  stays ``DISCONNECTED``
* the server closed the connection before it answered the login: it refuses
  us, for example an address that is banned, and connecting again would
  extend a ban. ``DISCONNECTED``
* logging in again was refused: ``DISCONNECTED``
* anything else: ``RECONNECTING`` with a growing delay, or ``DISCONNECTED`` when
  reconnecting is turned off
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
import logging
import random
from typing import Protocol

from .._model.config import Credentials, Reconnect
from .._model.enums import ClientState, StateReason, UserStatus
from .._model.errors import AuthenticationError, ClientStoppedError
from .._model.events import AdminMessageReceived, ClientStateChanged, Event, Kicked, PrivilegesChanged
from .._transport.connection import MessageConnection
from .._transport.errors import ConnectionLost
from .._transport.listener import Listener
from .._transport.router import Router
from .._transport.server_link import ServerLink
from .._transport.types import CloseReason
from .._util.backoff import BACKOFF_JITTER, backoff
from .._util.clock import Clock, SystemClock
from .._util.config_view import ConfigView
from .._util.log import FieldLogger
from .._util.tasks import TaskScope
from ..protocol import messages as m
from .ask import ask, send_if_connected

__all__ = [
    'Session',
    'SessionInfo',
    'SessionParticipant',
]

logger = FieldLogger(__name__)

PRIVILEGES_MARGIN = timedelta(minutes=1)
"""How far the time that is left of our privileges can be from what we expect
without anything having changed
"""


@dataclass(frozen=True, slots=True)
class SessionInfo:
    """What the server told us when we logged in"""

    username: str
    greeting: str
    ip: str
    status: UserStatus = UserStatus.ONLINE
    """The status that we told the server"""


class SessionParticipant(Protocol):
    """A service that has state tied to the session with the server

    Both methods are synchronous: they send without waiting and start tasks
    for what takes longer, so they cannot hold up the session
    """

    def session_started(self, info: SessionInfo) -> None:
        """The login succeeded and the server is being read"""

    def session_ended(self) -> None:
        """The session is over, reset what depended on it"""


class Session:
    """Owns the client state, the login and the reconnect policy

    :param on_failure: called when the session's own task fails in a way it
        cannot recover from
    :param jitter: returns a number between -1 and 1 that varies the delay
        between reconnect attempts, tests make it a constant
    """

    def __init__(
        self,
        link: ServerLink,
        listener: Listener,
        credentials: ConfigView[Credentials],
        reconnect: ConfigView[Reconnect],
        publish: Callable[[Event], None],
        scope: TaskScope,
        clock: Clock | None = None,
        on_failure: Callable[[BaseException | None], None] | None = None,
        jitter: Callable[[], float] | None = None,
    ) -> None:
        self.participants: list[SessionParticipant] = []
        """Called in this order when a session starts, reversed when it ends"""
        self._link: ServerLink = link
        self._listener: Listener = listener
        self._credentials: ConfigView[Credentials] = credentials
        self._reconnect: ConfigView[Reconnect] = reconnect
        self._publish: Callable[[Event], None] = publish
        self._scope: TaskScope = scope
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._on_failure: Callable[[BaseException | None], None] | None = on_failure
        self._jitter: Callable[[], float] = jitter if jitter is not None else lambda: random.uniform(-1, 1)
        self._state: ClientState = ClientState.STOPPED
        self._origin: ClientState = ClientState.STOPPED
        """The state before the application asked to connect"""
        self._kicked: bool = False
        self._participating: bool = False
        self._reconnecting: asyncio.Task[None] | None = None
        self._username: str | None = None
        self._status: UserStatus = UserStatus.ONLINE
        self._privileges: tuple[timedelta, float] | None = None
        """What was left of our privileges in the last answer, and when it came"""
        self._on_status: Callable[[UserStatus], None] | None = None
        self._on_password: Callable[[str], None] | None = None
        self._on_privileged: Callable[[bool], None] | None = None
        self._password_turn: asyncio.Lock = asyncio.Lock()

    @property
    def state(self) -> ClientState:
        return self._state

    @property
    def username(self) -> str | None:
        """Who we are logged in as, ``None`` while there is no session"""
        return self._username

    @property
    def status(self) -> UserStatus:
        """What we tell the server about ourselves, until the client stops"""
        return self._status

    def set_status_listener(self, listener: Callable[[UserStatus], None]) -> None:
        """Call ``listener(status)`` when our own status changes during a
        session. The listener does not raise
        """
        self._on_status = listener

    def set_privileges_listener(self, listener: Callable[[bool], None]) -> None:
        """Call ``listener(privileged)`` when the server told whether we have
        privileges, also when that is what we knew. The listener does not raise
        """
        self._on_privileged = listener

    def set_password_listener(self, listener: Callable[[str], None]) -> None:
        """Call ``listener(password)`` when the server changed our password. It
        is called before who asked for it gets the answer
        """
        self._on_password = listener

    def register_handlers(self, router: Router) -> None:
        router.register(m.Kicked.Response, self._on_kicked, owner='session')
        router.register(m.AdminMessage.Response, self._on_admin_message, owner='session')
        router.register(m.CheckPrivileges.Response, self._on_privileges, owner='session')
        router.register(m.NewPassword.Response, self._on_new_password, owner='session')

    # Public steps

    async def connect(self) -> None:
        """Open the connection to the server

        Allowed when the client is ``STOPPED`` and being started and when it
        is ``DISCONNECTED``. The state becomes ``CONNECTING``

        :raise ClientStoppedError: the client is stopping
        :raise RuntimeError: there is a session already, or one is coming
        :raise ConnectionLost: the server could not be reached. From
            ``DISCONNECTED`` the state goes back to it
        """
        self._require_idle()
        self._origin = self._state
        self._set_state(ClientState.CONNECTING)
        try:
            await self._open()
        except ConnectionLost as exc:
            self._fell_back(exc)
            raise
        except BaseException:
            await self._abandon()
            raise

    async def login(self) -> SessionInfo:
        """Log in on the connection that :meth:`connect` opened and make the
        session ready

        :raise RuntimeError: the client has not just connected
        :raise AuthenticationError: the server refused the login
        :raise ConnectionLost: the server closed the connection, which is how
            it refuses an address that is banned
        """
        if self._state is not ClientState.CONNECTING:
            raise RuntimeError(f"cannot log in while the client is {self._state.name}, connect first")

        self._set_state(ClientState.LOGGING_IN)
        try:
            return await self._log_in()
        except (AuthenticationError, ConnectionLost) as exc:
            self._fell_back(exc)
            raise
        except BaseException:
            await self._abandon()
            raise

    # Our own account

    def set_status(self, status: UserStatus) -> None:
        """Tell the server that we are online or away, now when there is a
        session and after every login

        :raise ValueError: ``status`` is ``OFFLINE``
        """
        if status not in (UserStatus.ONLINE, UserStatus.AWAY):
            raise ValueError(f"our status can be ONLINE or AWAY, got {status}")
        if status is self._status:
            return

        self._status = status
        if self._state is not ClientState.READY:
            return

        send_if_connected(self._link, m.SetStatus.Request(status.value), what="user status")
        if self._on_status is not None:
            self._on_status(status)

    async def change_password(self, password: str) -> None:
        """Change the password of the account and wait for the server to say
        that it did. One at a time: the server only repeats the password, so
        the answers to two that are the same cannot be told apart

        :raise ValueError: ``password`` is empty
        :raise RequestTimeoutError: the server did not confirm it
        :raise NotConnectedError: there is no connection to the server, or it
            was lost before the answer
        """
        if not password:
            raise ValueError("the password is empty")

        async with self._password_turn:
            await ask(self._link, m.NewPassword.Response, m.NewPassword.Request(password), key=password)

    async def check_privileges(self) -> timedelta:
        """Ask how much is left of our privileges

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost before the answer
        """
        reply = await ask(self._link, m.CheckPrivileges.Response, m.CheckPrivileges.Request(), share=True)
        return timedelta(seconds=reply.time_left)

    # Stopping

    def stopping(self, reason: StateReason | None) -> None:
        """The client is shutting down: no reconnecting, no session"""
        if self._state is ClientState.STOPPED:
            return

        reconnecting, self._reconnecting = self._reconnecting, None
        if reconnecting is not None and reconnecting is not asyncio.current_task():
            reconnecting.cancel()

        self._set_state(ClientState.STOPPING, reason)
        self._end_participation()

    def stopped(self, reason: StateReason | None) -> None:
        """Everything is closed"""
        self._status = UserStatus.ONLINE
        self._set_state(ClientState.STOPPED, reason)

    # Reacting to the server

    def on_server_closed(self, reason: CloseReason) -> None:
        """The connection to the server ended, the close handler of the link"""
        if self._state is not ClientState.READY:
            return

        logger.info("connection to the server closed : %s", reason.value, extra={'reason': reason.name.lower()})
        kicked, self._kicked = self._kicked, False
        if kicked:
            self._lose(ClientState.DISCONNECTED, StateReason.KICKED)
        elif self._reconnect().enabled:
            self._lose(ClientState.RECONNECTING, None)
            self._reconnecting = self._scope.spawn(self._reconnect_task(), name='reconnect')
        else:
            self._lose(ClientState.DISCONNECTED, StateReason.CONNECTION_LOST)

    def _on_kicked(self, message: m.Kicked.Response, connection: MessageConnection) -> None:
        self._kicked = True
        self._publish(Kicked())

    def _on_admin_message(self, message: m.AdminMessage.Response, connection: MessageConnection) -> None:
        self._publish(AdminMessageReceived(message.message))

    def _on_new_password(self, message: m.NewPassword.Response, connection: MessageConnection) -> None:
        if self._on_password is not None:
            self._on_password(message.password)

    def _on_privileges(self, message: m.CheckPrivileges.Response, connection: MessageConnection) -> None:
        time_left = timedelta(seconds=message.time_left)
        now = self._clock.monotonic()
        previous: timedelta | None = None
        if self._privileges is not None:
            before, asked = self._privileges
            previous = max(before - timedelta(seconds=round(now - asked)), timedelta())

        self._privileges = time_left, now
        if self._on_privileged is not None:
            self._on_privileged(bool(time_left))

        if previous is None or bool(previous) is not bool(time_left) or abs(time_left - previous) > PRIVILEGES_MARGIN:
            self._publish(PrivilegesChanged(time_left, previous))

    # Steps shared by the first connection and the later ones

    async def _open(self) -> None:
        await self._link.connect()
        await self._refuse_when_stopped()

    async def _refuse_when_stopped(self) -> None:
        """A step that was in progress when the client stopped must not
        leave a connection behind or move the state away from the stop
        """
        if self._state in (ClientState.STOPPING, ClientState.STOPPED):
            await self._link.close(CloseReason.REQUESTED)
            raise ClientStoppedError("the client was stopped")

    async def _abandon(self) -> None:
        """A step ended in a way it cannot continue from, by cancellation or
        a failure that is not about the connection: close the connection and
        go back to where the step started
        """
        await self._link.close(CloseReason.REQUESTED)
        self._end_participation()
        self._fell_back(None)

    async def _log_in(self) -> SessionInfo:
        credentials = self._credentials()
        result = await self._link.login(credentials)
        await self._refuse_when_stopped()
        info = SessionInfo(credentials.username, result.greeting, result.ip, self._status)

        try:
            # Before anything that makes a peer connect to us
            port, obfuscated_port = self._listener.ports
            self._link.send_nowait(
                m.SetListenPort.Request(
                    port, obfuscated_port_amount=1 if obfuscated_port else 0, obfuscated_port=obfuscated_port
                ),
                m.SetStatus.Request(self._status.value),
                m.CheckPrivileges.Request(),
            )
        except ConnectionLost as exc:
            await self._link.close(exc.reason)
            raise

        # Reading starts before the participants run, so that whatever they
        # send can be answered. Nothing below waits
        self._link.start_reading()
        self._kicked = False
        logger.info("logged in as %s", info.username)
        self._begin_participation(info)
        self._set_state(ClientState.READY)
        return info

    def _begin_participation(self, info: SessionInfo) -> None:
        self._participating = True
        self._username = info.username
        self._privileges = None
        failures: list[Exception] = []
        for participant in self.participants:
            try:
                participant.session_started(info)
            except Exception as exc:
                logger.exception("%r failed to start its session", participant)
                failures.append(exc)

        if failures and self._scope.strict:
            raise failures[0]

    def _end_participation(self) -> None:
        if not self._participating:
            return

        self._participating = False
        self._username = None
        for participant in reversed(self.participants):
            try:
                participant.session_ended()
            except Exception:
                logger.exception("%r failed to end its session", participant)

    def _lose(self, state: ClientState, reason: StateReason | None) -> None:
        """The session is over, the state changes before the services reset
        so a handler of what they publish sees the new state
        """
        self._set_state(state, reason)
        self._end_participation()

    def _fell_back(self, exc: Exception | None) -> None:
        """A step the application asked for failed

        When the client was disconnected it is disconnected again, with the
        reason. When it was being started it is up to the caller to stop it.
        Nothing changes when the client has been stopped meanwhile
        """
        if self._origin is not ClientState.DISCONNECTED:
            return
        if self._state not in (ClientState.CONNECTING, ClientState.LOGGING_IN):
            return

        self._set_state(ClientState.DISCONNECTED, None if exc is None else _reason_of(exc))

    # Reconnecting

    async def _reconnect_task(self) -> None:
        """The reconnect loop ends when it is done, which is not a failure, so
        it reports its own
        """
        try:
            await self._keep_trying()
        except Exception as exc:
            logger.exception("unrecoverable error while reconnecting")
            if self._on_failure is not None:
                self._on_failure(exc)
            raise

    async def _keep_trying(self) -> None:
        attempt = 0
        while True:
            delay = self._delay(self._reconnect(), attempt)
            attempt += 1
            logger.debug("reconnecting in %.1f seconds (attempt %d)", delay, attempt)
            await self._clock.sleep(delay)
            if self._state is not ClientState.RECONNECTING:
                return
            if not self._reconnect().enabled:
                self._lose(ClientState.DISCONNECTED, StateReason.CONNECTION_LOST)
                return

            try:
                await self._open()
                await self._log_in()
            except ClientStoppedError:
                return
            except AuthenticationError:
                self._lose(ClientState.DISCONNECTED, StateReason.AUTHENTICATION_FAILED)
                return
            except ConnectionLost as exc:
                if exc.reason is CloseReason.EOF:
                    self._lose(ClientState.DISCONNECTED, StateReason.REFUSED)
                    return
                logger.info("reconnect attempt %d failed : %s", attempt, exc)
            else:
                self._reconnecting = None
                return

    def _delay(self, config: Reconnect, attempt: int) -> float:
        return backoff(config.initial_delay, config.max_delay, attempt, BACKOFF_JITTER * self._jitter())

    # State

    def _require_idle(self) -> None:
        if self._state is ClientState.STOPPING:
            raise ClientStoppedError("the client is stopping")
        if self._state not in (ClientState.STOPPED, ClientState.DISCONNECTED):
            raise RuntimeError(f"the client is {self._state.name}, there is a session already")

    def _set_state(self, state: ClientState, reason: StateReason | None = None) -> None:
        previous = self._state
        if state is previous:
            return

        self._state = state
        # Nothing brings the client back from there but the application
        level = logging.WARNING if state is ClientState.DISCONNECTED else logging.INFO
        if reason is None:
            logger.log(level, "client state changed to %s", state.value)

        else:
            logger.log(level, "client state changed to %s : %s", state.value, reason.value)

        self._publish(ClientStateChanged(previous, state, reason))


def _reason_of(exc: Exception) -> StateReason:
    if isinstance(exc, AuthenticationError):
        return StateReason.AUTHENTICATION_FAILED
    if isinstance(exc, ConnectionLost) and exc.reason is CloseReason.EOF:
        return StateReason.REFUSED
    return StateReason.CONNECTION_LOST
