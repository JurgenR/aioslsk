"""A registry with a tracker that talks to a recording link"""

from __future__ import annotations

from aioslsk._core.session import SessionInfo
from aioslsk._core.users.registry import UserRegistry
from aioslsk._core.users.tracker import Tracker
from aioslsk._model.config import UsersConfig
from aioslsk._model.events import Event
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from tests.unit.core.wire import Link
from tests.unit.transport.helpers import FakeConnection

INFO = SessionInfo('me', 'hello', '127.0.0.1', None)


class Harness:
    """The registry of the users with everything around it"""

    def __init__(self, scope: TaskScope, clock: ManualClock, users: UsersConfig | None = None) -> None:
        self.config: UsersConfig = users if users is not None else UsersConfig()
        self.requests = RequestRegistry(clock, strict=True)
        self.link = Link(self.requests, scope)
        self.router = Router(self.requests, strict=True)
        self.tracker = Tracker(self.link, self.requests, scope, clock)
        self.events: list[Event] = []
        self.users = UserRegistry(self.tracker, ConfigView(lambda: self.config), self.events.append, clock, strict=True)
        self.users.register_handlers(self.router)
        self.changes: list[tuple[str, object, object]] = []
        self.users.status_changed.connect(lambda *args: self.changes.append(args))
        self.connection = FakeConnection()

    async def receive(self, message: object) -> None:
        await self.router.dispatch(message, self.connection)  # type: ignore[arg-type]
