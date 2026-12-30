"""What a queued transfer does next, as a function of what is known

The downloads and the uploads collect the facts and ask, the answer is one
thing to do. Nothing here reads a clock, a status or a setting itself
"""

from __future__ import annotations

from dataclasses import dataclass
import enum

from ..._model.enums import UserStatus

__all__ = ['Next', 'Schedule', 'SchedulingFacts', 'decide']


class Next(enum.Enum):
    NOTHING = 'nothing'
    """Not now: there is no session, a request is out, or the status of the
    user is not known yet, which comes as a status change
    """
    READY = 'ready'
    """Nothing is in the way: the peer is asked for a download, and an upload
    can have a slot
    """
    WAIT_FOR_PEER = 'wait_for_peer'
    """The peer is offline"""
    WAIT_FOR_DELAY = 'wait_for_delay'
    """The delay after a failure is not over"""


@dataclass(frozen=True, slots=True)
class SchedulingFacts:
    session: bool
    """There is a session with the server"""
    requested: bool
    """A request was sent, or is being sent, and nothing invalidated it"""
    status: UserStatus | None
    retry_at: float | None
    """When the next try may start, seconds since the epoch"""
    now: float


@dataclass(frozen=True, slots=True)
class Schedule:
    next: Next
    delay: float = 0.0
    """Seconds until the delay is over, for ``WAIT_FOR_DELAY``"""


def decide(facts: SchedulingFacts) -> Schedule:
    """What a queued transfer does now"""
    if not facts.session or facts.requested:
        return Schedule(Next.NOTHING)

    if facts.status is UserStatus.OFFLINE:
        return Schedule(Next.WAIT_FOR_PEER)

    if facts.status is None:
        return Schedule(Next.NOTHING)

    delay = 0.0 if facts.retry_at is None else facts.retry_at - facts.now
    if delay > 0:
        return Schedule(Next.WAIT_FOR_DELAY, delay)

    return Schedule(Next.READY)
