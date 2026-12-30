"""When the downloads from a user are asked for again

Whether a user can be reached, and how many files they want in their queue, is
about the user and not about one file. So this is kept once for each user:

* When a request cannot be sent, all downloads for which that happened wait for
  the same time, which grows with every round that fails
* When the user refuses files for now, because there are too many in the queue
  or the client is closing, a part of them is asked for again when the user has
  sent what was accepted, or after a while

Only the waiting is here. The controller tells what happened and asks for the
downloads that are released
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from ..._util.clock import Clock
from ..._util.tasks import TaskScope
from ..._util.timers import Timer
from .record import ACTIVE, TransferRecord

__all__ = ['PeerWaits']

REFUSED_DELAY: float = 10 * 60.0
"""Seconds before files that were refused are asked for again, when the user
does not finish sending what was accepted before that
"""
MIN_BATCH: int = 5
"""Files that are asked for again at a time, at least"""


@dataclass(slots=True, eq=False)
class _Peer:
    accepted: dict[int, TransferRecord] = field(default_factory=dict)
    """What was asked for and not refused, a user does not confirm it"""
    refused: dict[int, tuple[TransferRecord, str]] = field(default_factory=dict)
    """With what the user said, the one that waits the longest comes first"""
    batch: int = MIN_BATCH
    batch_at: float = 0.0
    batch_timer: Timer | None = None
    unsent: dict[int, TransferRecord] = field(default_factory=dict)
    """The request could not be sent"""
    failures: int = 0
    """Rounds in a row in which the user could not be reached"""
    retry_at: float | None = None
    """When the next round starts, seconds since the epoch"""
    retry_timer: Timer | None = None

    def is_idle(self) -> bool:
        return not self.accepted and not self.refused and not self.unsent


class PeerWaits:
    """What the downloads from each user wait for

    :param release: called with the downloads to ask for now
    """

    def __init__(self, scope: TaskScope, clock: Clock, release: Callable[[list[TransferRecord]], None]) -> None:
        self._scope: TaskScope = scope
        self._clock: Clock = clock
        self._release: Callable[[list[TransferRecord]], None] = release
        self._peers: dict[str, _Peer] = {}

    def timers(self) -> int:
        """The timers that are running, none when idle"""
        return sum((peer.batch_timer is not None) + (peer.retry_timer is not None) for peer in self._peers.values())

    def refusal(self, record: TransferRecord) -> str | None:
        """What the user said, for a download that was refused for now"""
        peer = self._peers.get(record.username)
        refused = None if peer is None else peer.refused.get(record.id)
        return None if refused is None else refused[1]

    def is_unsent(self, record: TransferRecord) -> bool:
        """Whether the download waits until the user can be reached"""
        peer = self._peers.get(record.username)
        return peer is not None and record.id in peer.unsent

    # What happens to a download

    def asked(self, record: TransferRecord) -> None:
        """The file is asked for, or the user sends it already"""
        peer = self._peers.setdefault(record.username, _Peer())
        self._take(peer, record)
        peer.accepted[record.id] = record

    def refused(self, record: TransferRecord, reason: str) -> None:
        """The user does not want the file in the queue for now"""
        peer = self._peers.setdefault(record.username, _Peer())
        self._take(peer, record)
        peer.refused[record.id] = record, reason
        # They will likely accept as many the next time
        peer.batch = max(MIN_BATCH, len(peer.accepted))
        if peer.batch_timer is None:
            self._wait_for_batch(record.username, peer)

    def unreachable(self, record: TransferRecord, delay: Callable[[int], float]) -> float:
        """The request could not be sent

        :param delay: the seconds to wait after a number of failures in a row
        :return: when it is asked for again, seconds since the epoch
        """
        peer = self._peers.setdefault(record.username, _Peer())
        self._take(peer, record)
        peer.unsent[record.id] = record
        now = self._clock.time()
        if peer.retry_at is None or peer.retry_at <= now:
            # The first one of a round, the others were sent at the same time
            peer.failures += 1
            wait = delay(peer.failures)
            peer.retry_at = now + wait
            peer.retry_timer = self._start_timer(peer.retry_timer, record.username, wait, self._retry_due)

        return peer.retry_at

    def ended(self, record: TransferRecord, *, completed: bool = False) -> None:
        """The file is not asked for any more, for whatever reason

        :param completed: the user sent it
        """
        peer = self._peers.get(record.username)
        if peer is None:
            return

        self._take(peer, record)
        self._drop_if_idle(record.username, peer)
        self._release_batch(record.username, peer, finished=completed and not peer.accepted)

    def interrupted(self, record: TransferRecord) -> None:
        """The user stopped sending the file. When it was refused with that,
        it stays refused
        """
        peer = self._peers.get(record.username)
        if peer is None:
            return

        peer.accepted.pop(record.id, None)
        self._drop_if_idle(record.username, peer)
        self._release_batch(record.username, peer)

    # What happens to a user

    def reachable(self, username: str) -> None:
        """There is contact with the user"""
        peer = self._peers.get(username)
        if peer is None:
            return

        peer.failures = 0
        self._release_unsent(peer)
        self._drop_if_idle(username, peer)

    def forget(self, username: str) -> None:
        """The user went away and dropped their queue"""
        peer = self._peers.pop(username, None)
        if peer is not None:
            self._stop_timers(peer)

    def clear(self) -> None:
        """Forget all users"""
        for username in tuple(self._peers):
            self.forget(username)

    def _take(self, peer: _Peer, record: TransferRecord) -> None:
        """Take a download out of wherever it is"""
        peer.accepted.pop(record.id, None)
        if peer.refused.pop(record.id, None) is not None and not peer.refused:
            peer.batch_timer = self._stop_timer(peer.batch_timer)

        peer.unsent.pop(record.id, None)

    def _drop_if_idle(self, username: str, peer: _Peer) -> None:
        if peer.is_idle():
            self._stop_timers(peer)
            del self._peers[username]

    def _release_unsent(self, peer: _Peer) -> None:
        peer.retry_at = None
        peer.retry_timer = self._stop_timer(peer.retry_timer)
        released = list(peer.unsent.values())
        peer.unsent.clear()
        if released:
            self._release(released)

    def _release_batch(self, username: str, peer: _Peer, *, finished: bool = False) -> None:
        """Ask again for a part of what was refused, when it is time for it

        :param finished: the user sent everything that was accepted
        """
        if not peer.refused or not (finished or self._clock.monotonic() >= peer.batch_at):
            return

        if any(record.state in ACTIVE for record in peer.accepted.values()):
            return  # looked at again when it ends

        released = [record for record, _ in list(peer.refused.values())[: peer.batch]]
        for record in released:
            del peer.refused[record.id]

        peer.batch_timer = self._stop_timer(peer.batch_timer)
        if peer.refused:
            self._wait_for_batch(username, peer)

        self._release(released)

    def _wait_for_batch(self, username: str, peer: _Peer) -> None:
        peer.batch_at = self._clock.monotonic() + REFUSED_DELAY
        peer.batch_timer = self._start_timer(peer.batch_timer, username, REFUSED_DELAY, self._batch_due)

    async def _batch_due(self, username: str, peer: _Peer) -> None:
        if self._peers.get(username) is peer:
            peer.batch_timer = None
            self._release_batch(username, peer)

    async def _retry_due(self, username: str, peer: _Peer) -> None:
        if self._peers.get(username) is peer:
            peer.retry_timer = None
            self._release_unsent(peer)

    def _start_timer(
        self,
        previous: Timer | None,
        username: str,
        delay: float,
        due: Callable[[str, _Peer], Coroutine[Any, Any, None]],
    ) -> Timer:
        self._stop_timer(previous)
        peer = self._peers[username]
        timer = Timer(self._scope, delay, lambda: due(username, peer), name=f'transfers/wait/{username}')
        timer.start()
        return timer

    def _stop_timers(self, peer: _Peer) -> None:
        peer.batch_timer = self._stop_timer(peer.batch_timer)
        peer.retry_timer = self._stop_timer(peer.retry_timer)

    @staticmethod
    def _stop_timer(timer: Timer | None) -> None:
        if timer is not None:
            timer.cancel()
