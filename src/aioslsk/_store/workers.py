"""A thread with its own SQLite connection and queues of jobs

SQLite connections belong to the thread that made them, so each worker
creates its connection in its thread, runs every job there and closes the
connection there. Jobs are plain functions of the connection. The result is
handed back to the loop through a future
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
import logging
import sqlite3
import threading
from typing import Any

from .._util import thread_work
from .._util.tasks import run_uninterruptible

__all__ = ['Worker']

logger = logging.getLogger(__name__)

Job = tuple[Callable[[sqlite3.Connection], Any], 'asyncio.Future[Any]']


class Worker:
    """Runs jobs one at a time, in a thread of its own

    :param queues: how many queues the worker has. A job of queue 0 is taken
        before one of queue 1 and so on
    :param drain: how many of the first queues are served until they are empty
        when the worker closes. The jobs of the others are cancelled
    :param on_failure: called, on the loop, when the worker dies of something
        that is not a failure of a job
    """

    def __init__(
        self,
        name: str,
        connect: Callable[[], sqlite3.Connection],
        *,
        queues: int = 1,
        drain: int = 0,
        on_failure: Callable[[BaseException], None] | None = None,
    ) -> None:
        self.name: str = name
        self._connect: Callable[[], sqlite3.Connection] = connect
        self._drain: int = drain
        self._on_failure: Callable[[BaseException], None] | None = on_failure
        self._queues: list[deque[Job]] = [deque() for _ in range(queues)]
        self._condition: threading.Condition = threading.Condition()
        self._closing: bool = False
        self._started: bool = False
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._exited: asyncio.Future[None] | None = None

    @property
    def running(self) -> bool:
        return self._started and not self._closing

    @property
    def queued(self) -> int:
        with self._condition:
            return sum(len(queue) for queue in self._queues)

    async def start(self) -> None:
        """Start the thread and wait for it to have its connection

        :raise: whatever connecting raised
        """
        if self._started:
            raise RuntimeError(f"the {self.name} is started already")

        loop = asyncio.get_running_loop()
        self._loop = loop
        ready: asyncio.Future[None] = asyncio.Future()
        self._exited = asyncio.Future()
        self._started = True
        self._thread = threading.Thread(target=self._run, args=(ready,), name=self.name, daemon=True)
        self._thread.start()
        try:
            await ready
        except BaseException:
            await self.close()
            raise

    def submit(self, fn: Callable[[sqlite3.Connection], Any], queue: int = 0) -> asyncio.Future[Any]:
        """Queue a job

        :raise RuntimeError: the worker is closed or was never started: only a
            bug can cause this
        """
        loop = self._loop
        if loop is None:
            raise RuntimeError(f"the {self.name} is not started")

        future: asyncio.Future[Any] = asyncio.Future()
        thread_work.track(future)
        with self._condition:
            if self._closing:
                future.cancel()
                raise RuntimeError(f"the {self.name} is closed")
            self._queues[queue].append((fn, future))
            self._condition.notify()

        return future

    async def close(self) -> None:
        """Serve the queues that are drained, cancel the others, wait for the
        job that is running and close the connection in the thread
        """
        thread = self._thread
        if thread is None:
            return

        with self._condition:
            self._closing = True
            dropped = [job for queue in self._queues[self._drain :] for job in queue]
            for queue in self._queues[self._drain :]:
                queue.clear()
            self._condition.notify_all()

        for _, future in dropped:
            future.cancel()

        assert self._exited is not None
        thread_work.track(self._exited)  # the connection is closed in the thread
        await asyncio.shield(self._exited)
        # The thread is done with the connection, this is only for it to end
        await run_uninterruptible(None, thread.join)

    def _take(self) -> Job | None:
        with self._condition:
            while True:
                for index, queue in enumerate(self._queues):
                    if queue and (not self._closing or index < self._drain):
                        return queue.popleft()

                if self._closing:
                    return None

                self._condition.wait()

    def _run(self, ready: asyncio.Future[None]) -> None:
        try:
            connection = self._connect()
        except BaseException as exc:
            self._post(_fail, ready, exc)
            self._post(_succeed, self._exited, None)
            return

        self._post(_succeed, ready, None)
        try:
            while (job := self._take()) is not None:
                fn, future = job
                if future.cancelled():
                    continue

                try:
                    value = fn(connection)
                except BaseException as exc:
                    self._post(_fail, future, exc)
                else:
                    self._post(_succeed, future, value)
        except BaseException as exc:
            logger.exception("%s terminated unexpectedly", self.name)
            self._post(self._died, exc)
        finally:
            try:
                connection.close()
            except Exception:
                logger.exception("failed to close the connection of %s", self.name)
            self._post(_succeed, self._exited, None)

    def _died(self, exc: BaseException) -> None:
        with self._condition:
            self._closing = True
            dropped = [job for queue in self._queues for job in queue]
            for queue in self._queues:
                queue.clear()

        for _, future in dropped:
            if not future.done():
                future.set_exception(RuntimeError(f"the {self.name} died"))

        if self._on_failure is not None:
            self._on_failure(exc)

    def _post(self, callback: Callable[..., None], *args: Any) -> None:
        loop = self._loop
        if loop is None:
            return

        try:
            loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:
            pass  # the loop is closed, nobody is waiting any more


def _succeed(future: asyncio.Future[Any] | None, value: Any) -> None:
    if future is not None and not future.done():
        future.set_result(value)


def _fail(future: asyncio.Future[Any] | None, exc: BaseException) -> None:
    if future is not None and not future.done():
        future.set_exception(exc)
