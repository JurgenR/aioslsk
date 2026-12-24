"""Finding the names of version 1 in source code"""

from __future__ import annotations

import json
from pathlib import Path
import textwrap

import pytest

from aioslsk.config import Config, Credentials
from aioslsk.migrate import config_from_v1
from aioslsk.migrate.__main__ import main
from aioslsk.migrate._scan import python_files, scan_source

FILES = Path(__file__).parent / 'files'
CURRENT = """
    from aioslsk import Client, Config
    from aioslsk.events import Event, TransferAdded

    async def run(client: Client) -> None:
        await client.start()
        client.events.on(TransferAdded, print)
        print(client.session.username, client.rooms.get('jazz'))
        for user in room.members:
            print(user.avg_speed)
"""


def scan(source: str) -> list[tuple[int, str]]:
    return [(finding.line, finding.old) for finding in scan_source(textwrap.dedent(source).strip('\n'))]


def test_imports():
    assert scan(
        """
        import asyncio, aioslsk.events
        import aioslsk
        from aioslsk.commands import (
            JoinRoomCommand,
            GetUserStatusCommand as Status,
        )
        from aioslsk.protocol.messages import RoomList
        from aioslsk import events
        from .commands import LeaveRoomCommand
        from somewhere.aioslsk.commands import SetStatusCommand
        """
    ) == [
        (4, 'aioslsk.commands.JoinRoomCommand'),
        (5, 'aioslsk.commands.GetUserStatusCommand'),
    ]


def test_names_through_a_module():
    assert scan(
        """
        import aioslsk.events
        import aioslsk.user.model as user_model
        from aioslsk import events

        aioslsk.events.KickedEvent
        user_model.BlockingFlag.ALL
        user_model.UserStatus.AWAY
        events.RoomListEvent
        """
    ) == [
        (5, 'aioslsk.events.KickedEvent'),
        (6, 'aioslsk.user.model.BlockingFlag'),
        (7, 'aioslsk.user.model.UserStatus'),
        (8, 'aioslsk.events.RoomListEvent'),
    ]


def test_what_was_never_public_is_told():
    findings = scan_source('from aioslsk.tasks import Timer\nimport aioslsk.constants\n')

    assert [str(finding) for finding in findings] == [
        'aioslsk.tasks.Timer has no replacement (it was for the library itself)',
        'aioslsk.constants has no replacement (it was for the library itself)',
    ]


def test_a_star_import_is_told():
    assert scan('from aioslsk.events import *') == [(1, 'aioslsk.events.*')]


@pytest.mark.parametrize(
    'code, old',
    [
        ('client.transfers.get_downloads()', 'client.transfers.get_downloads'),
        ('self.client.transfers.get_downloads()', 'client.transfers.get_downloads'),
        ('self._slsk_client.searches.search("a")', 'client.searches.search'),
        ('client.execute(command)', 'client.execute'),
        ('client.network.unknown_thing', 'client.network'),
        ('client.settings.network.server.port', 'settings.network.server.port'),
        ('self._settings.users.friends.add("bob")', 'settings.users.friends'),
        ('get().client.transfers.get_downloads()', 'client.transfers.get_downloads'),
        ('clients[0].slsk_client.transfers.get_downloads()', 'client.transfers.get_downloads'),
        ('print(client.transfers.get_downloads()[0].name)', 'client.transfers.get_downloads'),
    ],
)
def test_the_managers_of_a_client(code: str, old: str):
    assert scan(f'import aioslsk\n{code}') == [(2, old)]


def test_a_client_with_another_name():
    assert scan(
        """
        from aioslsk.client import SoulSeekClient
        from aioslsk.settings import Settings

        class App:
            def __init__(self, conf: Settings):
                self.slsk = SoulSeekClient(conf)
                conf.rooms.favorites

            async def run(self):
                await self.slsk.transfers.pause(None)
        """
    ) == [
        (1, 'aioslsk.client.SoulSeekClient'),
        (2, 'aioslsk.settings.Settings'),
        (7, 'settings.rooms.favorites'),
        (10, 'client.transfers.pause'),
    ]


def test_a_variable_with_an_annotation():
    """In each function the same name can be something else"""
    assert scan(
        """
        from typing import Optional
        from aioslsk.events import PrivateMessageEvent, UserStatusUpdateEvent
        from aioslsk.user.model import User

        async def on_status(event: UserStatusUpdateEvent):
            event.current

            def inner():
                event.before

        async def on_message(event: 'PrivateMessageEvent'):
            event.message

        def show(person: Optional[User], people: list[User], other: "not python"):
            person.description
            person.name
            people.description

        def nothing(event):
            event.message
        """
    ) == [
        (2, 'aioslsk.events.PrivateMessageEvent'),
        (2, 'aioslsk.events.UserStatusUpdateEvent'),
        (3, 'aioslsk.user.model.User'),
        (6, 'aioslsk.events.UserStatusUpdateEvent.current'),
        (9, 'aioslsk.events.UserStatusUpdateEvent.before'),
        (12, 'aioslsk.events.PrivateMessageEvent.message'),
        (15, 'aioslsk.user.model.User.description'),
    ]


def test_a_variable_with_a_name_that_tells_what_it_is():
    code = 'print(self.transfer.local_path, transfer.username)'

    assert scan(f'from aioslsk.events import KickedEvent\n{code}') == [
        (1, 'aioslsk.events.KickedEvent'),
        (2, 'aioslsk.transfer.model.Transfer.local_path'),
    ]
    assert scan(f'import aioslsk\n{code}') == []


def test_a_manager_that_is_kept_apart():
    code = 'self.transfers.get_downloads()'

    assert scan(f'from aioslsk.events import KickedEvent\n{code}') == [
        (1, 'aioslsk.events.KickedEvent'),
        (2, 'client.transfers.get_downloads'),
    ]
    assert scan(f'import aioslsk\n{code}') == []


def test_code_for_this_version_has_no_findings():
    assert scan(CURRENT) == []


def test_another_library_with_a_client():
    assert scan('import discord\nclient.start()\nclient.users.x\nsettings.debug.x\ntransfer.state') == []


def test_the_text_of_a_finding():
    source = 'from aioslsk.commands import TrackUserCommand\nclient.transfers.download()\nclient.execute()\n'

    assert [str(finding) for finding in scan_source(source)] == [
        'aioslsk.commands.TrackUserCommand -> client.users.watch (returns a Watch, a user is followed until it ends)',
        'client.transfers.download : returns a handle, needs a directory',
        'client.execute has no replacement (each command is a method, and returns the answer)',
    ]


def test_which_files_are_scanned(tmp_path: Path):
    for name in (
        'app/main.py',
        'app/a/b.py',
        'app/readme.txt',
        'app/.git/x.py',
        'app/env/pyvenv.cfg',
        'app/env/lib/x.py',
        'app/node_modules/x.py',
        'tool',
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    found = python_files([tmp_path / 'app', tmp_path / 'tool'])

    assert [path.relative_to(tmp_path).as_posix() for path in found] == ['app/main.py', 'app/a/b.py', 'tool']


def test_the_scan_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    path = tmp_path / 'main.py'
    path.write_text('from aioslsk.commands import JoinRoomCommand, LeaveRoomCommand\n')

    assert main(['scan', str(tmp_path)]) == 0
    assert capsys.readouterr() == (
        f'{path}:1: aioslsk.commands.JoinRoomCommand -> client.rooms.join '
        '(raises RoomJoinError when the server refuses)\n'
        f'{path}:1: aioslsk.commands.LeaveRoomCommand -> client.rooms.leave\n',
        '',
    )


def test_a_file_that_is_not_python_does_not_stop_the_scan(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    (tmp_path / 'a.py').write_text('print "hello"\n')
    (tmp_path / 'b.py').write_bytes(b'x = "\xff"\n')
    (tmp_path / 'c.py').write_text('from aioslsk.commands import LeaveRoomCommand\n')

    assert main(['scan', str(tmp_path)]) == 2
    out, err = capsys.readouterr()
    assert out.count('\n') == 1 and 'LeaveRoomCommand' in out
    assert [line.partition(' was not scanned')[0] for line in err.splitlines()] == [
        f"error : {tmp_path / 'a.py'}",
        f"error : {tmp_path / 'b.py'}",
    ]


def test_a_path_that_does_not_exist(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    assert main(['scan', str(tmp_path / 'nothing')]) == 2
    assert 'nothing' in capsys.readouterr().err


@pytest.mark.parametrize('encoding', ['utf-8', 'utf-8-sig', 'utf-16'])
def test_the_settings_command(encoding: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    settings = json.loads((FILES / 'v1_settings_full.json').read_text(encoding='utf-8'))
    file = tmp_path / 'v1.json'
    file.write_text(json.dumps(settings, ensure_ascii=False), encoding=encoding)

    assert main(['settings', str(file), '--data-dir', str(tmp_path / 'data')]) == 0
    out, err = capsys.readouterr()
    config, warnings = config_from_v1(settings, data_dir=tmp_path / 'data')
    assert Config.from_dict(json.loads(out)) == config
    assert err.splitlines() == list(warnings)


def test_the_settings_command_without_data_dir(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    file = tmp_path / 'v1.json'
    file.write_text('{"credentials": {"username": "alice", "password": "s3cret"}}')

    assert main(['settings', str(file)]) == 0
    out, err = capsys.readouterr()
    config = Config.from_dict(json.loads(out))
    assert (config.credentials, config.data_dir) == (Credentials('alice', 's3cret'), None)
    assert 'data_dir is not set' in err


@pytest.mark.parametrize('content', [None, '', '[]', '{"credentials": 5}', '{"network": {"server": {"port": "x"}}}'])
def test_settings_that_cannot_be_read(content: str | None, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    file = tmp_path / 'v1.json'
    if content is not None:
        file.write_text(content)

    assert main(['settings', str(file)]) == 2
    out, err = capsys.readouterr()
    assert out == ''
    assert err.startswith(f'error : {file} : ') or content is None
    assert err.count('\n') == 1
