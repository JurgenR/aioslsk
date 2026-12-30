"""What the downloads from one user wait for together"""

import pytest

from aioslsk._core.transfers.downloads.peer_waits import MIN_BATCH, REFUSED_DELAY, PeerWaits
from aioslsk._core.transfers.record import TransferRecord
from aioslsk._util.clock import ManualClock
from tests.unit.core.transfers.helpers import make_record

REASON = 'Too many files'
DELAY = 60.0


class World:
    def __init__(self, clock: ManualClock) -> None:
        self.waits = PeerWaits(clock)

    def refuse(self, numbers: range | list[int], username: str = 'alice') -> list[TransferRecord]:
        records = [make_record(number, f'f{number}', username=username) for number in numbers]
        for record in records:
            self.waits.refused(record, REASON)

        return records

    def take(self, username: str = 'alice', accepted: bool = False, active: bool = False) -> list[int]:
        return [record.id for record in self.waits.take_refused(username, accepted=accepted, active=active)]

    def fail(self, record: TransferRecord) -> float:
        return self.waits.unreachable(record, lambda failures: DELAY * failures)


@pytest.fixture
def w(clock: ManualClock) -> World:
    return World(clock)


class TestRefused:
    async def test_a_batch_is_taken_after_a_while_the_oldest_first(self, w: World, clock: ManualClock):
        w.refuse(range(1, MIN_BATCH + 3))
        await clock.advance(REFUSED_DELAY - 1)
        assert w.take() == []

        await clock.advance(1)
        assert w.take() == [1, 2, 3, 4, 5]
        assert w.take() == []

        await clock.advance(REFUSED_DELAY)
        assert w.take() == [6, 7]
        assert w.waits.refusing == ()

    async def test_what_is_refused_again_goes_to_the_back(self, w: World, clock: ManualClock):
        w.refuse(range(1, MIN_BATCH + 2))
        w.refuse([1])

        await clock.advance(REFUSED_DELAY)

        assert w.take() == [2, 3, 4, 5, 6]

    async def test_a_batch_is_as_large_as_what_was_sent(self, w: World):
        w.refuse(range(20))
        for _ in range(8):
            w.waits.completed('alice')

        assert w.take(accepted=True) == []
        assert w.take() == list(range(8))

    async def test_nothing_is_taken_before_something_was_sent(self, w: World):
        w.refuse([1])

        assert w.take() == []

    async def test_a_transfer_in_progress_is_waited_for(self, w: World, clock: ManualClock):
        w.refuse([1])
        await clock.advance(REFUSED_DELAY)

        assert w.take(accepted=True, active=True) == []
        assert w.take(accepted=True) == [1]

    async def test_users_do_not_wait_for_each_other(self, w: World, clock: ManualClock):
        w.refuse([1])
        await clock.advance(REFUSED_DELAY / 2)
        w.refuse([2], username='bob')

        await clock.advance(REFUSED_DELAY / 2)

        assert w.take() == [1]
        assert w.take('bob') == []


class TestUnreachable:
    async def test_all_downloads_of_a_round_wait_for_the_same_time(self, w: World, clock: ManualClock):
        first, second = make_record(1), make_record(2)
        assert w.fail(first) == w.fail(second) == clock.time() + DELAY

        await clock.advance(DELAY)

        # The second round, not the third failure
        assert w.fail(first) == w.fail(second) == clock.time() + DELAY * 2

    async def test_contact_gives_all_back_and_starts_over(self, w: World, clock: ManualClock):
        first, second = make_record(1), make_record(2)
        w.fail(first)
        w.fail(second)

        assert w.waits.reached('alice') == [first, second]
        assert w.waits.reached('alice') == []
        assert w.fail(first) == clock.time() + DELAY

    async def test_contact_does_not_change_what_was_refused(self, w: World):
        [refused], unsent = w.refuse([1]), make_record(2)
        w.fail(unsent)

        assert w.waits.reached('alice') == [unsent]
        assert w.waits.refusal(refused) == REASON


class TestNothingIsLeft:
    async def test_when_every_download_is_forgotten(self, w: World):
        [refused], unsent = w.refuse([1]), make_record(2)
        w.fail(unsent)

        w.waits.forget(refused)
        w.waits.forget(unsent)

        assert w.waits._peers == {}

    async def test_when_the_user_goes_away(self, w: World):
        [refused], unsent = w.refuse([1]), make_record(2)
        w.fail(unsent)

        w.waits.forget_user('alice')

        assert w.waits.refusal(refused) is None
        assert w.waits.reached('alice') == []
