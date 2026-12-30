"""When the downloads from one user are asked for again"""

import pytest

from aioslsk._core.transfers.peer_waits import MIN_BATCH, REFUSED_DELAY, PeerWaits
from aioslsk._core.transfers.record import TransferRecord
from aioslsk._model.enums import TransferState
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.helpers import make_record

REASON = 'Too many files'
DELAY = 60.0


class World:
    def __init__(self, scope: TaskScope, clock: ManualClock) -> None:
        self.released: list[int] = []
        self.waits = PeerWaits(scope, clock, lambda records: self.released.extend(r.id for r in records))

    def records(self, count: int, first: int = 1, username: str = 'alice') -> list[TransferRecord]:
        return [make_record(number, f'f{number}', username=username) for number in range(first, first + count)]

    def refuse(self, records: list[TransferRecord]) -> None:
        for record in records:
            self.waits.asked(record)

        for record in records:
            self.waits.refused(record, REASON)

    def fail(self, record: TransferRecord) -> float:
        return self.waits.unreachable(record, lambda failures: DELAY * failures)


@pytest.fixture
def w(scope: TaskScope, clock: ManualClock) -> World:
    return World(scope, clock)


class TestRefused:
    async def test_a_batch_is_released_after_a_while_the_oldest_first(self, w: World, clock: ManualClock):
        w.refuse(w.records(MIN_BATCH + 2))

        await clock.advance(REFUSED_DELAY - 1)
        assert w.released == []

        await clock.advance(1)
        assert w.released == [1, 2, 3, 4, 5]

        await clock.advance(REFUSED_DELAY)
        assert w.released == [1, 2, 3, 4, 5, 6, 7]
        assert w.waits.timers() == 0

    async def test_what_is_refused_again_goes_to_the_back(self, w: World, clock: ManualClock):
        records = w.records(MIN_BATCH + 1)
        w.refuse(records)
        await clock.advance(REFUSED_DELAY)
        w.refuse(records[:MIN_BATCH])
        w.released.clear()

        await clock.advance(REFUSED_DELAY)

        assert w.released == [6, 1, 2, 3, 4]

    async def test_a_batch_is_as_large_as_what_was_accepted(self, w: World):
        accepted = w.records(8)
        for record in accepted:
            w.waits.asked(record)

        w.refuse(w.records(20, first=100))
        for record in accepted:
            assert w.released == []
            w.waits.ended(record, completed=True)

        assert w.released == list(range(100, 108))

    async def test_what_ends_without_being_sent_does_not_release(self, w: World):
        accepted, *refused = w.records(3)
        w.waits.asked(accepted)
        w.refuse(refused)

        w.waits.ended(accepted)

        assert w.released == []

    async def test_a_transfer_in_progress_is_waited_for(self, w: World, clock: ManualClock):
        active, *refused = w.records(3)
        w.waits.asked(active)
        active.data.state = TransferState.TRANSFERRING
        w.refuse(refused)

        await clock.advance(REFUSED_DELAY * 2)
        assert w.released == []

        w.waits.ended(active)
        assert w.released == [2, 3]

    async def test_users_do_not_wait_for_each_other(self, w: World, clock: ManualClock):
        w.refuse(w.records(1))
        await clock.advance(REFUSED_DELAY / 2)
        w.refuse(w.records(1, first=2, username='bob'))

        await clock.advance(REFUSED_DELAY / 2)

        assert w.released == [1]


class TestUnreachable:
    async def test_all_downloads_of_a_round_wait_for_the_same_time(self, w: World, clock: ManualClock):
        first, second = w.records(2)

        assert w.fail(first) == w.fail(second) == clock.time() + DELAY
        assert w.waits.timers() == 1

        await clock.advance(DELAY)
        assert w.released == [1, 2]

        # The second round, not the third failure
        assert w.fail(first) == w.fail(second) == clock.time() + DELAY * 2

    async def test_contact_releases_all_and_starts_over(self, w: World, clock: ManualClock):
        first, second = w.records(2)
        w.fail(first)
        w.fail(second)

        w.waits.reachable('alice')

        assert w.released == [1, 2]
        assert w.waits.timers() == 0
        assert w.fail(first) == clock.time() + DELAY

    async def test_contact_does_not_release_what_was_refused(self, w: World):
        refused, unsent = w.records(2)
        w.refuse([refused])
        w.fail(unsent)

        w.waits.reachable('alice')

        assert w.released == [2]
        assert w.waits.refusal(refused) == REASON


class TestNothingIsLeft:
    async def test_when_every_download_ended(self, w: World):
        refused, unsent = w.records(2)
        w.refuse([refused])
        w.fail(unsent)

        w.waits.ended(refused)
        w.waits.ended(unsent)

        assert w.waits.timers() == 0
        assert w.waits._peers == {}

    async def test_when_the_user_goes_away(self, w: World, clock: ManualClock):
        refused, unsent = w.records(2)
        w.refuse([refused])
        w.fail(unsent)

        w.waits.forget('alice')
        await clock.advance(REFUSED_DELAY)

        assert w.released == []
        assert w.waits.timers() == 0
        assert w.waits.refusal(refused) is None
        assert not w.waits.is_unsent(unsent)
