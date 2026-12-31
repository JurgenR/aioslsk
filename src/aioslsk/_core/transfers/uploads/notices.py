"""Telling users that a file of ours does not come any more

Nobody waits for these messages and it does not matter when one is lost: a
user who asks for the file again is told again
"""

from __future__ import annotations


from ...._model.enums import RejectReason
from ...._model.errors import PeerError
from ...._transport.errors import ConnectionLost
from ...._util.log import FieldLogger
from ...._util.tasks import ScopeClosedError, TaskScope
from ....protocol import messages as m
from ...ask import PeerSender

__all__ = ['RefusalNotices']

logger = FieldLogger(__name__)


class RefusalNotices:
    """Sends the refusals, with one task for a user however many there are"""

    def __init__(self, peers: PeerSender, scope: TaskScope) -> None:
        self._peers: PeerSender = peers
        self._scope: TaskScope = scope
        self._waiting: dict[str, list[m.PeerTransferQueueFailed.Request]] = {}
        """The messages for the users that have a task"""

    def tell(self, username: str, remote_path: str, reason: RejectReason | str) -> None:
        message = m.PeerTransferQueueFailed.Request(filename=remote_path, reason=str(reason))
        waiting = self._waiting.get(username)
        if waiting is not None:
            waiting.append(message)
            return

        self._waiting[username] = [message]
        try:
            task = self._scope.spawn(self._send(username), name=f'transfers/refusals/{username}')

        except ScopeClosedError:
            del self._waiting[username]
            return

        task.add_done_callback(lambda done: self._waiting.pop(username, None))

    async def _send(self, username: str) -> None:
        while messages := self._waiting[username]:
            self._waiting[username] = []
            try:
                await self._peers.send(username, *messages)

            except (PeerError, ConnectionLost) as exc:
                logger.debug(
                    "failed to notify %s of %d refused files : %s",
                    username,
                    len(messages),
                    exc,
                    extra={'username': username},
                )
                return
