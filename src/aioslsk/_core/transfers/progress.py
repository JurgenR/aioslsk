"""Speed and progress of the transfers that are moving bytes

Once per interval the reporter measures what each transfer received since the
last look, smooths its speed, and publishes the transfers that moved. It only
runs while a transfer is receiving, an idle client has no timer for it, and
its work is for the transfers that receive, not for all that are stored
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging

from ..._model.config import DEFAULT_PROGRESS_INTERVAL
from ..._model.enums import TransferState
from ..._model.events import Event, TransfersProgressed
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope
from ..._util.timers import BackgroundTask
from .record import TransferRecord
from .service import StaleTransferError, TransferService

__all__ = ['ProgressReporter', 'merge_progress']

logger = logging.getLogger(__name__)

SPEED_WEIGHT: float = 0.5
"""How much the last interval counts in the smoothed speed"""
SPEED_FLOOR: float = 1.0
"""A smoothed speed below this many bytes per second is none"""


@dataclass(slots=True)
class _Sample:
    """What was seen of a transfer at the last look"""

    received: int
    at: float


def merge_progress(queued: Event, new: Event) -> Event:
    """The sum of two ``TransfersProgressed``: the newest snapshot of every
    transfer that is in either of them
    """
    assert isinstance(queued, TransfersProgressed) and isinstance(new, TransfersProgressed)
    latest = {snapshot.id: snapshot for snapshot in queued.updates}
    latest.update({snapshot.id: snapshot for snapshot in new.updates})
    return TransfersProgressed(tuple(latest[transfer_id] for transfer_id in sorted(latest)))


class ProgressReporter:
    """Measures the speed of the transfers and publishes their progress

    :param interval: seconds between two looks, read when it is used. At 0 or
        less nothing is published, the speed is still measured
    """

    def __init__(
        self,
        service: TransferService,
        publish: Callable[[Event], None],
        interval: ConfigView[float],
        scope: TaskScope,
        clock: Clock,
    ) -> None:
        self._service: TransferService = service
        self._publish: Callable[[Event], None] = publish
        self._interval: ConfigView[float] = interval
        self._clock: Clock = clock
        self._seen: dict[int, _Sample] = {}
        """The transfers that receive, and what was seen of them last"""
        self._enabled: bool = False
        self._task: BackgroundTask = BackgroundTask(
            scope, self._seconds, self._tick, name='transfers/progress', preempt_wait=True
        )

    def start(self) -> None:
        """Allow the reporter to run, it does when a transfer is receiving"""
        self._enabled = True
        for record in self._service:
            self._begin(record)

    def stop(self) -> None:
        self._enabled = False
        self._task.cancel()
        self._seen.clear()

    def moved(self, record: TransferRecord) -> None:
        """The controller changed the state of a transfer: one that receives
        is measured from now on, any other is not
        """
        if not self._enabled:
            return

        if record.state is TransferState.TRANSFERRING:
            self._begin(record)

        elif record.id in self._seen:
            del self._seen[record.id]

    def forget(self, record: TransferRecord) -> None:
        """The transfer is removed"""
        self._seen.pop(record.id, None)

    def _begin(self, record: TransferRecord) -> None:
        """Measure from now on, the first interval counts"""
        if record.state is TransferState.TRANSFERRING and record.id not in self._seen:
            self._seen[record.id] = _Sample(record.activity.bytes_transferred, self._clock.monotonic())
            self._task.start()

    def _seconds(self) -> float:
        interval = self._interval()
        return interval if interval > 0 else DEFAULT_PROGRESS_INTERVAL

    async def _tick(self) -> None:
        now = self._clock.monotonic()
        updates = []
        for transfer_id in sorted(self._seen):
            record = self._service.get(transfer_id)
            if record is None or record.state is not TransferState.TRANSFERRING:
                del self._seen[transfer_id]
            elif self._look(record, now):
                updates.append(self._service.snapshot(record))

        if not self._seen:
            self._task.cancel()
            return

        if updates and self._interval() > 0:
            self._publish(TransfersProgressed(tuple(updates)))

    def _look(self, record: TransferRecord, now: float) -> bool:
        """Measure one transfer, whether it moved bytes since the last look"""
        previous = self._seen[record.id]
        self._seen[record.id] = _Sample(record.activity.bytes_transferred, now)
        if now <= previous.at:
            return False

        moved = record.activity.bytes_transferred - previous.received
        speed = SPEED_WEIGHT * (max(moved, 0) / (now - previous.at)) + (1 - SPEED_WEIGHT) * record.activity.speed
        try:
            self._service.set_speed(record, speed if speed >= SPEED_FLOOR else 0.0)

        except StaleTransferError:
            return False

        return moved > 0
