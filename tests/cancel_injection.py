"""Cancellation injection

Runs an operation once, to count its suspension points, then again cancelling
at each one in turn. After every cancellation a check says whether anything
was left behind: a file nobody owns, a held lock, an entry in a registry or a
scope
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

MAX_STEPS = 500


async def _yield() -> None:
    await asyncio.sleep(0)


async def cancel_at_every_step(
    operation: Callable[[], Coroutine[Any, Any, object]],
    check: Callable[[int], Awaitable[None] | None],
    *,
    step: Callable[[], Awaitable[None]] = _yield,
    after_cancel: Callable[[], Awaitable[None]] | None = None,
) -> int:
    """Start ``operation()`` as a task, let it run ``k`` steps, cancel it

    A step is one turn of the event loop, not one suspension point: several
    can pass in a turn and other tasks add turns. Together with ``check`` it
    covers the cancellation of the operation at many places, not all of them

    Repeats for ``k = 0, 1, 2, …`` until the operation finishes before it is
    cancelled

    :param check: called with ``k`` after the task has ended, whatever way
        it ended
    :param step: one step of progress, by default one pass of the event loop.
        An operation that waits for a clock passes something that also
        advances it
    :param after_cancel: runs after ``cancel()`` and before the task is
        awaited, e.g. to release a thread that the operation is waiting for
    :return: the number of points the operation was cancelled at
    :raise AssertionError: the operation does not finish within
        :data:`MAX_STEPS`
    """
    for steps in range(MAX_STEPS):
        task = asyncio.ensure_future(operation())
        for _ in range(steps):
            await step()
            if task.done():
                break

        if task.done():
            # Ran to the end without being cancelled: it has no more suspension points
            await task
            result = check(steps)
            if result is not None:
                await result
            return steps

        task.cancel()
        if after_cancel is not None:
            await after_cancel()

        try:
            await task
        except asyncio.CancelledError:
            pass

        result = check(steps)
        if result is not None:
            await result

    raise AssertionError(f"operation did not finish within {MAX_STEPS} steps")
