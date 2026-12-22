"""Stopping the client: one shutdown for everybody, whatever happens to a caller"""

import asyncio

import pytest

from aioslsk import Client, Config, Credentials
from aioslsk._model.config import NetworkConfig
from aioslsk.protocol.codec import Channel
from aioslsk.protocol.messages import PeerUserInfoRequest
from tests.waiting import eventually, let_the_loop_run


class StrictClient(Client):
    _strict = True


@pytest.fixture
def client() -> StrictClient:
    network = NetworkConfig(listening_port=None, obfuscated_port=None, upnp=False)
    return StrictClient(Config(Credentials('alice', 'secret'), network))


class Gate:
    """Replaces the close of a component by one that waits for the test"""

    def __init__(self, client: StrictClient) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0
        self.original = client._run.pool.close
        client._run.pool.close = self  # type: ignore[method-assign]

    async def __call__(self) -> None:
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        await self.original()


async def test_stopping_a_client_that_never_started(client: StrictClient):
    await client.stop()
    await client.stop()

    assert client._run.scope.closing


async def test_every_caller_waits_for_the_one_shutdown(client: StrictClient):
    gate = Gate(client)
    first = asyncio.ensure_future(client.stop())
    await gate.entered.wait()
    second = asyncio.ensure_future(client.stop())
    await let_the_loop_run()

    assert not first.done() and not second.done()
    assert not client._run.scope.closing  # it is still busy with the pool

    gate.release.set()
    await asyncio.gather(first, second)
    assert gate.calls == 1
    assert client._run.scope.closing


async def test_a_caller_that_is_cancelled_does_not_stop_the_shutdown(client: StrictClient):
    gate = Gate(client)
    first = asyncio.ensure_future(client.stop())
    await gate.entered.wait()

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.ensure_future(client.stop())
    await let_the_loop_run()
    assert not second.done()

    gate.release.set()
    await second

    assert gate.calls == 1
    assert client._run.scope.closing
    assert client._run.decoder.frames.used == 0


async def test_a_component_that_fails_does_not_keep_the_others_open(client: StrictClient, monkeypatch):
    async def failing() -> None:
        raise RuntimeError("the pool is stuck")

    monkeypatch.setattr(client._run.pool, 'close', failing)

    with pytest.raises(RuntimeError, match="stuck"):
        await client.stop()

    assert client._run.scope.closing
    with pytest.raises(RuntimeError, match="closed"):
        await client._run.decoder.decode(Channel.PEER, PeerUserInfoRequest.Request().serialize())


async def test_several_failures_are_raised_together(client: StrictClient, monkeypatch):
    async def failing_pool() -> None:
        raise RuntimeError("pool")

    async def failing_decoder() -> None:
        raise ValueError("decoder")

    monkeypatch.setattr(client._run.pool, 'close', failing_pool)
    monkeypatch.setattr(client._run.decoder, 'close', failing_decoder)

    with pytest.RaisesGroup(RuntimeError, ValueError):
        await client.stop()

    assert client._run.scope.closing


async def test_the_failure_is_the_same_for_a_later_caller(client: StrictClient, monkeypatch):
    async def failing() -> None:
        raise RuntimeError("the pool is stuck")

    monkeypatch.setattr(client._run.pool, 'close', failing)
    with pytest.raises(RuntimeError):
        await client.stop()

    with pytest.raises(RuntimeError):
        await client.stop()


async def test_the_listener_stops_first(client: StrictClient, monkeypatch):
    order: list[str] = []
    listener_close, pool_close = client._run.listener.close, client._run.pool.close

    def closing_listener() -> None:
        order.append('listener')
        listener_close()

    async def closing_pool() -> None:
        order.append('pool')
        await pool_close()

    monkeypatch.setattr(client._run.listener, 'close', closing_listener)
    monkeypatch.setattr(client._run.pool, 'close', closing_pool)

    await client.stop()
    await eventually(lambda: len(order) == 2)

    assert order == ['listener', 'pool']
