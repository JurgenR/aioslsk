"""The uploads that wait for a slot, and which of them is next

Every user has a line of files and only the first one of a line can be next, so
picking one looks at the users that wait and not at the files. The rank of an
upload is asked for when it matters and never kept
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
import itertools

from ...._model.hooks import UploadRequest
from ...._util.clock import Clock
from ..record import TransferRecord

__all__ = ['UploadQueue']

MAX_PLACES_AGE: float = 30.0
"""Seconds that the places are used for. What a policy ranks by can change
without anybody telling
"""


@dataclass(slots=True)
class _Line:
    """The files that one user waits for"""

    waiting: OrderedDict[int, tuple[TransferRecord, int]] = field(default_factory=OrderedDict)
    """In the order of their turns. Only the first can start, and no other file
    of the user passes it before its outcome is known
    """
    size: int = 0


@dataclass(slots=True)
class _Pending:
    """The files of one user that are being stored for the first time"""

    requests: dict[str, UploadRequest] = field(default_factory=dict)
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
        self._pending: dict[str, _Pending] = {}
        self._pending_count = 0
        self._turns: dict[int, int] = {}
        """When each upload came, of those that wait and those being sent"""
        self._counter: itertools.count[int] = itertools.count(1)
        self._places: dict[int, int] | None = None
        self._places_at: float = 0.0

    def __len__(self) -> int:
        return self._count

    def __iter__(self) -> Iterator[TransferRecord]:
        return iter([record for line in self._lines.values() for record, _ in line.waiting.values()])

    @property
    def occupied(self) -> int:
        """The places that are taken, also by files that are still being stored"""
        return self._count + self._pending_count

    def usage(self, username: str) -> tuple[int, int]:
        """How many files of a user count for the limits, and their size"""
        count, size = self.of(username)
        pending = self._pending.get(username)
        if pending is None:
            return count, size

        return count + len(pending.requests), size + pending.size

    def pending(self, username: str, path: str) -> UploadRequest | None:
        """The request of an upload that is being stored"""
        pending = self._pending.get(username)
        return None if pending is None else pending.requests.get(path)

    def reserve(self, request: UploadRequest) -> None:
        """Keep a place for an upload that is being stored"""
        pending = self._pending.setdefault(request.username, _Pending())
        assert request.remote_path not in pending.requests
        pending.requests[request.remote_path] = request
        pending.size += request.size
        self._pending_count += 1

    def release(self, request: UploadRequest) -> None:
        """Give the place of a request back. Nothing happens when there is a newer
        request for the same file
        """
        pending = self._pending.get(request.username)
        if pending is None or pending.requests.get(request.remote_path) is not request:
            return

        del pending.requests[request.remote_path]
        pending.size -= request.size
        self._pending_count -= 1
        if not pending.requests:
            del self._pending[request.username]

    def add(self, record: TransferRecord) -> None:
        # It is stored: the place that was kept for it is its own now
        pending = self.pending(record.username, record.remote_path)
        if pending is not None:
            self.release(pending)

        line = self._lines.setdefault(record.username, _Line())
        if record.id in line.waiting:
            return

        turn = self._turns.get(record.id)
        if turn is None:
            self._turns[record.id] = next(self._counter)

        size = record.data.size or 0
        line.waiting[record.id] = (record, size)
        line.size += size
        self._count += 1
        if turn is not None:
            # It was here before, and goes back to the front of its line
            line.waiting.move_to_end(record.id, last=False)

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
        transfer_id = next(iter(line.waiting))
        return self._turns[transfer_id], line.waiting[transfer_id][0]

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
