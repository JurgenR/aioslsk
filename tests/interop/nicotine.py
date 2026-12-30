"""Runs Nicotine+ without its window, and controls it through a plugin"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

from tests.e2e.mock.model import User
from tests.e2e.mock.server import MockServer

NICOTINE_PATH_VARIABLE = 'NICOTINE_PATH'
"""Environment variable with the directory in which Nicotine+ is installed"""
FILE_SHARES = Path(__file__).parents[1] / 'unit' / 'resources' / 'shared'
DEFAULT_PASSWORD = 'secret'
USERNAME = 'nicotine'
DESCRIPTION = 'Nicotine+ interoperability test'
UPLOAD_SLOTS = 4
FILE_LIMIT = 100
"""Files that one user can have in the queue, the default of Nicotine+"""
WORKER = int(os.environ.get('PYTEST_XDIST_WORKER', 'gw0').removeprefix('gw'))
"""Number of the process, when the tests run in more than one"""
LISTENING_PORT = 24000 + WORKER
UNUSED_PORT = 24100 + WORKER
"""Port nothing is listening on"""
SHARE_NAME = 'music'
PLUGIN_DIR = Path(__file__).parent / 'plugin'
PLUGIN_NAME = 'aioslsk_interop'
START_TIMEOUT = 20
REPLY_TIMEOUT = 10
STATUS_TIMEOUT = 15
STOP_TIMEOUT = 10

RUN_CODE = 'import sys; from pynicotine import run; sys.exit(run())'
CONFIG_TEMPLATE = """\
[server]
server = ('127.0.0.1', {server_port})
login = {username}
passw = {password}
portrange = ({port}, {port})
autosearch = {wishlist!r}
upnp = False

[transfers]
shared = [({share_name!r}, {shared_dir!r})]
downloaddir = {download_dir}
incompletedir = {incomplete_dir}
uploadslots = {upload_slots}
filelimit = {file_limit}

[userinfo]
descr = {description}

[plugins]
enabled = [{plugin_name!r}]

[logging]
debug = True
debugmodes = ['connection', 'message', 'transfer']
"""


class Nicotine:
    """Nicotine+ process running in headless mode

    All files, including the configuration, are stored in the ``directory``
    """

    def __init__(self, nicotine_path: Path, directory: Path):
        self.nicotine_path: Path = nicotine_path
        self.directory: Path = directory
        self.shared_dir: Path = directory / 'shared'
        self.download_dir: Path = directory / 'downloads'
        self.data_dir: Path = directory / 'data'
        self.log_path: Path = directory / 'nicotine.log'
        self._process: asyncio.subprocess.Process | None = None

    def get_shared_files(self) -> dict[str, Path]:
        """Returns the remote path and the local path of all shared files"""
        return {
            '\\'.join([SHARE_NAME, *path.relative_to(self.shared_dir).parts]): path
            for path in self.shared_dir.rglob('*')
            if path.is_file()
        }

    def read_log(self) -> str:
        return self.log_path.read_text(encoding='utf-8', errors='replace')

    async def start(
        self,
        mock_server: MockServer,
        downloads: Sequence[tuple[str, str]] = (),
        wishlist: Sequence[str] = (),
        file_limit: int = FILE_LIMIT,
    ) -> User:
        """Starts the process and waits until it is logged in and has scanned
        its shares

        Downloads and searches are started by storing them before starting the
        process

        :param downloads: username and remote path of the files to download
        :param wishlist: queries to search for at each wishlist interval
        :param file_limit: files that one user can have in the queue
        :return: user on the mock server
        """
        shutil.copytree(FILE_SHARES, self.shared_dir)
        self.data_dir.mkdir()
        shutil.copytree(PLUGIN_DIR, self.data_dir / 'plugins' / PLUGIN_NAME)
        # The empty value is the directory, the default is used in that case
        (self.data_dir / 'downloads.json').write_text(
            json.dumps([[username, remote_path, '', 'Queued'] for username, remote_path in downloads]),
            encoding='utf-8',
        )
        config_path = self.directory / 'config'
        config_path.write_text(
            CONFIG_TEMPLATE.format(
                server_port=next(iter(mock_server.ports)),
                username=USERNAME,
                password=DEFAULT_PASSWORD,
                port=LISTENING_PORT,
                share_name=SHARE_NAME,
                shared_dir=str(self.shared_dir),
                download_dir=self.download_dir,
                incomplete_dir=self.directory / 'incomplete',
                upload_slots=UPLOAD_SLOTS,
                file_limit=file_limit,
                plugin_name=PLUGIN_NAME,
                wishlist=list(wishlist),
                # Nicotine+ stores the description as a Python string
                description=repr(DESCRIPTION),
            ),
            encoding='utf-8',
        )

        with open(self.log_path, 'wb') as log_file:
            self._process = await asyncio.create_subprocess_exec(
                sys.executable,
                '-c',
                RUN_CODE,
                '--headless',
                # By default only the address of the local network is used
                '--bindip',
                '127.0.0.1',
                '--config',
                str(config_path),
                '--user-data',
                str(self.data_dir),
                env={**os.environ, 'PYTHONPATH': str(self.nicotine_path), 'LC_ALL': 'C.UTF-8'},
                stdin=asyncio.subprocess.PIPE,
                stdout=log_file,
                stderr=asyncio.subprocess.STDOUT,
            )

        try:
            async with asyncio.timeout(START_TIMEOUT):
                return await self._wait_until_ready(mock_server)

        except TimeoutError as exc:
            raise RuntimeError(f"Nicotine+ was not ready in {START_TIMEOUT}s :\n{self.read_log()}") from exc

    async def _wait_until_ready(self, mock_server: MockServer) -> User:
        file_count = len(self.get_shared_files())
        while True:
            if self._process.returncode is not None:
                raise RuntimeError(f"Nicotine+ stopped unexpectedly :\n{self.read_log()}")

            peer = mock_server.find_peer_by_name(USERNAME)
            if peer and peer.user.port and peer.user.shared_file_count == file_count:
                return peer.user

            await asyncio.sleep(0.05)

    async def run_command(self, command: str, *args: str | int) -> Any:
        """Runs a command of the plugin and waits for the reply

        :param command: name of a ``command_`` method of the plugin
        :param args: arguments of the method
        """
        self._process.stdin.write(json.dumps([command, *args]).encode() + b'\n')
        await self._process.stdin.drain()

        return await self.wait_for_reply(command)

    async def wait_for_reply(self, name: str) -> Any:
        """Waits until the plugin has stored a reply and removes it"""
        reply_path = self.data_dir / 'replies' / f'{name}.json'
        async with asyncio.timeout(REPLY_TIMEOUT):
            while not reply_path.exists():
                await asyncio.sleep(0.05)

        reply = json.loads(reply_path.read_text(encoding='utf-8'))
        reply_path.unlink()
        return reply

    async def wait_for_status(self, command: str, username: str, remote_path: str, status: str) -> None:
        """Waits until a transfer has the status

        :param command: ``download_status`` or ``upload_status``
        """
        current_status = None
        try:
            async with asyncio.timeout(STATUS_TIMEOUT):
                while current_status != status:
                    current_status = await self.run_command(command, username, remote_path)

        except TimeoutError as exc:
            raise RuntimeError(
                f"{command} of {remote_path} was not {status!r} in {STATUS_TIMEOUT}s : {current_status!r}"
            ) from exc

    async def stop(self) -> None:
        if self._process is None or self._process.returncode is not None:
            return

        self._process.terminate()
        try:
            async with asyncio.timeout(STOP_TIMEOUT):
                await self._process.wait()

        except TimeoutError:
            self._process.kill()
            await self._process.wait()
