"""The transfer service: creating, moving, removing, storing and loading"""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from aioslsk._core.transfers.record import InvalidTransition, TransferData, TransferRecord
from aioslsk._core.transfers.service import StaleTransferError, TransferService, from_stored, to_stored
from aioslsk._model.enums import TransferDirection, TransferFailure, TransferState
from aioslsk._model.errors import StoreError
from aioslsk._model.events import Event, TransferAdded, TransferRemoved, TransferStateChanged
from aioslsk._model.transfers import FailureInfo, RetryInfo
from aioslsk._model.types import TransferId
from aioslsk._store.db import Database
from aioslsk._store.transfer_store import MAX_INTEGER, StoredTransfer, TransferStore
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import ScopeClosedError, TaskScope
from tests.unit.core.transfers.helpers import FakeUsers
from tests.waiting import let_the_loop_run

S = TransferState
FILE = '@@a\\x.flac'
FAILURE = FailureInfo(TransferFailure.REMOTE_REJECTED, 'Banned', 'refused')


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(ConfigView.fixed(tmp_path / 'data'))
    await database.open()
    yield database
    await database.close()


@pytest.fixture
def store(database: Database) -> TransferStore:
    return TransferStore(database)


class Harness:
    """A service with its events"""

    def __init__(self, store: TransferStore, clock: ManualClock, scope: TaskScope) -> None:
        self.events: list[Event] = []
        # What the state of the record was when each event arrived (R5)
        self.seen: list[TransferState] = []
        self.users = FakeUsers()
        self.service = TransferService(store, self._publish, clock, scope, self.users)

    def _publish(self, event: Event) -> None:
        self.events.append(event)
        if isinstance(event, TransferStateChanged):
            record = self.service.get(event.snapshot.id)
            assert record is not None
            self.seen.append(record.state)


@pytest.fixture
def harness(store: TransferStore, clock: ManualClock, scope: TaskScope) -> Harness:
    return Harness(store, clock, scope)


async def failing_insert(transfer: StoredTransfer) -> StoredTransfer:
    await asyncio.sleep(0)
    raise StoreError("the disk is full")


async def stored_rows(store: TransferStore) -> dict[int, StoredTransfer]:
    await store.flush()
    return {row.id: row for row in await store.load()}


class TestAddDownload:
    async def test_a_new_download_is_queued_and_stored(self, harness: Harness, store: TransferStore) -> None:
        record = await harness.service.add_download('alice', FILE)

        assert record.id > 0
        assert (record.state, record.direction) == (S.QUEUED, TransferDirection.DOWNLOAD)
        assert harness.service.get(record.id) is record
        assert harness.service.find('alice', FILE, TransferDirection.DOWNLOAD) is record
        assert (await stored_rows(store))[record.id].username == 'alice'

    async def test_it_is_announced_after_it_exists(self, harness: Harness) -> None:
        seen: list[bool] = []

        def publish(event: Event) -> None:
            assert isinstance(event, TransferAdded)
            seen.append(harness.service.get(event.snapshot.id) is not None)

        harness.service._publish = publish

        await harness.service.add_download('alice', FILE)

        assert seen == [True]

    async def test_the_destination_fields_are_kept(self, harness: Harness, store: TransferStore) -> None:
        record = await harness.service.add_download(
            'alice', FILE, directory_override='/music', filename_override='x.flac', layout_dir='alice'
        )

        row = (await stored_rows(store))[record.id]
        assert (row.directory_override, row.filename_override, row.layout_dir) == ('/music', 'x.flac', 'alice')

    async def test_asking_again_returns_the_same_record_unchanged(self, harness: Harness) -> None:
        first = await harness.service.add_download('alice', FILE, layout_dir='one')
        harness.service.move(first, S.CONNECTING)

        second = await harness.service.add_download('alice', FILE, layout_dir='two')

        assert second is first
        assert (second.state, second.data.layout_dir) == (S.CONNECTING, 'one')
        assert len([e for e in harness.events if isinstance(e, TransferAdded)]) == 1

    async def test_another_user_or_file_is_another_transfer(self, harness: Harness) -> None:
        one = await harness.service.add_download('alice', FILE)
        two = await harness.service.add_download('bob', FILE)
        three = await harness.service.add_download('alice', FILE + '2')

        assert len({one.id, two.id, three.id}) == 3

    async def test_callers_that_ask_together_get_one_transfer(self, harness: Harness, store: TransferStore) -> None:
        records = await asyncio.gather(*(harness.service.add_download('alice', FILE) for _ in range(5)))

        assert len({id(record) for record in records}) == 1
        assert len(await stored_rows(store)) == 1
        assert len([e for e in harness.events if isinstance(e, TransferAdded)]) == 1

    async def test_a_caller_that_goes_away_does_not_stop_the_others(self, harness: Harness) -> None:
        first = asyncio.ensure_future(harness.service.add_download('alice', FILE))
        second = asyncio.ensure_future(harness.service.add_download('alice', FILE))
        await let_the_loop_run(1)

        first.cancel()

        record = await second
        assert harness.service.get(record.id) is record
        assert first.cancelled()

    async def test_nothing_is_left_when_the_store_fails(self, harness: Harness, store: TransferStore) -> None:
        store.insert = failing_insert  # type: ignore[method-assign]

        with pytest.raises(StoreError):
            await harness.service.add_download('alice', FILE)

        assert len(harness.service) == 0
        assert not harness.service._creating
        assert harness.events == []

    async def test_a_failure_nobody_waits_for_is_not_reported(self, harness: Harness, store: TransferStore) -> None:
        store.insert = failing_insert  # type: ignore[method-assign]
        waiter = asyncio.ensure_future(harness.service.add_download('alice', FILE))
        await let_the_loop_run(1)

        waiter.cancel()
        await let_the_loop_run()

        assert not harness.service._creating


class TestCreationEnds:
    """However a creation ends, everyone who waits for it gets an outcome"""

    async def test_a_closed_scope_refuses_and_the_next_caller_is_not_left_waiting(
        self, harness: Harness, scope: TaskScope
    ):
        await scope.close(timeout=1)

        with pytest.raises(ScopeClosedError):
            await harness.service.add_download('alice', FILE)

        assert not harness.service._creating
        with pytest.raises(ScopeClosedError):
            await asyncio.wait_for(harness.service.add_download('alice', FILE), 1)

    async def test_a_creation_cancelled_before_it_runs_settles_its_waiters(self, harness: Harness, scope: TaskScope):
        first = asyncio.ensure_future(harness.service.add_download('alice', FILE))
        second = asyncio.ensure_future(harness.service.add_download('alice', FILE))
        await asyncio.sleep(0)  # both ask, the task of the creation has not run

        for task in asyncio.all_tasks():
            if task.get_name().startswith('test/transfers/create'):
                task.cancel()

        results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 5)

        # Not CancelledError: that is what a caller that is cancelled gets
        assert [type(result) for result in results] == [ScopeClosedError, ScopeClosedError]
        assert not harness.service._creating
        assert len(harness.service) == 0

    async def test_a_creation_cancelled_while_inserting_settles_its_waiters(
        self, harness: Harness, store: TransferStore
    ):
        started = asyncio.Event()

        async def hanging(transfer: StoredTransfer) -> StoredTransfer:
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        store.insert = hanging  # type: ignore[method-assign]
        waiting = asyncio.ensure_future(harness.service.add_download('alice', FILE))
        await started.wait()

        for task in asyncio.all_tasks():
            if task.get_name().startswith('test/transfers/create'):
                task.cancel()

        with pytest.raises(ScopeClosedError):
            await asyncio.wait_for(waiting, 5)

        assert not harness.service._creating

    async def test_a_failure_is_followed_by_a_new_try(self, harness: Harness, store: TransferStore):
        insert = store.insert
        store.insert = failing_insert  # type: ignore[method-assign]
        with pytest.raises(StoreError):
            await harness.service.add_download('alice', FILE)

        store.insert = insert  # type: ignore[method-assign]
        record = await harness.service.add_download('alice', FILE)

        assert harness.service.get(record.id) is record
        assert len(harness.service) == 1


class TestRemovedRecords:
    """A callback that still holds a transfer that was removed changes nothing"""

    @pytest.fixture
    async def removed(self, harness: Harness, store: TransferStore) -> TransferRecord:
        record = await harness.service.add_download('alice', FILE)
        harness.service.remove(record)
        await store.flush()
        harness.events.clear()
        return record

    async def test_it_cannot_be_moved(self, harness: Harness, store: TransferStore, removed: TransferRecord):
        with pytest.raises(StaleTransferError):
            harness.service.move(removed, S.CONNECTING)

        await store.flush()
        assert removed.state is S.QUEUED
        assert harness.events == []
        assert await stored_rows(store) == {}

    async def test_it_cannot_be_saved(self, harness: Harness, store: TransferStore, removed: TransferRecord):
        with pytest.raises(StaleTransferError):
            harness.service.save(removed)

        with pytest.raises(StaleTransferError):
            await harness.service.save_durable(removed)

        assert await stored_rows(store) == {}

    async def test_it_gets_no_size(self, harness: Harness, removed: TransferRecord):
        with pytest.raises(StaleTransferError):
            harness.service.set_size(removed, 10)

        assert removed.data.size is None

    async def test_removing_it_again_is_nothing(self, harness: Harness, removed: TransferRecord):
        harness.service.remove(removed)

        assert harness.events == []

    async def test_the_record_of_an_earlier_run_is_stale_too(
        self, harness: Harness, store: TransferStore, clock: ManualClock, scope: TaskScope
    ):
        record = await harness.service.add_download('alice', FILE)
        await store.flush()

        again = Harness(store, clock, scope)
        await again.service.load()

        # Not removed, but not the record that the new run holds for it
        with pytest.raises(StaleTransferError):
            again.service.move(record, S.CONNECTING)

    async def test_a_record_that_is_removed_during_a_durable_write_stays_removed(
        self, harness: Harness, store: TransferStore
    ):
        record = await harness.service.add_download('alice', FILE)
        record.data.partial_size = 5
        writing = asyncio.ensure_future(harness.service.save_durable(record))
        await asyncio.sleep(0)
        harness.service.remove(record)

        await writing
        await store.flush()

        assert await stored_rows(store) == {}


class TestSizes:
    async def test_a_size_that_is_stored_is_set(self, harness: Harness) -> None:
        record = await harness.service.add_download('alice', FILE)

        harness.service.set_size(record, MAX_INTEGER)

        assert record.data.size == MAX_INTEGER

    @pytest.mark.parametrize('size', [-1, MAX_INTEGER + 1, 2**64 - 1])
    async def test_a_size_that_is_not_stored_is_refused(self, harness: Harness, size: int) -> None:
        record = await harness.service.add_download('alice', FILE)
        record.data.size = 5

        with pytest.raises(ValueError, match='cannot be stored'):
            harness.service.set_size(record, size)

        assert record.data.size == 5

    async def test_a_refused_move_leaves_everything_as_it_was(self, harness: Harness, store: TransferStore) -> None:
        record = await harness.service.add_download('alice', FILE)
        record.data.size = 2**63  # got in without the check
        events = len(harness.events)

        with pytest.raises(ValueError):
            harness.service.move(record, S.CONNECTING)

        assert record.state is S.QUEUED
        assert len(harness.events) == events
        assert (await stored_rows(store))[record.id].state is S.QUEUED


class TestDuplicates:
    async def two_rows(self, store: TransferStore) -> None:
        for _ in range(2):
            await store.insert(
                StoredTransfer(
                    id=0, direction=TransferDirection.DOWNLOAD, username='alice', remote_path=FILE, created_at=1.0
                )
            )

    async def test_the_survivor_takes_the_place_of_the_one_that_is_removed(
        self, store: TransferStore, clock: ManualClock, scope: TaskScope
    ) -> None:
        await self.two_rows(store)
        harness = Harness(store, clock, scope)
        await harness.service.load()
        first, second = harness.service.get(1), harness.service.get(2)
        assert first is not None and second is not None
        assert harness.service.find('alice', FILE, TransferDirection.DOWNLOAD) is first

        harness.service.remove(first)

        assert harness.service.find('alice', FILE, TransferDirection.DOWNLOAD) is second
        assert await harness.service.add_download('alice', FILE) is second

    async def test_removing_the_one_that_is_not_indexed_changes_nothing(
        self, store: TransferStore, clock: ManualClock, scope: TaskScope
    ) -> None:
        await self.two_rows(store)
        harness = Harness(store, clock, scope)
        await harness.service.load()
        first, second = harness.service.get(1), harness.service.get(2)
        assert first is not None and second is not None

        harness.service.remove(second)

        assert harness.service.find('alice', FILE, TransferDirection.DOWNLOAD) is first
        harness.service.remove(first)
        assert harness.service.find('alice', FILE, TransferDirection.DOWNLOAD) is None
        assert not harness.service._by_key


class TestMove:
    async def test_the_state_is_changed_stored_and_published(self, harness: Harness, store: TransferStore) -> None:
        record = await harness.service.add_download('alice', FILE)

        previous = harness.service.move(record, S.CONNECTING)

        assert previous is S.QUEUED
        event = harness.events[-1]
        assert isinstance(event, TransferStateChanged)
        assert (event.previous, event.snapshot.state) == (S.QUEUED, S.CONNECTING)
        assert (await stored_rows(store))[record.id].state is S.CONNECTING

    async def test_the_event_comes_after_the_change(self, harness: Harness) -> None:
        record = await harness.service.add_download('alice', FILE)

        harness.service.move(record, S.CONNECTING)
        harness.service.move(record, S.TRANSFERRING)

        assert harness.seen == [S.CONNECTING, S.TRANSFERRING]

    async def test_a_store_that_refuses_the_row_leaves_everything_as_it_was(
        self, harness: Harness, store: TransferStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = await harness.service.add_download('alice', FILE)
        events = len(harness.events)

        def refuse(row: StoredTransfer) -> None:
            raise StoreError("the queue is closed")

        monkeypatch.setattr(store, 'put', refuse)

        with pytest.raises(StoreError):
            harness.service.move(record, S.CONNECTING)

        assert record.state is S.QUEUED
        assert record.data.started_at is None
        assert len(harness.events) == events

    async def test_a_submission_that_is_refused_leaves_nothing_in_the_store(
        self, harness: Harness, store: TransferStore, database: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = await harness.service.add_download('alice', FILE)
        events = len(harness.events)

        def refuse(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("the writer is closing")

        with monkeypatch.context() as patched:
            patched.setattr(database, 'submit_nowait', refuse)
            with pytest.raises(RuntimeError):
                harness.service.move(record, S.CONNECTING)

            with pytest.raises(RuntimeError):
                harness.service.set_retry(record, RetryInfo(2, None, TransferFailure.REMOTE_REJECTED))

        assert record.state is S.QUEUED
        assert record.data.retry != RetryInfo(2, None, TransferFailure.REMOTE_REJECTED)
        assert len(harness.events) == events
        await store.flush()
        stored = (await store.load())[0]
        assert stored.state is S.QUEUED
        assert from_stored(stored).data.retry == record.data.retry

    async def test_the_row_that_is_checked_is_the_one_that_is_stored(self, harness: Harness) -> None:
        record = await harness.service.add_download('alice', FILE)
        checked: list[StoredTransfer] = []
        store: Any = harness.service._store
        original = store.check

        def check(row: StoredTransfer) -> None:
            checked.append(row)
            original(row)

        store.check = check

        harness.service.move(record, S.CONNECTING)

        assert [row.state for row in checked] == [S.CONNECTING]

    async def test_a_refused_change_does_nothing(self, harness: Harness, store: TransferStore) -> None:
        record = await harness.service.add_download('alice', FILE)
        events = len(harness.events)

        with pytest.raises(InvalidTransition):
            harness.service.move(record, S.TRANSFERRING)

        assert record.state is S.QUEUED
        assert len(harness.events) == events
        assert (await stored_rows(store))[record.id].state is S.QUEUED

    async def test_a_failure_is_stored(self, harness: Harness, store: TransferStore) -> None:
        record = await harness.service.add_download('alice', FILE)

        harness.service.move(record, S.FAILED, FAILURE)

        row = (await stored_rows(store))[record.id]
        assert (row.state, row.failure, row.failure_remote_reason, row.failure_message) == (
            S.FAILED,
            TransferFailure.REMOTE_REJECTED,
            'Banned',
            'refused',
        )

    async def test_the_time_is_that_of_the_clock(self, harness: Harness, clock: ManualClock) -> None:
        record = await harness.service.add_download('alice', FILE)
        await clock.advance(30)

        harness.service.move(record, S.ABORTED)

        assert record.data.finished_at == clock.time()
        assert record.data.created_at == clock.time() - 30

    async def test_the_latest_state_wins_in_the_store(self, harness: Harness, store: TransferStore) -> None:
        record = await harness.service.add_download('alice', FILE)

        for state in (S.CONNECTING, S.TRANSFERRING, S.QUEUED, S.CONNECTING):
            harness.service.move(record, state)

        assert (await stored_rows(store))[record.id].state is S.CONNECTING

    async def test_saving_stores_what_is_not_the_state(self, harness: Harness, store: TransferStore) -> None:
        record = await harness.service.add_download('alice', FILE)
        record.data.size = 5000
        record.data.partial_size = 5000
        record.data.incomplete_path = Path('/data/.incomplete/x')

        harness.service.save(record)

        row = (await stored_rows(store))[record.id]
        assert (row.size, row.partial_size, row.incomplete_path) == (5000, 5000, str(Path('/data/.incomplete/x')))

    async def test_a_durable_save_returns_when_it_is_stored(self, harness: Harness, store: TransferStore) -> None:
        record = await harness.service.add_download('alice', FILE)
        record.data.partial_size = 10

        await harness.service.save_durable(record)

        assert store.pending == 0
        assert [row.partial_size for row in await store.load()] == [10]


class TestRemove:
    @pytest.mark.parametrize('state', list(S))
    async def test_a_transfer_in_any_state_can_be_removed(
        self, harness: Harness, store: TransferStore, state: TransferState
    ) -> None:
        record = await harness.service.add_download('alice', FILE)
        record.data.state = state

        harness.service.remove(record)

        assert record.removed
        assert len(harness.service) == 0
        assert harness.service.find('alice', FILE, TransferDirection.DOWNLOAD) is None
        assert await stored_rows(store) == {}
        event = harness.events[-1]
        assert isinstance(event, TransferRemoved)
        assert (event.transfer_id, event.snapshot.state) == (record.id, state)

    async def test_removing_twice_is_nothing(self, harness: Harness) -> None:
        record = await harness.service.add_download('alice', FILE)
        harness.service.remove(record)
        events = len(harness.events)

        harness.service.remove(record)

        assert len(harness.events) == events

    async def test_the_same_file_can_be_asked_for_after_the_removal(self, harness: Harness) -> None:
        first = await harness.service.add_download('alice', FILE)
        harness.service.remove(first)

        second = await harness.service.add_download('alice', FILE)

        assert second is not first
        assert harness.service.get(second.id) is second

    async def test_an_id_is_not_used_again(self, harness: Harness, store: TransferStore) -> None:
        # The newest row is the one whose id a table without AUTOINCREMENT
        # would hand out again
        first = await harness.service.add_download('alice', FILE)
        second = await harness.service.add_download('alice', FILE + '2')
        harness.service.remove(second)
        await store.flush()

        third = await harness.service.add_download('alice', FILE + '3')

        assert third.id not in {first.id, second.id}
        assert third.id > second.id

    async def test_an_id_is_not_used_again_after_a_restart(
        self, store: TransferStore, clock: ManualClock, scope: TaskScope
    ) -> None:
        one = Harness(store, clock, scope)
        first = await one.service.add_download('alice', FILE)
        one.service.remove(first)
        await store.flush()

        two = Harness(store, clock, scope)
        await two.service.load()
        second = await two.service.add_download('alice', FILE)

        assert second.id > first.id


class TestLoad:
    async def test_what_was_stored_comes_back(
        self, harness: Harness, store: TransferStore, clock: ManualClock, scope: TaskScope
    ) -> None:
        record = await harness.service.add_download('alice', FILE, layout_dir='alice')
        record.data.size = 900
        record.data.partial_size = 900
        record.data.incomplete_path = Path('/data/.incomplete/x')
        harness.service.move(record, S.FAILED, FAILURE)
        await store.flush()

        again = Harness(store, clock, scope)
        await again.service.load()

        loaded = again.service.get(record.id)
        assert loaded is not None and loaded is not record
        assert (loaded.state, loaded.data.size, loaded.data.partial_size) == (S.FAILED, 900, 900)
        assert loaded.data.incomplete_path == Path('/data/.incomplete/x')
        assert loaded.data.failure == FAILURE
        assert loaded.data.layout_dir == 'alice'
        assert again.service.find('alice', FILE, TransferDirection.DOWNLOAD) is loaded

    async def test_loading_announces_nothing(
        self, harness: Harness, store: TransferStore, clock: ManualClock, scope: TaskScope
    ) -> None:
        await harness.service.add_download('alice', FILE)
        await store.flush()

        again = Harness(store, clock, scope)
        await again.service.load()

        assert again.events == []

    @pytest.mark.parametrize('state', [S.CONNECTING, S.TRANSFERRING])
    async def test_a_try_that_was_in_progress_is_over(
        self, harness: Harness, store: TransferStore, clock: ManualClock, scope: TaskScope, state: TransferState
    ) -> None:
        record = await harness.service.add_download('alice', FILE)
        harness.service.move(record, S.CONNECTING)
        if state is S.TRANSFERRING:
            harness.service.move(record, S.TRANSFERRING)
        await store.flush()

        again = Harness(store, clock, scope)
        await again.service.load()

        loaded = again.service.get(record.id)
        assert loaded is not None
        assert loaded.state is S.QUEUED
        assert loaded.activity.queue is not None
        await store.flush()
        assert (await stored_rows(store))[record.id].state is S.QUEUED

    @pytest.mark.parametrize('state', [S.QUEUED, S.PAUSED, S.COMPLETE, S.FAILED, S.ABORTED])
    async def test_the_other_states_stay(
        self, harness: Harness, store: TransferStore, clock: ManualClock, scope: TaskScope, state: TransferState
    ) -> None:
        record = await harness.service.add_download('alice', FILE)
        record.data.state = state
        harness.service.save(record)
        await store.flush()

        again = Harness(store, clock, scope)
        await again.service.load()

        loaded = again.service.get(record.id)
        assert loaded is not None and loaded.state is state

    async def test_two_rows_for_one_file_are_both_kept(
        self, store: TransferStore, clock: ManualClock, scope: TaskScope, caplog: pytest.LogCaptureFixture
    ) -> None:
        for _ in range(2):
            await store.insert(
                StoredTransfer(
                    id=0, direction=TransferDirection.DOWNLOAD, username='alice', remote_path=FILE, created_at=1.0
                )
            )

        harness = Harness(store, clock, scope)
        await harness.service.load()

        assert len(harness.service) == 2
        assert 'duplicate transfer' in caplog.text


def stored_data(**changes: Any) -> TransferData:
    fields: dict[str, Any] = {
        'id': TransferId(3),
        'direction': TransferDirection.DOWNLOAD,
        'username': 'alice',
        'remote_path': FILE,
        'created_at': 1000.0,
    }
    fields.update(changes)
    return TransferData(**fields)


def test_a_complete_transfer_has_received_all_of_it_after_the_trip_through_a_row() -> None:
    row = to_stored(stored_data(state=S.COMPLETE, size=300, local_path=Path('/c/d')))

    assert from_stored(row).activity.bytes_transferred == 300


def test_what_is_not_over_has_no_count_after_the_trip_through_a_row() -> None:
    row = to_stored(stored_data(state=S.PAUSED, size=300))

    assert from_stored(row).activity.bytes_transferred == 0


def test_a_record_survives_the_trip_through_a_row() -> None:
    data = stored_data(
        state=S.FAILED,
        size=10,
        failure=FAILURE,
        retry=RetryInfo(attempts=2, next_attempt_at=datetime(2026, 1, 1, tzinfo=timezone.utc)),
        started_at=1100.0,
        finished_at=1200.0,
        incomplete_path=Path('/a/b'),
        partial_size=10,
        finalisation='{"x": 1}',
        local_path=Path('/c/d'),
        layout_dir='album',
        directory_override='d',
        filename_override='f',
    )

    again = from_stored(to_stored(data)).data

    for name in TransferData.__slots__:
        assert getattr(again, name) == getattr(data, name), name


class TestFollowing:
    async def test_the_user_is_followed_once_for_each_unfinished_transfer(self, harness: Harness):
        first = await harness.service.add_download('alice', 'a')
        await harness.service.add_download('alice', 'b')
        assert harness.users.followed == {'alice': 2}

        harness.service.move(first, S.ABORTED)

        assert harness.users.followed == {'alice': 1}

    async def test_a_transfer_that_is_over_is_not_followed_and_removing_it_changes_nothing(self, harness: Harness):
        record = await harness.service.add_download('alice', FILE)
        harness.service.move(record, S.ABORTED)
        assert harness.users.followed == {}

        harness.service.remove(record)

        assert harness.users.followed == {}

    async def test_removing_a_transfer_that_is_not_over_ends_the_following(self, harness: Harness):
        record = await harness.service.add_download('alice', FILE)

        harness.service.remove(record)

        assert harness.users.followed == {}

    async def test_starting_over_follows_again(self, harness: Harness):
        record = await harness.service.add_download('alice', FILE)
        harness.service.move(record, S.ABORTED)

        harness.service.move(record, S.QUEUED)

        assert harness.users.followed == {'alice': 1}

    async def test_every_state_move_keeps_one_reason_for_a_transfer_that_is_not_over(self, harness: Harness):
        record = await harness.service.add_download('alice', FILE)

        for to in (S.CONNECTING, S.TRANSFERRING, S.PAUSED, S.QUEUED, S.CONNECTING, S.QUEUED):
            harness.service.move(record, to)
            assert harness.users.followed == {'alice': 1}, to

    async def test_loaded_transfers_are_followed(self, store: TransferStore, clock: ManualClock, scope: TaskScope):
        first = Harness(store, clock, scope)
        await first.service.add_download('alice', 'a')
        done = await first.service.add_download('bob', 'b')
        first.service.move(done, S.ABORTED)
        await store.flush()

        again = Harness(store, clock, scope)
        await again.service.load()

        assert again.users.followed == {'alice': 1}

    async def test_the_transfers_of_a_user_that_are_not_over_are_found_by_user(self, harness: Harness):
        first = await harness.service.add_download('alice', 'a')
        second = await harness.service.add_download('alice', 'b')
        other = await harness.service.add_download('bob', 'c')
        harness.service.move(second, S.ABORTED)

        assert harness.service.unfinished('alice') == [first]
        assert harness.service.unfinished('bob') == [other]
        assert harness.service.unfinished('carol') == []


class TestCompleteDownload:
    async def test_a_recovered_completion_counts_all_of_the_size(self, harness: Harness) -> None:
        record = await harness.service.add_download('alice', FILE)
        harness.service.set_size(record, 300)
        harness.service.move(record, S.PAUSED)
        assert record.activity.bytes_transferred == 0

        await harness.service.complete_download(record, Path('/music/x.flac'), recovering=True)

        assert record.state is S.COMPLETE
        assert harness.service.snapshot(record).bytes_transferred == 300


class TestAddedAndSetters:
    async def test_the_creation_is_told_after_the_event(
        self, store: TransferStore, clock: ManualClock, scope: TaskScope
    ):
        order: list[str] = []
        service = TransferService(store, lambda event: order.append(type(event).__name__), clock, scope, FakeUsers())

        record = await service.add_download('alice', FILE, created=lambda record: order.append(f'created {record.id}'))

        assert order == ['TransferAdded', f'created {record.id}']

    async def test_the_creation_is_told_once_for_two_callers(self, harness: Harness):
        created: list[int] = []

        first, second = await asyncio.gather(
            harness.service.add_download('alice', FILE, created=lambda record: created.append(record.id)),
            harness.service.add_download('alice', FILE, created=lambda record: created.append(record.id)),
        )

        assert first is second
        assert created == [first.id]

    async def test_a_download_that_exists_is_not_created_again(self, harness: Harness):
        record = await harness.service.add_download('alice', FILE)
        created: list[int] = []

        again = await harness.service.add_download('alice', FILE, created=lambda record: created.append(record.id))

        assert again is record
        assert created == []

    async def test_the_setters_change_the_record(self, store: TransferStore, clock: ManualClock, scope: TaskScope):
        service = TransferService(store, lambda event: None, clock, scope, FakeUsers())
        record = await service.add_download('alice', FILE)

        service.set_partial(record, Path('/incomplete/x'), 100, 40)
        service.add_progress(record, 10)

        assert (record.data.incomplete_path, record.data.partial_size, record.activity.bytes_transferred) == (
            Path('/incomplete/x'),
            100,
            50,
        )

    async def test_a_record_that_is_gone_is_refused(self, store: TransferStore, clock: ManualClock, scope: TaskScope):
        service = TransferService(store, lambda event: None, clock, scope, FakeUsers())
        record = await service.add_download('alice', FILE)
        service.remove(record)

        with pytest.raises(StaleTransferError):
            service.add_progress(record, 1)


class TestLog:
    """What a transfer says in the log, and for whom"""

    @staticmethod
    def said(caplog: pytest.LogCaptureFixture) -> tuple[int, str]:
        return caplog.records[-1].levelno, caplog.records[-1].getMessage()

    @pytest.fixture(autouse=True)
    def everything(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG, logger='aioslsk')

    async def test_a_download_from_start_to_end(self, harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
        record = await harness.service.add_download('alice', 'music\\song.mp3')
        name = f'download {record.id} of music\\song.mp3 from alice'
        assert self.said(caplog) == (logging.DEBUG, f'{name} : added')

        harness.service.move(record, S.CONNECTING)
        assert self.said(caplog) == (logging.DEBUG, f'{name} : state changed to connecting (was queued)')

        harness.service.set_size(record, 900)
        harness.service.move(record, S.TRANSFERRING)
        assert self.said(caplog) == (logging.INFO, f'{name} : started (offset 0 of 900 bytes)')

        retry = RetryInfo(attempts=2, last_failure=TransferFailure.INTERRUPTED)
        harness.service.move(record, S.QUEUED, retry=retry)
        assert self.said(caplog) == (logging.DEBUG, f'{name} : requeued after 2 attempts : interrupted')

        await harness.service.complete_download(record, None)
        assert self.said(caplog) == (logging.INFO, f'{name} : completed (900 bytes)')

        harness.service.remove(record)
        assert self.said(caplog) == (logging.DEBUG, f'{name} : removed')

    @pytest.mark.parametrize(
        ('failure', 'level', 'why'),
        [
            (FAILURE, logging.INFO, 'refused : Banned'),
            (FailureInfo(TransferFailure.REMOTE_REJECTED, 'Banned', 'refused : Banned'), logging.INFO, 'refused : Banned'),
            (FailureInfo(TransferFailure.INTERRUPTED), logging.INFO, 'interrupted'),
            (FailureInfo(TransferFailure.INSUFFICIENT_SPACE, None, 'the disk is full'), logging.WARNING, 'the disk is full'),
            (FailureInfo(TransferFailure.REMOTE_REJECTED, 'a\nb', 'no'), logging.INFO, 'no : a\ufffdb'),
        ],
    )
    async def test_only_what_the_user_can_solve_is_a_warning(
        self, harness: Harness, caplog: pytest.LogCaptureFixture, failure: FailureInfo, level: int, why: str
    ) -> None:
        record = await harness.service.add_download('alice', FILE)

        harness.service.move(record, S.FAILED, failure)

        assert self.said(caplog) == (level, f'{record} : failed : {why}')

    async def test_a_name_cannot_look_like_another_line(self, harness: Harness) -> None:
        record = await harness.service.add_download('alice', 'a\n[ERROR] b')

        assert str(record) == f'download {record.id} of a\ufffd[ERROR] b from alice'
