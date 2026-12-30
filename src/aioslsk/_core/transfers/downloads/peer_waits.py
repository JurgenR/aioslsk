"""What the downloads from a user wait for together

Whether a user can be reached, and how many files they want in their queue, is
about the user and not about one file. So this is kept once for each user:

* The downloads for which the request could not be sent. They wait for the
  same time, which grows with every round that fails
* The downloads that the user refused for now. A part of them is asked for
  again when the user has sent what was accepted, or after a while
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ...._util.clock import Clock
from ..record import TransferRecord

__all__ = ['PeerWaits']

REFUSED_DELAY: float = 10 * 60.0
"""Seconds before files that were refused are asked for again, when the user
does not finish sending what was accepted before that
"""
MIN_BATCH: int = 5
"""Files that are asked for again at a time, at least"""


@dataclass(slots=True, eq=False)
class _Peer:
    unsent: dict[int, TransferRecord] = field(default_factory=dict)
    """There was no contact with the user since the request failed"""
    failures: int = 0
    """Rounds in a row in which the user could not be reached"""
    retry_at: float = 0.0
    """When the next round starts, seconds since the epoch"""
    refused: dict[int, tuple[TransferRecord, str]] = field(default_factory=dict)
    """With what the user said, the one that waits the longest comes first"""
    refused_until: float = 0.0
    completed: int = 0
    """Files that the user sent since the first refusal or the last batch"""


class PeerWaits:
    """Remembers what the downloads from each user wait for. The download workflow
    tells what happens and asks for the downloads that it gets back
    """

    def __init__(self, clock: Clock) -> None:
        self._clock: Clock = clock
        self._peers: dict[str, _Peer] = {}

    # Users that cannot be reached

    def unreachable(self, record: TransferRecord, delay: Callable[[int], float]) -> float:
        """The request could not be sent

        :param delay: the seconds to wait after a number of failures in a row
        :return: when to ask again, seconds since the epoch
        """
        peer = self._peers.setdefault(record.username, _Peer())
        peer.unsent[record.id] = record
        now = self._clock.time()
        if peer.retry_at <= now:
            # The first one of a round, the others were sent at the same time
            peer.failures += 1
            peer.retry_at = now + delay(peer.failures)

        return peer.retry_at

    def reached(self, username: str) -> list[TransferRecord]:
        """There is contact with the user

        :return: the downloads that do not have to wait for that any more
        """
        peer = self._peers.get(username)
        if peer is None:
            return []

        records = list(peer.unsent.values())
        peer.unsent.clear()
        peer.failures, peer.retry_at = 0, 0.0
        self._clean_up(username, peer)
        return records

    # Users that refuse files for now

    @property
    def refusing(self) -> tuple[str, ...]:
        """The users that refused files"""
        return tuple(username for username, peer in self._peers.items() if peer.refused)

    def refusal(self, record: TransferRecord) -> str | None:
        """What the user said, for a download that was refused for now"""
        peer = self._peers.get(record.username)
        refused = None if peer is None else peer.refused.get(record.id)
        return None if refused is None else refused[1]

    def refused(self, record: TransferRecord, reason: str) -> None:
        """The user does not want the file in the queue for now"""
        peer = self._peers.setdefault(record.username, _Peer())
        if not peer.refused:
            peer.refused_until = self._clock.monotonic() + REFUSED_DELAY
            peer.completed = 0

        peer.refused.pop(record.id, None)
        peer.refused[record.id] = record, reason

    def completed(self, username: str) -> None:
        """The user sent a file"""
        peer = self._peers.get(username)
        if peer is not None:
            peer.completed += 1

    def take_refused(self, username: str, *, accepted: bool, active: bool) -> list[TransferRecord]:
        """The downloads to ask for again now, none when it is not time yet

        :param accepted: the user still has files of us in the queue
        :param active: the user is sending a file
        """
        peer = self._peers[username]
        finished = peer.completed > 0 and not accepted
        overdue = self._clock.monotonic() >= peer.refused_until and not active
        if not finished and not overdue:
            return []

        # They will likely accept as many as the last time
        batch = list(peer.refused.values())[: max(MIN_BATCH, peer.completed)]
        for record, _ in batch:
            del peer.refused[record.id]

        peer.completed = 0
        peer.refused_until = self._clock.monotonic() + REFUSED_DELAY
        self._clean_up(username, peer)
        return [record for record, _ in batch]

    # Forgetting

    def forget(self, record: TransferRecord) -> None:
        """The download does not wait any more"""
        peer = self._peers.get(record.username)
        if peer is not None:
            peer.unsent.pop(record.id, None)
            peer.refused.pop(record.id, None)
            self._clean_up(record.username, peer)

    def forget_user(self, username: str) -> None:
        """The user went away and dropped their queue"""
        self._peers.pop(username, None)

    def clear(self) -> None:
        """Forget all users"""
        self._peers.clear()

    def _clean_up(self, username: str, peer: _Peer) -> None:
        if not peer.unsent and not peer.refused:
            del self._peers[username]
