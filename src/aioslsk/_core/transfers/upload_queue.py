"""The uploads that wait for a slot, and which of them is next

Every user has a line of files and only the first one of a line can be next, so
picking one looks at the users that wait and not at the files. The rank of an
upload is asked for when it matters and never kept
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
import heapq
import itertools

from ..._util.clock import Clock
from .record import TransferRecord

__all__ = ['UploadQueue']

MAX_PLACES_AGE: float = 30.0
"""Seconds that the places are used for. What a policy ranks by can change
without anybody telling
"""


@dataclass(slots=True)
class _Line:
    """The files that one user waits for"""

    waiting: dict[int, tuple[TransferRecord, int]] = field(default_factory=dict)
    """The uploads and their sizes, by id"""
    order: list[tuple[int, int]] = field(default_factory=list)
    """A heap of turns and ids, also of uploads that do not wait any more"""
    ordered: set[tuple[int, int]] = field(default_factory=set)
    """What is in the heap: an upload that waits again can still be there"""
    size: int = 0


class UploadQueue:
    """The uploads that are ``QUEUED``

    An upload that fails and waits again keeps its turn, so a user who could
    not be reached for a moment does not go to the end of the line

    :param rank: the highest goes first, for the same rank the first that came
    """

    def __init__(self, rank: Callable[[TransferRecord], int], clock: Clock) -> None:
        self._rank: Callable[[TransferRecord], int] = rank
        self._clock: Clock = clock
        self._lines: dict[str, _Line] = {}
        self._count: int = 0
        self._turns: dict[int, int] = {}
        """When each upload came, of those that wait and those being sent"""
        self._counter: itertools.count[int] = itertools.count(1)
        self._places: dict[int, int] | None = None
        self._places_at: float = 0.0

    def __len__(self) -> int:
        return self._count

    def __iter__(self) -> Iterator[TransferRecord]:
        return iter([record for line in self._lines.values() for record, _ in line.waiting.values()])

    def add(self, record: TransferRecord) -> None:
        line = self._lines.setdefault(record.username, _Line())
        if record.id in line.waiting:
            return

        turn = self._turns.get(record.id)
        if turn is None:
            turn = self._turns[record.id] = next(self._counter)

        size = record.data.size or 0
        line.waiting[record.id] = (record, size)
        line.size += size
        self._count += 1
        if (turn, record.id) not in line.ordered:
            line.ordered.add((turn, record.id))
            heapq.heappush(line.order, (turn, record.id))

        self.invalidate()

    def take(self, record: TransferRecord) -> None:
        """The upload does not wait now, and keeps its turn in case it will"""
        line = self._lines.get(record.username)
        entry = None if line is None else line.waiting.pop(record.id, None)
        if line is None or entry is None:
            return

        line.size -= entry[1]
        self._count -= 1
        if not line.waiting:
            del self._lines[record.username]

        self.invalidate()

    def forget(self, record: TransferRecord) -> None:
        """The upload is over: when it is asked for again it is a new one"""
        self.take(record)
        self._turns.pop(record.id, None)

    def of(self, username: str) -> tuple[int, int]:
        """How many files a user waits for, and their size together"""
        line = self._lines.get(username)
        return (0, 0) if line is None else (len(line.waiting), line.size)

    def first(self, username: str) -> TransferRecord | None:
        """The upload of a user whose turn is first"""
        line = self._lines.get(username)
        return None if line is None else self._first(line)[1]

    def _first(self, line: _Line) -> tuple[int, TransferRecord]:
        while True:
            turn, transfer_id = line.order[0]
            entry = line.waiting.get(transfer_id)
            if entry is not None and self._turns.get(transfer_id) == turn:
                return turn, entry[0]

            line.ordered.discard(heapq.heappop(line.order))

    def select(self, can_start: Callable[[TransferRecord], bool]) -> TransferRecord | None:
        """The upload that goes next, ``None`` when no user can be served"""
        best: tuple[int, int] | None = None
        chosen: TransferRecord | None = None
        for line in self._lines.values():
            turn, record = self._first(line)
            if not can_start(record):
                continue

            key = (-self._rank(record), turn)
            if best is None or key < best:
                best, chosen = key, record

        return chosen

    def invalidate(self) -> None:
        """Something changed that the places depend on"""
        self._places = None

    def place(self, record: TransferRecord) -> int | None:
        """The place of an upload in the queue, 1 is next. This is an estimate:
        the ranks can change before it is its turn, and a user who is not there
        is passed over
        """
        now = self._clock.monotonic()
        if self._places is None or now - self._places_at > MAX_PLACES_AGE:
            keys = []
            for line in self._lines.values():
                rank = self._rank(self._first(line)[1])
                keys += [(-rank, self._turns[transfer_id], transfer_id) for transfer_id in line.waiting]

            keys.sort()
            self._places = {transfer_id: place for place, (_, _, transfer_id) in enumerate(keys, start=1)}
            self._places_at = now

        return self._places.get(record.id)
