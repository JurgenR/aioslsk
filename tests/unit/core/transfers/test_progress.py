"""Speed and the periodic progress of the transfers that move bytes"""

from __future__ import annotations

import pytest

from aioslsk._core.transfers.progress import ProgressReporter, merge_progress
from aioslsk._core.transfers.record import TransferRecord
from aioslsk._core.transfers.service import TransferService
from aioslsk._model.enums import TransferState
from aioslsk._model.events import Event, TransferRemoved, TransfersProgressed
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.helpers import MemoryStore
from tests.waiting import let_the_loop_run

S = TransferState


class Rig:
    def __init__(self, clock: ManualClock, scope: TaskScope) -> None:
        self.published: list[Event] = []
        self.interval = 1.0
        self.service = TransferService(MemoryStore(), self.published.append, clock, scope, strict=True)  # type: ignore[arg-type]
        self.reporter = ProgressReporter(
            self.service, self.published.append, ConfigView(lambda: self.interval), scope, clock
        )

    async def moving(self, name: str = 'alice') -> TransferRecord:
        record = await self.service.add_download(name, 'file')
        self.service.move(record, S.CONNECTING)
        self.service.move(record, S.TRANSFERRING)
        return record

    @property
    def progress(self) -> list[TransfersProgressed]:
        return [event for event in self.published if isinstance(event, TransfersProgressed)]


@pytest.fixture
def rig(clock: ManualClock, scope: TaskScope):
    rig = Rig(clock, scope)
    yield rig
    rig.reporter.stop()


async def test_only_the_transfers_that_moved_are_reported(rig: Rig, clock: ManualClock):
    moved, still = await rig.moving('alice'), await rig.moving('bob')
    rig.reporter.start()
    await clock.advance(1)  # the first look is the start of the measuring

    rig.service.add_progress(moved, 1000)
    await clock.advance(1)

    assert len(rig.progress) == 1
    assert [snapshot.id for snapshot in rig.progress[0].updates] == [moved.id]
    assert rig.progress[0].updates[0].bytes_transferred == 1000
    assert still.speed == 0


async def test_speed_is_smoothed(rig: Rig, clock: ManualClock):
    record = await rig.moving()
    rig.reporter.start()
    await clock.advance(1)

    rig.service.add_progress(record, 1000)
    await clock.advance(1)
    first = record.speed
    rig.service.add_progress(record, 1000)
    await clock.advance(1)

    assert first == 500  # half of what the interval gave, half of what was before
    assert record.speed == 750
    assert rig.progress[-1].updates[0].speed == 750


async def test_a_stalled_transfer_slows_down_without_news(rig: Rig, clock: ManualClock):
    record = await rig.moving()
    rig.reporter.start()
    await clock.advance(1)
    rig.service.add_progress(record, 1000)
    await clock.advance(1)
    published = len(rig.progress)

    await clock.advance(1)

    assert record.speed == 250
    assert len(rig.progress) == published


async def test_a_transfer_that_is_not_receiving_has_no_speed(rig: Rig, clock: ManualClock):
    record = await rig.moving()
    rig.reporter.start()
    await clock.advance(1)
    rig.service.add_progress(record, 1000)
    await clock.advance(1)

    rig.service.move(record, S.PAUSED)
    await clock.advance(1)

    assert record.speed == 0
    assert rig.reporter._seen == {}


async def test_the_interval_is_read_when_it_is_used(rig: Rig, clock: ManualClock):
    record = await rig.moving()
    rig.interval = 5
    rig.reporter.start()
    await clock.advance(5)
    rig.service.add_progress(record, 500)

    await clock.advance(4)
    assert rig.progress == []
    await clock.advance(1)

    assert len(rig.progress) == 1


async def test_nothing_is_published_when_the_interval_is_off(rig: Rig, clock: ManualClock):
    record = await rig.moving()
    rig.interval = 0
    rig.reporter.start()
    await clock.advance(1)

    rig.service.add_progress(record, 1000)
    await clock.advance(1)

    assert rig.progress == []
    assert record.speed > 0  # it is still measured


async def test_stopping_ends_the_task(rig: Rig, clock: ManualClock):
    await rig.moving()
    rig.reporter.start()
    await clock.advance(1)

    rig.reporter.stop()
    await clock.advance(10)

    assert rig.progress == []


async def test_a_removed_transfer_is_not_looked_at(rig: Rig, clock: ManualClock):
    record = await rig.moving()
    rig.reporter.start()
    await clock.advance(1)
    rig.service.add_progress(record, 100)

    rig.service.remove(record)
    await clock.advance(1)

    assert rig.progress == []
    assert any(isinstance(event, TransferRemoved) for event in rig.published)


async def test_merging_keeps_the_newest_snapshot_of_each_transfer(rig: Rig):
    a, b = await rig.moving('alice'), await rig.moving('bob')
    old = TransfersProgressed((rig.service.snapshot(a), rig.service.snapshot(b)))
    rig.service.add_progress(b, 10)
    new = TransfersProgressed((rig.service.snapshot(b),))

    merged = merge_progress(old, new)

    assert isinstance(merged, TransfersProgressed)
    assert [snapshot.id for snapshot in merged.updates] == [a.id, b.id]
    assert merged.updates[1].bytes_transferred == 10


async def test_an_idle_reporter_has_no_timer(rig: Rig, clock: ManualClock):
    record = await rig.service.add_download('alice', 'file')
    rig.reporter.start()

    assert not rig.reporter._task.is_running()
    rig.service.move(record, S.CONNECTING)
    rig.reporter.on_changed(record, S.QUEUED)
    assert not rig.reporter._task.is_running()
    rig.service.move(record, S.TRANSFERRING)
    rig.reporter.on_changed(record, S.CONNECTING)

    assert rig.reporter._task.is_running()


async def test_the_timer_ends_with_the_last_transfer_that_receives(rig: Rig, clock: ManualClock):
    record = await rig.moving()
    rig.reporter.start()
    assert rig.reporter._task.is_running()
    await clock.advance(1)

    rig.service.move(record, S.PAUSED)
    await clock.advance(1)
    await let_the_loop_run()

    assert not rig.reporter._task.is_running()
    rig.service.move(record, S.QUEUED)
    rig.service.move(record, S.CONNECTING)
    rig.service.move(record, S.TRANSFERRING)
    rig.reporter.on_changed(record, S.CONNECTING)
    assert rig.reporter._task.is_running()


async def test_a_stopped_reporter_does_not_start_again(rig: Rig):
    record = await rig.moving()
    rig.reporter.start()
    rig.reporter.stop()

    rig.reporter.on_changed(record, S.CONNECTING)

    assert not rig.reporter._task.is_running()


async def test_the_first_interval_of_a_transfer_counts(rig: Rig, clock: ManualClock):
    record = await rig.service.add_download('alice', 'file')
    rig.reporter.start()
    rig.service.move(record, S.CONNECTING)
    rig.service.move(record, S.TRANSFERRING)
    rig.reporter.on_changed(record, S.CONNECTING)

    rig.service.add_progress(record, 2000)
    await clock.advance(1)

    assert record.speed == 1000
    assert [snapshot.id for snapshot in rig.progress[0].updates] == [record.id]


async def test_a_new_attempt_is_measured_from_where_it_starts(rig: Rig, clock: ManualClock):
    record = await rig.moving()
    rig.reporter.start()
    rig.service.add_progress(record, 5000)
    await clock.advance(1)
    rig.service.move(record, S.QUEUED)
    rig.reporter.on_changed(record, S.TRANSFERRING)
    await clock.advance(1)
    rig.service.move(record, S.CONNECTING)
    rig.service.move(record, S.TRANSFERRING)
    rig.reporter.on_changed(record, S.CONNECTING)
    speed = record.speed

    await clock.advance(1)

    assert record.speed < speed or speed == 0
    assert rig.reporter._seen[record.id].received == record.bytes_transferred


async def test_only_the_transfers_that_receive_are_looked_at(rig: Rig, clock: ManualClock):
    for index in range(50):
        await rig.service.add_download(f'user{index}', 'file')
    record = await rig.moving('alice')
    rig.reporter.start()

    assert list(rig.reporter._seen) == [record.id]
