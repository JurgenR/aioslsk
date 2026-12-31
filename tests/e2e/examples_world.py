"""A client that runs the examples, with a friend who has a file

The examples run as they are written, by ``my_user`` with ``my_friend`` as the
other user. Only the server, the ports and the directories are other ones
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
import inspect
import logging
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

import aioslsk
from aioslsk import Client, Config, Credentials
from aioslsk._util.clock import ManualClock
from aioslsk.config import DownloadConfig, SharedDirectoryConfig, SharesConfig, TransferConfig, UserInfoConfig
from aioslsk.events import PrivateMessageReceived
from tests.docs_examples import Example
from tests.e2e.mock.server import MockServer
from tests.e2e.test_mock_server import free_port
from tests.waiting import eventually

LOCALHOST = '127.0.0.1'
TRACK = b'the artist sings' * 5000


class World:
    """What an example runs in, and what it did"""

    def __init__(self, root: Path, server: MockServer, port: int, clock: ManualClock) -> None:
        self.root = root
        self.server = server
        self.clock = clock
        self.clients: list[Client] = []
        self.printed: list[tuple[Any, ...]] = []
        self.heard: list[str] = []
        """The private messages that the friend got"""
        self.names: dict[str, Any] = {}
        world = self

        class LocalClient(Client):
            """A client that finds the mock server, whatever its settings are"""

            _strict = True

            def __init__(self, config: Config, **hooks: Any) -> None:
                hooks.setdefault('attribute_extractor', lambda path: None)
                super().__init__(world.localised(config), **hooks)
                world.clients.append(self)

            def _make_clock(self) -> ManualClock:
                return clock

            async def update_config(self, config: Config) -> None:
                await super().update_config(world.localised(config))

        self.client_class = LocalClient
        self._port = port

    def localised(self, config: Config) -> Config:
        network = replace(
            config.network,
            server_host=LOCALHOST,
            server_port=self._port,
            listening_port=0,
            obfuscated_port=0,
            upnp=False,
        )
        download = replace(config.transfers.download, min_free_space=0)
        return replace(config, network=network, transfers=replace(config.transfers, download=download))

    def config(self, name: str, **sections: Any) -> Config:
        return Config(
            Credentials(name, 'Secret123'),
            data_dir=self.root / f'database of {name}',
            transfers=TransferConfig(DownloadConfig(directory=self.root / 'downloads')),
            **sections,
        )

    async def start(self, name: str, **sections: Any) -> Client:
        client = self.client_class(self.config(name, **sections))
        await client.start()
        return client

    async def start_friend(self) -> Client:
        track = self.root / 'friend' / 'Music' / 'Artist' / '01 - Track.flac'
        track.parent.mkdir(parents=True)
        track.write_bytes(TRACK)
        friend = await self.start(
            'my_friend',
            shares=SharesConfig((SharedDirectoryConfig(self.root / 'friend' / 'Music'),)),
            info=UserInfoConfig('I share music'),
        )
        await eventually(lambda: friend.shares.stats().files == 1 and not friend.shares.scan_running)
        friend.events.on(PrivateMessageReceived, lambda event: self.heard.append(event.text))
        await friend.interests.add('jazz')
        return friend

    def of(self, name: str) -> Client:
        return next(client for client in self.clients if client.config.credentials.username == name)

    @property
    def words(self) -> str:
        """All that was printed"""
        return '\n'.join(' '.join(map(str, line)) for line in self.printed)

    async def run(self, example: Example) -> None:
        """Run the code, where ``/data`` is a directory of the test"""
        code = example.code.replace("'/data/", f"'{self.root.as_posix()}/")
        tree = ast.parse(code)
        self.names = {'__name__': 'example', 'print': lambda *values: self.printed.append(values)}
        if example.name != 'load-config':
            self.names['config'] = self.config('my_user')

        if 'main()' in ast.unparse(tree.body[-1]):
            assert ast.unparse(tree.body[-1]) == 'asyncio.run(main())'
            tree.body[-1] = ast.parse('await main()').body[0]

        elif 'client' in {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}:
            self.names['client'] = await self.start('my_user')

        compiled = compile(tree, f'{example.page}:{example.line}', 'exec', flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        if example.name == 'import-data':
            await asyncio.to_thread(eval, compiled, self.names)
            return

        result = eval(compiled, self.names)
        if inspect.isawaitable(result):
            await result


@pytest_asyncio.fixture
async def world(tmp_path: Path, clock: ManualClock, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    port = free_port()
    server = MockServer(hostname=LOCALHOST, ports={port})
    await server.connect(start_serving=True)
    world = World(tmp_path, server, port, clock)
    monkeypatch.setattr(aioslsk, 'Client', world.client_class)
    for name in ('music', 'private', 'downloads', 'old'):
        (tmp_path / name).mkdir()

    (tmp_path / 'music' / 'mine.mp3').write_bytes(b'x')
    logger = logging.getLogger('aioslsk')
    level, handlers = logger.level, list(logger.handlers)
    yield world
    logger.setLevel(level)
    logger.handlers[:] = handlers
    for client in world.clients:
        await client.stop()

    await server.disconnect()
