import asyncio

import pytest

from aioslsk._transport.budget import ByteBudget
from tests.waiting import let_the_loop_run


async def test_reservations_within_the_limit_do_not_wait():
    budget = ByteBudget(100)

    await budget.reserve(60)
    await budget.reserve(40)

    assert budget.used == 100
    assert budget.waiting == 0


async def test_a_reservation_waits_for_room():
    budget = ByteBudget(100)
    await budget.reserve(80)
    waiting = asyncio.ensure_future(budget.reserve(40))
    await let_the_loop_run()

    assert not waiting.done()
    assert budget.waiting == 1

    budget.release(80)
    await waiting

    assert budget.used == 40
    assert budget.waiting == 0


async def test_reservations_are_granted_in_order():
    budget = ByteBudget(100)
    await budget.reserve(100)
    order: list[str] = []

    async def reserve(name: str, size: int) -> None:
        await budget.reserve(size)
        order.append(name)

    big = asyncio.ensure_future(reserve('big', 90))
    await let_the_loop_run()
    small = asyncio.ensure_future(reserve('small', 5))  # would fit, but the big one is first
    await let_the_loop_run()
    assert order == []

    budget.release(100)
    await asyncio.gather(big, small)

    assert order == ['big', 'small']


async def test_a_frame_larger_than_the_budget_passes_when_nothing_else_is_reserved():
    budget = ByteBudget(100)

    await budget.reserve(500)

    assert budget.used == 500


async def test_a_frame_larger_than_the_budget_waits_for_the_others():
    budget = ByteBudget(100)
    await budget.reserve(10)
    big = asyncio.ensure_future(budget.reserve(500))
    await let_the_loop_run()
    assert not big.done()

    budget.release(10)
    await big

    assert budget.used == 500


async def test_a_cancelled_reservation_is_not_made_and_does_not_block_the_next():
    budget = ByteBudget(100)
    await budget.reserve(100)
    first = asyncio.ensure_future(budget.reserve(60))
    second = asyncio.ensure_future(budget.reserve(30))
    await let_the_loop_run()

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    budget.release(100)
    await second

    assert budget.used == 30
    assert budget.waiting == 0


async def test_a_reservation_granted_as_the_caller_is_cancelled_is_given_back():
    budget = ByteBudget(100)
    await budget.reserve(100)
    waiting = asyncio.ensure_future(budget.reserve(60))
    await let_the_loop_run()

    budget.release(100)  # granted: the future has its result, the task has not run yet
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert budget.used == 0


def test_the_limit_must_be_positive():
    with pytest.raises(ValueError):
        ByteBudget(0)


def test_releasing_more_than_was_reserved_does_not_go_negative():
    budget = ByteBudget(100)

    budget.release(50)

    assert budget.used == 0


async def test_a_waiter_cancelled_while_another_reservation_is_released():
    """The release drops the cancelled entry before the waiter runs again"""
    budget = ByteBudget(10)
    await budget.reserve(10)
    task = asyncio.ensure_future(budget.reserve(1))
    await let_the_loop_run()

    task.cancel()
    budget.release(10)

    with pytest.raises(asyncio.CancelledError):
        await task
    assert budget.used == 0
    assert budget.waiting == 0


async def test_a_cancelled_waiter_makes_room_for_the_next():
    budget = ByteBudget(10)
    await budget.reserve(10)
    first = asyncio.ensure_future(budget.reserve(6))
    second = asyncio.ensure_future(budget.reserve(4))
    await let_the_loop_run()

    first.cancel()
    budget.release(10)

    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert budget.used == 4
