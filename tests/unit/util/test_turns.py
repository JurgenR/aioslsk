"""Taking turns by key"""

import asyncio

import pytest

from aioslsk._util.tasks import TaskScope
from aioslsk._util.turns import Turns
from tests.waiting import let_the_loop_run


async def test_one_at_a_time_and_in_order(scope: TaskScope):
    turns: Turns[str] = Turns()
    order: list[int] = []

    async def work(number: int) -> None:
        async with turns.take('a'):
            order.append(number)
            await let_the_loop_run()
            order.append(number)

    await asyncio.gather(*(work(number) for number in range(3)))

    assert order == [0, 0, 1, 1, 2, 2]
    assert len(turns) == turns.users('a') == 0


async def test_another_key_does_not_wait():
    turns: Turns[str] = Turns()
    async with turns.take('a'), turns.take('b'):
        assert (len(turns), turns.users('a'), turns.users('c')) == (2, 1, 0)

    assert len(turns) == 0


async def test_nothing_is_left_of_who_failed_or_left(scope: TaskScope):
    turns: Turns[str] = Turns()

    async def work() -> None:
        async with turns.take('a'):
            raise AssertionError('it was not its turn')

    async with turns.take('a'):
        task = scope.spawn(work(), name='work')
        await let_the_loop_run()
        assert turns.users('a') == 2
        task.cancel()
        await asyncio.wait([task])
        assert turns.users('a') == 1

    with pytest.raises(ValueError):
        async with turns.take('a'):
            raise ValueError

    assert len(turns) == 0
