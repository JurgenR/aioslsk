"""What the log of a session says, for who uses the client and who debugs it"""

from __future__ import annotations

from dataclasses import replace
import logging

import pytest

from aioslsk import TransferState
from aioslsk.config import SharedDirectoryConfig, SharesConfig
from tests.e2e.test_client_downloads import DATA, StrictClient, World, finished, mock_server, world
from tests.waiting import eventually

SONG = 'music\\song.mp3'
MISSING = 'music\\missing.mp3'


async def sharing(world: World) -> StrictClient:
    """A client with one file to share, that has been found"""
    directory = world.root / 'music'
    directory.mkdir()
    (directory / 'song.mp3').write_bytes(DATA)
    config = replace(
        world.config('alice'), shares=SharesConfig(directories=(SharedDirectoryConfig(directory, alias='music'),))
    )
    alice = StrictClient(config)
    world.clients.append(alice)
    await alice.start()
    await eventually(lambda: alice.shares.stats().files == 1)
    return alice


def lines(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    """What the library said, the server of the test has a log as well"""
    ours = [record for record in caplog.records if record.name.startswith('aioslsk')]
    return [record.getMessage() for record in ours if record.levelno >= level]


async def test_the_main_events_of_a_session(world: World, caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG, logger='aioslsk')
    alice = await sharing(world)
    bob = await world.start('bob')

    done = await bob.transfers.download('alice', SONG)
    await finished(done.wait())
    missing = await bob.transfers.download('alice', MISSING)
    await eventually(lambda: missing.state is TransferState.FAILED)
    await eventually(lambda: alice.transfers.list()[0].state is TransferState.COMPLETE)
    await bob.stop()
    await alice.stop()

    told = lines(caplog, logging.INFO)
    for line in (
        "share scan started : 1 directories",
        "logged in as alice",
        "logged in as bob",
        "client state changed to ready",
        f"download 1 of {SONG} from alice : started (offset 0 of {len(DATA)} bytes)",
        f"download 1 of {SONG} from alice : completed ({len(DATA)} bytes)",
        f"upload 1 of {SONG} to bob : completed ({len(DATA)} bytes)",
        f"download 2 of {MISSING} from alice : failed : the peer refused : File not shared.",
        "client state changed to stopping : requested",
        "client state changed to stopped : requested",
    ):
        assert line in told

    assert any(line.startswith("share scan completed in") and "1 files added" in line for line in told)
    everything = lines(caplog, logging.DEBUG)
    assert f"refused upload of {MISSING} to bob : File not shared." in everything
    # Nothing went wrong, and what is secret is not in it
    assert lines(caplog, logging.WARNING) == []
    assert not any('secret' in line for line in everything)
