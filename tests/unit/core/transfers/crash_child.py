"""A process that finalises a download and is killed at a named point

Run by ``test_crash_recovery.py``: the arguments are the data directory, the
point, the kind of finalisation and whether the target is on another file
system. The process exits with ``CRASHED`` at the point, and with ``0`` when
the point is never reached
"""

import asyncio
from pathlib import Path
import sys

from aioslsk._core.transfers.downloads.destination import DestinationPlanner
from aioslsk._util.fileops import FileOps
from tests.unit.core.transfers.helpers import FakeUsers, make_controller
from aioslsk._core.transfers.record import snapshot_of
from aioslsk._core.transfers.service import TransferService
from aioslsk._core.storage.filesystem import FileSystemDownloadStorage
from aioslsk._model.config import DownloadConfig, TransferConfig
from aioslsk._model.enums import TransferState
from aioslsk._store.db import Database
from aioslsk._store.transfer_store import TransferStore
from aioslsk._util.clock import SystemClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.crash_support import DATA, INSTALL, REMOTE, CrashOps, storage_arguments

CRASHED = 77


async def main(root: Path, point: str, kind: str, across: bool) -> None:
    config = DownloadConfig(directory=root / 'downloads', min_free_space=0)
    view = ConfigView.fixed(config)
    database = Database(ConfigView.fixed(root / 'data'))
    await database.open()
    scope = TaskScope('crash-child')
    service = TransferService(TransferStore(database), lambda event: None, SystemClock(), scope, FakeUsers())

    ops: FileOps = CrashOps(point, kind=kind, across=across, code=CRASHED)
    storage = FileSystemDownloadStorage(view, INSTALL, ops=ops, **storage_arguments(kind))
    controller = make_controller(
        service,
        storage,
        DestinationPlanner(view),
        ConfigView.fixed(TransferConfig(download=config)),
        scope,
        SystemClock(),
    )

    record = await service.add_download('alice', REMOTE)
    service.move(record, TransferState.CONNECTING)
    service.move(record, TransferState.TRANSFERRING)
    writer = await storage.open_partial(snapshot_of(record), len(DATA), resume=False)
    await writer.write(DATA)
    await writer.close()
    service.set_size(record, len(DATA))
    service.set_partial(record, writer.incomplete_path, len(DATA), len(DATA))
    await service.save_durable(record)

    if (root / 'taken').exists():
        target = root / 'downloads' / 'track.flac'
        target.write_bytes((root / 'taken').read_bytes())

    await controller.downloads.finalise(record)

    # The point was never reached
    await storage.close()
    await scope.close(5)
    await database.close()


if __name__ == '__main__':
    asyncio.run(main(Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4] == 'across'))
