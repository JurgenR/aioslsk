"""The lock on a data directory"""

from collections.abc import Iterator
from pathlib import Path
import subprocess
import sys
import time

import pytest

from aioslsk._model.errors import DataDirLockedError
from aioslsk._store.lock import LOCK_NAME, DataDirLock


def test_a_second_lock_on_the_directory_is_refused(tmp_path: Path):
    first = DataDirLock(tmp_path)
    second = DataDirLock(tmp_path)
    first.acquire()
    try:
        with pytest.raises(DataDirLockedError) as raised:
            second.acquire()

        assert raised.value.path == tmp_path
        assert not second.held
    finally:
        first.release()


def test_the_lock_can_be_taken_again_when_it_was_released(tmp_path: Path):
    first = DataDirLock(tmp_path)
    first.acquire()
    first.release()

    second = DataDirLock(tmp_path)
    second.acquire()

    assert second.held
    second.release()


def test_other_directories_are_independent(tmp_path: Path):
    (tmp_path / 'a').mkdir()
    (tmp_path / 'b').mkdir()
    a, b = DataDirLock(tmp_path / 'a'), DataDirLock(tmp_path / 'b')

    a.acquire()
    b.acquire()

    a.release()
    b.release()


def test_releasing_twice_is_harmless(tmp_path: Path):
    lock = DataDirLock(tmp_path)
    lock.acquire()

    lock.release()
    lock.release()

    assert not lock.held


def test_acquiring_twice_is_a_mistake(tmp_path: Path):
    lock = DataDirLock(tmp_path)
    lock.acquire()
    try:
        with pytest.raises(RuntimeError):
            lock.acquire()
    finally:
        lock.release()


def test_the_lock_is_a_file_in_the_directory(tmp_path: Path):
    lock = DataDirLock(tmp_path)
    lock.acquire()
    try:
        assert (tmp_path / LOCK_NAME).is_file()
    finally:
        lock.release()


def test_a_directory_that_does_not_exist_is_an_error(tmp_path: Path):
    with pytest.raises(OSError):
        DataDirLock(tmp_path / 'missing').acquire()


HOLDER = """
import sys
from pathlib import Path

from aioslsk._store.lock import DataDirLock

lock = DataDirLock(Path(sys.argv[1]))
lock.acquire()
print('locked', flush=True)
sys.stdin.read()
"""


def acquire_when_released(lock: DataDirLock, *, timeout: float = 10.0) -> None:
    """Take the lock of a process that is over. Windows releases the lock of a
    process that is terminated some time after the process is, which is the
    operating system's and not a wait for the library: the lock is still
    refused without waiting
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            lock.acquire()
            return

        except DataDirLockedError:
            if time.monotonic() >= deadline:
                raise

            time.sleep(0.05)


@pytest.fixture
def other_process(tmp_path: Path) -> Iterator[subprocess.Popen[str]]:
    """Another process that holds the lock until it is killed or ends"""
    process = subprocess.Popen(
        [sys.executable, '-c', HOLDER, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == 'locked'
        yield process
    finally:
        process.kill()
        process.wait(timeout=30)
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()


class TestAnotherProcess:
    def test_a_lock_that_another_process_holds_is_refused(self, tmp_path: Path, other_process):
        with pytest.raises(DataDirLockedError) as raised:
            DataDirLock(tmp_path).acquire()

        assert raised.value.path == tmp_path

    def test_the_lock_is_free_when_the_process_that_held_it_was_killed(self, tmp_path: Path, other_process):
        """Nothing is left behind that someone has to clean up"""
        other_process.kill()
        other_process.wait(timeout=30)

        lock = DataDirLock(tmp_path)
        acquire_when_released(lock)

        assert lock.held
        lock.release()

    def test_the_lock_is_free_when_the_process_ended_normally(self, tmp_path: Path, other_process):
        assert other_process.stdin is not None
        other_process.stdin.close()
        other_process.wait(timeout=30)

        lock = DataDirLock(tmp_path)
        acquire_when_released(lock)
        lock.release()
