"""Which upload is next, and the places that users are told"""

import pytest

from aioslsk._core.transfers.record import TransferRecord
from aioslsk._core.transfers.uploads.upload_queue import MAX_PLACES_AGE, UploadQueue
from aioslsk._util.clock import ManualClock
from tests.unit.core.transfers.helpers import make_record


class Setup:
    def __init__(self, clock: ManualClock) -> None:
        self.ranks: dict[str, int] = {}
        self.queue = UploadQueue(lambda record: self.ranks.get(record.username, 0), clock)
        self.count = 0

    def add(self, username: str, size: int = 1) -> TransferRecord:
        self.count += 1
        record = make_record(self.count, username=username, remote_path=str(self.count))
        record.data.size = size
        self.queue.add(record)
        return record

    def next(self, *not_these: str) -> TransferRecord | None:
        return self.queue.select(lambda record: record.username not in not_these)

    def places(self, *records: TransferRecord) -> list[int | None]:
        return [self.queue.place(record) for record in records]


@pytest.fixture
def q(clock: ManualClock) -> Setup:
    return Setup(clock)


def test_the_first_that_came_is_next(q: Setup):
    first, second = q.add('alice'), q.add('bob')

    assert q.next() is first
    assert q.next('alice') is second
    assert q.next('alice', 'bob') is None


def test_the_highest_rank_goes_first(q: Setup):
    first, second, third = q.add('alice'), q.add('bob'), q.add('bob')
    q.ranks['bob'] = 5

    assert q.next() is second
    assert q.places(first, second, third) == [3, 1, 2]


def test_an_upload_that_waits_again_keeps_its_turn(q: Setup):
    first, second = q.add('alice'), q.add('alice')
    q.queue.take(first)
    assert q.next() is second

    q.queue.add(first)

    assert q.next() is first


def test_an_upload_that_is_over_goes_to_the_end(q: Setup):
    first, second = q.add('alice'), q.add('alice')
    q.queue.forget(first)
    q.queue.add(first)

    assert q.next() is second
    assert q.places(first, second) == [2, 1]


def test_what_a_user_waits_for(q: Setup):
    first, _ = q.add('alice', 10), q.add('alice', 5)
    q.queue.add(first)
    assert (q.queue.of('alice'), q.queue.of('bob'), len(q.queue)) == ((2, 15), (0, 0), 2)

    first.data.size = 99
    q.queue.take(first)
    q.queue.take(first)

    assert (q.queue.of('alice'), len(q.queue)) == ((1, 5), 1)
    assert q.queue.place(first) is None


async def test_the_places_follow_a_rank_that_nobody_told_about(q: Setup, clock: ManualClock):
    first, second = q.add('alice'), q.add('bob')
    assert q.places(first, second) == [1, 2]

    q.ranks['bob'] = 1
    await clock.advance(MAX_PLACES_AGE + 1)

    assert q.places(first, second) == [2, 1]


def test_trying_again_does_not_make_the_line_longer(q: Setup):
    first, _ = q.add('alice'), q.add('alice')

    for _ in range(100):
        assert q.next() is first
        q.queue.take(first)
        q.queue.add(first)

    assert len(q.queue._lines['alice'].waiting) == 2
