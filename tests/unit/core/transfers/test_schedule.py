"""What a queued download does next"""

import pytest

from aioslsk._core.transfers.schedule import Next, Schedule, SchedulingFacts, decide
from aioslsk._model.enums import UserStatus

NOW = 1000.0


def facts(**changes: object) -> SchedulingFacts:
    values: dict[str, object] = {
        'session': True,
        'requested': False,
        'status': UserStatus.ONLINE,
        'retry_at': None,
        'now': NOW,
    }
    values.update(changes)
    return SchedulingFacts(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ('changes', 'expected'),
    [
        ({}, Schedule(Next.READY)),
        ({'status': UserStatus.AWAY}, Schedule(Next.READY)),
        ({'session': False}, Schedule(Next.NOTHING)),
        ({'session': False, 'status': UserStatus.OFFLINE}, Schedule(Next.NOTHING)),
        ({'requested': True}, Schedule(Next.NOTHING)),
        ({'status': None}, Schedule(Next.NOTHING)),
        ({'status': UserStatus.OFFLINE}, Schedule(Next.WAIT_FOR_PEER)),
        ({'status': UserStatus.OFFLINE, 'retry_at': NOW + 5}, Schedule(Next.WAIT_FOR_PEER)),
        ({'retry_at': NOW + 5}, Schedule(Next.WAIT_FOR_DELAY, 5.0)),
        ({'retry_at': NOW}, Schedule(Next.READY)),
        ({'retry_at': NOW - 5}, Schedule(Next.READY)),
    ],
)
def test_what_is_done(changes: dict[str, object], expected: Schedule):
    assert decide(facts(**changes)) == expected
