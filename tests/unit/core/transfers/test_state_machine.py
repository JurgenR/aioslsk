"""The transfers over a random series of operations, with restarts in it

Hypothesis picks operations: ask for a download, change a state (allowed or
not), remove a transfer, stop and load from the store again. After each of them
the service has to agree with the table, with the store and with the ids that
were given out
"""

import asyncio
from dataclasses import replace

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule
import pytest

from aioslsk._core.transfers.record import ACTIVE, TransferRecord
from aioslsk._core.transfers.service import StaleTransferError, TransferService, to_stored
from aioslsk._model.enums import TransferDirection, TransferFailure, TransferState
from aioslsk._model.events import Event, TransferAdded, TransferRemoved, TransferStateChanged
from aioslsk._model.transfers import FailureInfo
from aioslsk._store.transfer_store import MAX_INTEGER, StoredTransfer, TransferStore
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.test_record import ALLOWED

S = TransferState
USERS = ('alice', 'bob')
FILES = ('@@a\\one.flac', '@@a\\two.flac', '@@b\\three.mp3')
FAILURE = FailureInfo(TransferFailure.INTERRUPTED, None, 'gone')


class MemoryStore:
    """The part of the transfer store that the service uses, kept in a dict

    Ids go up and are not given out again, as with ``AUTOINCREMENT``
    """

    def __init__(self) -> None:
        self.rows: dict[int, StoredTransfer] = {}
        self.last_id: int = 0

    check = staticmethod(TransferStore.check)

    async def insert(self, transfer: StoredTransfer) -> StoredTransfer:
        self.last_id += 1
        row = replace(transfer, id=self.last_id)
        self.rows[row.id] = row
        return row

    async def load(self) -> list[StoredTransfer]:
        return sorted(self.rows.values(), key=lambda row: row.id)

    def put(self, transfer: StoredTransfer) -> None:
        assert transfer.id in self.rows, "a transfer that is not stored was written"
        self.rows[transfer.id] = transfer

    def delete(self, transfer_id: int) -> None:
        del self.rows[transfer_id]

    async def write_through(self, transfer: StoredTransfer) -> None:
        self.put(transfer)


class TransferMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.loop.set_debug(True)
        self.clock = ManualClock()
        self.scope = TaskScope('machine', strict=True, clock=self.clock)
        self.store = MemoryStore()
        self.events: list[Event] = []
        self.moves: list[tuple[S, S]] = []
        self.issued: set[int] = set()
        self.removed: set[int] = set()
        self.stale: list[TransferRecord] = []
        """Records that a late callback can still hold: removed, or of a run
        that was stopped
        """
        self.service = self._start()

    def _start(self) -> TransferService:
        service = TransferService(
            self.store,  # type: ignore[arg-type]
            self.events.append,
            self.clock,
            self.scope,
            strict=True,
        )
        service.changed.connect(lambda record, previous: self.moves.append((previous, record.state)))
        return service

    def run(self, coro):  # type: ignore[no-untyped-def]
        return self.loop.run_until_complete(coro)

    def teardown(self) -> None:
        self.run(self.scope.close(timeout=1))
        self.loop.close()

    # The operations

    @initialize()
    def begin(self) -> None:
        self.run(self.service.load())

    @rule(user=st.sampled_from(USERS), path=st.sampled_from(FILES))
    def ask_for_a_download(self, user: str, path: str) -> None:
        existing = self.service.find(user, path, TransferDirection.DOWNLOAD)
        before = len(self.events)

        record = self.run(self.service.add_download(user, path))

        if existing is not None:
            assert record is existing
            assert len(self.events) == before, "asking again announced something"

        else:
            assert record.id not in self.issued, f"id {record.id} was given out before"
            assert record.state is S.QUEUED
            assert isinstance(self.events[-1], TransferAdded)

        self.issued.add(record.id)

    @precondition(lambda self: len(self.service) > 0)
    @rule(index=st.integers(min_value=0), to=st.sampled_from(list(S)))
    def change_the_state(self, index: int, to: S) -> None:
        record = self._pick(index)
        previous = record.state
        failure = FAILURE if to is S.FAILED else None
        moves = len(self.moves)

        if (previous, to) in ALLOWED:
            assert self.service.move(record, to, failure) is previous
            assert record.state is to
            assert self.moves[moves:] == [(previous, to)]
            event = self.events[-1]
            assert isinstance(event, TransferStateChanged)
            assert (event.previous, event.snapshot.state) == (previous, to)

        else:
            with pytest.raises(Exception, match='cannot go from'):
                self.service.move(record, to, failure)

            assert record.state is previous
            assert len(self.moves) == moves

    @precondition(lambda self: len(self.service) > 0)
    @rule(index=st.integers(min_value=0), size=st.integers(min_value=0, max_value=2**64))
    def learn_the_size(self, index: int, size: int) -> None:
        record = self._pick(index)
        before = record.size

        if size <= MAX_INTEGER:
            self.service.set_size(record, size)
            record.partial_size = size
            self.service.save(record)

        else:
            with pytest.raises(ValueError):
                self.service.set_size(record, size)

            assert record.size == before

    @precondition(lambda self: len(self.service) > 0)
    @rule(index=st.integers(min_value=0))
    def remove(self, index: int) -> None:
        record = self._pick(index)

        self.service.remove(record)

        assert record.removed
        assert isinstance(self.events[-1], TransferRemoved)
        self.removed.add(record.id)
        self.stale.append(record)

    @precondition(lambda self: len(self.stale) > 0)
    @rule(
        index=st.integers(min_value=0),
        to=st.sampled_from(list(S)),
        action=st.sampled_from(['move', 'save', 'durable', 'size']),
    )
    def use_a_stale_record(self, index: int, to: S, action: str) -> None:
        """Whatever a late callback does with it changes nothing"""
        record = self.stale[index % len(self.stale)]
        state, events, moves = record.state, len(self.events), len(self.moves)

        with pytest.raises(StaleTransferError):
            if action == 'move':
                self.service.move(record, to, FAILURE if to is S.FAILED else None)
            elif action == 'save':
                self.service.save(record)
            elif action == 'durable':
                self.run(self.service.save_durable(record))
            else:
                self.service.set_size(record, 10)

        assert record.state is state
        assert len(self.events) == events
        assert len(self.moves) == moves

    @rule()
    def restart(self) -> None:
        before = {record.id: record.state for record in self.service}
        self.stale.extend(self.service)

        self.service = self._start()
        self.run(self.service.load())

        assert {record.id for record in self.service} == set(before)
        for record in self.service:
            expected = S.QUEUED if before[record.id] in ACTIVE else before[record.id]
            assert record.state is expected

    def _pick(self, index: int) -> TransferRecord:
        records = list(self.service)
        return records[index % len(records)]

    # What holds after every operation

    @invariant()
    def only_the_table_was_used(self) -> None:
        assert all(move in ALLOWED for move in self.moves)

    @invariant()
    def the_store_agrees(self) -> None:
        assert {record.id for record in self.service} == set(self.store.rows)
        for record in self.service:
            assert self.store.rows[record.id] == to_stored(record)

    @invariant()
    def a_file_has_one_transfer(self) -> None:
        keys = [record.key for record in self.service]
        assert len(keys) == len(set(keys))
        for record in self.service:
            assert self.service.find(*record.key) is record

    @invariant()
    def a_removed_id_does_not_come_back(self) -> None:
        assert not self.removed & {record.id for record in self.service}

    @invariant()
    def a_transfer_that_waits_has_a_queue(self) -> None:
        for record in self.service:
            assert (record.queue is not None) == (record.state is S.QUEUED)
            assert (record.failure is not None) == (record.state is S.FAILED)


TestTransfers = TransferMachine.TestCase
TestTransfers.settings = settings(max_examples=60, stateful_step_count=40, deadline=None)
