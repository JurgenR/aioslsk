"""A process that is killed while it finalises a download

The child process takes a download as far as the named point and exits there
without running anything else: no ``finally``, no flushing. This process then
opens the same data directory and does what the client does at a start
"""

from collections.abc import Callable
from pathlib import Path
import subprocess
import sys

import pytest

from aioslsk._core.transfers.downloads.destination import DestinationPlanner
from aioslsk._core.transfers.downloads.finisher import StorageFinisher
from aioslsk._core.transfers.service import TransferService
from aioslsk._core.storage.filesystem import FileSystemDownloadStorage
from aioslsk._model.config import DownloadConfig, TransferConfig
from aioslsk._model.enums import TransferState
from aioslsk._store.db import Database
from aioslsk._store.transfer_store import TransferStore
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from tests.unit.core.transfers.helpers import FakeUsers, make_controller
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.crash_support import DATA, INSTALL, KINDS, POINTS, CrashOps, storage_arguments

CRASHED = 77
CHILD = Path(__file__).with_name('crash_child.py')
CASES = [(kind, point) for kind in KINDS for point in POINTS[kind]]


@pytest.fixture
def run_child(tmp_path: Path) -> Callable[[str, str, bool, bool], subprocess.CompletedProcess[str]]:
    def run(kind: str, point: str, across: bool, taken: bool) -> subprocess.CompletedProcess[str]:
        if taken:
            (tmp_path / 'taken').write_bytes(b'someone else')

        # ``-m`` so that the tests package is found
        return subprocess.run(
            [sys.executable, '-m', 'tests.unit.core.transfers.crash_child', str(tmp_path), point, kind,
             'across' if across else 'same'],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=Path(__file__).parents[4],
        )  # fmt: skip

    return run


async def start_again(
    root: Path, clock: ManualClock, scope: TaskScope, kind: str, across: bool
) -> tuple[Database, TransferService, StorageFinisher, FileSystemDownloadStorage]:
    """What the client does at a start: load, recover, clean up"""
    config = DownloadConfig(directory=root / 'downloads', min_free_space=0)
    view = ConfigView.fixed(config)
    database = Database(ConfigView.fixed(root / 'data'))
    await database.open()
    service = TransferService(TransferStore(database), lambda event: None, clock, scope, FakeUsers())
    await service.load()
    # The same file system as the child had, without a point to stop at
    ops = CrashOps('', kind=kind, across=across, code=0)
    storage = FileSystemDownloadStorage(view, INSTALL, ops=ops, **storage_arguments(kind))
    controller = make_controller(
        service, storage, DestinationPlanner(view), ConfigView.fixed(TransferConfig(download=config)), scope, clock
    )
    finisher = controller.downloads.finisher
    await finisher.recover()
    await finisher.cleanup()
    return database, service, finisher, storage


def files_of(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(folder.iterdir()) if p.is_file()}


@pytest.mark.parametrize('taken', [False, True], ids=['free name', 'name taken'])
@pytest.mark.parametrize('across', [False, True], ids=['same device', 'across devices'])
@pytest.mark.parametrize(('kind', 'point'), CASES)
async def test_every_point_of_the_finalisation(
    tmp_path: Path, run_child, clock: ManualClock, scope: TaskScope, kind: str, point: str, across: bool, taken: bool
):
    child = run_child(kind, point, across, taken)
    assert child.returncode == CRASHED, child.stdout + child.stderr

    database, service, _, storage = await start_again(tmp_path, clock, scope, kind, across)
    try:
        assert len(service) == 1
        (record,) = service

        # Every point leads to a complete download, which has the data once
        assert record.state is TransferState.COMPLETE, (record.state, record.data.failure)
        assert record.data.local_path is not None
        assert record.data.local_path.read_bytes() == DATA

        # The data once, nothing empty, nothing of somebody else lost
        found = files_of(tmp_path / 'downloads')
        expected = {'track.flac': b'someone else', 'track (1).flac': DATA} if taken else {'track.flac': DATA}
        if point == 'after_create':
            # The one leftover that is accepted: an empty file that was made
            # and not yet recorded, so nothing says that it is ours
            expected = (
                {'track.flac': b'someone else', 'track (1).flac': b'', 'track (2).flac': DATA}
                if taken
                else {'track.flac': b'', 'track (1).flac': DATA}
            )
        assert found == expected

        incomplete = tmp_path / 'downloads' / '.incomplete'
        assert not incomplete.exists() or list(incomplete.iterdir()) == []

        # And it is what the database says, durably
        stored = await TransferStore(database).load()
        assert [(row.state, row.local_path) for row in stored] == [
            (TransferState.COMPLETE, str(record.data.local_path))
        ]
        assert stored[0].finalisation is None
    finally:
        await storage.close()
        await database.close()


@pytest.mark.parametrize('kind', KINDS)
async def test_a_second_recovery_changes_nothing(
    tmp_path: Path, run_child, clock: ManualClock, scope: TaskScope, kind: str
):
    child = run_child(kind, 'before_commit', False, False)
    assert child.returncode == CRASHED, child.stdout + child.stderr

    database, _, finisher, storage = await start_again(tmp_path, clock, scope, kind, False)
    try:
        before = files_of(tmp_path / 'downloads')

        await finisher.recover()
        await finisher.cleanup()

        assert files_of(tmp_path / 'downloads') == before
    finally:
        await storage.close()
        await database.close()


def test_a_child_that_is_never_stopped_completes(tmp_path: Path, run_child):
    child = run_child('link', 'never', False, False)

    assert child.returncode == 0, child.stdout + child.stderr
    assert files_of(tmp_path / 'downloads') == {'track.flac': DATA}
