"""The examples in the documentation do what they say

Every one is run as it is written, by ``my_user`` with ``my_friend`` as the
other user. Only the server, the ports and the directories are other ones
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
import hashlib
import json
import logging
from pathlib import Path

import pytest

from aioslsk import Client, TransferState, UserStatus
from aioslsk.config import LimitsConfig
from aioslsk.hooks import Allow, DestinationRequest, Reject, RejectReason, UploadRequest
from aioslsk.migrate._scan import NOT_PUBLIC, scan_source
from aioslsk.protocol import messages as m
from tests.docs_examples import Example, count_blocks, examples
from tests.e2e.examples_world import TRACK, World, world
from tests.unit.migrate.v1_caches import SharedDirectory, write_shares, write_transfers
from tests.waiting import eventually

DEADLINE = 30
OLD_NAMES: Mapping[str, set[str]] = {
    'version-1': {
        'aioslsk.client.SoulSeekClient',
        'aioslsk.commands.PrivateMessageCommand',
        'aioslsk.events.PrivateMessageEvent',
        'aioslsk.events.PrivateMessageEvent.message',
        'aioslsk.settings.CredentialsSettings',
        'aioslsk.settings.Settings',
        'aioslsk.settings.SharesSettings',
        'aioslsk.transfer.model.Transfer.is_finalized',
        'client.events.register',
        'client.execute',
        'client.login',
        'client.searches.search',
        'client.start',
        'client.transfers.download',
    },
    'version-1-settings': {'aioslsk.settings.Settings'},
}
"""What ``scan`` finds in them, a name that never was is not in it"""
EXAMPLES = [example for example in examples() if example.name not in OLD_NAMES]


# What has to happen before an example, or while it runs


def before_load_config(world: World) -> None:
    (world.root / 'settings.json').write_text(json.dumps(world.config('my_user').to_dict()))


def before_convert_settings(world: World) -> None:
    settings = {
        'credentials': {'username': 'my_user', 'password': 'Secret123'},
        'shares': {'download': str(world.root / 'downloads')},
    }
    (world.root / 'v1-settings.json').write_text(json.dumps(settings))


def before_import_data(world: World) -> None:
    write_shares(world.root / 'old' / 'shares_index', SharedDirectory(world.root / 'music', 'abcde', {}))
    write_transfers(world.root / 'old' / 'transfers')


async def during_events(world: World) -> None:
    """One for ``wait_for``, and then what the stream has"""
    friend = world.of('my_friend')
    await eventually(lambda: 'subscription' in world.names)
    while 'event' not in world.names:
        await friend.chat.send('my_user', 'Hi!')
        await asyncio.sleep(0.01)

    await eventually(lambda: 'stream' in world.names)
    client = world.names['client']
    await client.rooms.join('my room')
    transfer = await client.transfers.download('my_friend', 'Music\\Artist\\01 - Track.flac')
    await transfer.wait()
    await eventually(lambda: 'done :' in world.words and 'TransferStateChanged' in world.words)
    await client.stop()  # which ends the stream


async def during_search(world: World) -> None:
    """The time of the search passes when the friend has answered"""
    client = world.names.get('client')
    while client is None or not any(search.results for search in client.search.active):
        await asyncio.sleep(0)
        client = client or next((c for c in world.clients if c is not world.of('my_friend')), None)

    await world.clock.advance(31)


async def during_disconnected(world: World) -> None:
    await eventually(lambda: 'on_state' in world.names)
    peer = world.server.find_peer_by_name('my_user')
    await peer.send_message(m.Kicked.Response())
    await peer.disconnect()


async def during_progress(world: World) -> None:
    """Slow enough to still be busy after a second"""
    await eventually(lambda: 'on_progress' in world.names)
    friend = world.of('my_friend')
    network = replace(friend.config.network, limits=LimitsConfig(upload_kbps=10))
    await friend.update_config(replace(friend.config, network=network))
    transfer = await world.names['client'].transfers.download('my_friend', 'Music\\Artist\\01 - Track.flac')
    while transfer.state is not TransferState.COMPLETE:
        await world.clock.advance(0.5)


async def during_queued(world: World) -> None:
    """A download from a user who is not there"""
    await eventually(lambda: 'print_queued' in world.names)
    away = await world.start('away')
    await away.stop()
    transfer = await world.names['client'].transfers.download('away', 'Music\\Artist\\01 - Track.flac')
    await eventually(lambda: transfer.snapshot().queue.waiting_for is not None)
    world.names['print_queued'](transfer)


async def during_wishlist(world: World) -> None:
    await eventually(lambda: 'on_started' in world.names)
    await world.clock.advance(3600)


async def during_chat(world: World) -> None:
    await eventually(lambda: 'Hi!' in world.heard)
    await world.of('my_friend').chat.send('my_user', 'Are you there?')


async def during_raw(world: World) -> None:
    friend = world.of('my_friend')
    await eventually(lambda: 'messages' in world.names)
    await friend.chat.send('my_user', 'Hi!')
    await eventually(lambda: 'my_friend Hi!' in world.words)
    await world.names['client'].stop()


BEFORE: Mapping[str, Callable[[World], None]] = {
    'load-config': before_load_config,
    'convert-settings': before_convert_settings,
    'import-data': before_import_data,
}
DURING: Mapping[str, Callable[[World], Awaitable[None]]] = {
    'events': during_events,
    'search-stream': during_search,
    'version-2': during_search,
    'raw': during_raw,
    'disconnected': during_disconnected,
    'progress': during_progress,
    'queued': during_queued,
    'wishlist': during_wishlist,
    'chat': during_chat,
}


# What an example did


@dataclass(frozen=True, slots=True)
class Done:
    """What to look at after an example

    :param printed: texts that it printed
    :param check: looks at the rest
    """

    printed: tuple[str, ...] = ()
    check: Callable[[World], object] | None = None


def downloaded(world: World) -> bool:
    return (world.root / 'downloads' / '01 - Track.flac').read_bytes() == TRACK


def policy(world: World) -> object:
    decide = world.names['by_first_letter']
    return str(decide(DestinationRequest('u', 'Music\\a.mp3', 1)).directory) == 'A'


def uploads(world: World) -> bool:
    friends = world.names['FriendsFirst']()

    class Someone:
        friend = False

    class Friend:
        friend = True

    large = UploadRequest('u', 'a', Path('a'), 2**31)
    return (
        friends.allow(large, Someone) == Reject(RejectReason.TOO_MANY_MEGABYTES)
        and friends.allow(large, Friend) == Allow()
        and friends.rank(None, Friend) > friends.rank(None, Someone)
    )


def writes_fields(world: World) -> bool:
    record = logging.makeLogRecord({'msg': 'a line', 'username': 'alice', 'port': 2234})
    line = json.loads(world.names['handler'].format(record))
    return {'message': 'a line', 'username': 'alice', 'port': 2234}.items() <= line.items()


def only_shows_alice(world: World) -> bool:
    handler = world.names['handler']
    records = [logging.makeLogRecord(fields) for fields in ({'username': 'alice'}, {'username': 'bob'}, {})]
    return [bool(handler.filter(record)) for record in records] == [True, False, False]


def client_of(world: World) -> Client:
    return world.names['client']


DONE: Mapping[str, Done] = {
    'quick-start': Done(('complete', '01 - Track.flac'), lambda w: downloaded(w) and w.heard == ['Hi!']),
    'start-with': Done(check=lambda w: w.heard == ['Hi!']),
    'start-stop': Done(('logged in as my_user',)),
    'disconnected': Done(('ClientState.READY -> ClientState.DISCONNECTED', 'in use somewhere else')),
    'update-config': Done(check=lambda w: client_of(w).config.network.limits.upload_kbps == 500),
    'save-config': Done(
        check=lambda w: (w.root / 'settings.json').exists()
        and json.loads((w.root / 'settings.json').read_text())['users']['friends'] == ['my_friend']
    ),
    'load-config': Done(check=lambda w: w.names['config'] == w.config('my_user')),
    'events': Done(('my_friend says Hi!', 'done :', 'RoomJoined', 'TransferAdded')),
    'search-stream': Done((f'my_friend Music\\Artist\\01 - Track.flac {len(TRACK)}',)),
    'search-collect': Done(('1 users have it',)),
    'wishlist': Done(
        ('searching for rare artist',),
        lambda w: [entry.query for entry in client_of(w).search.wishlist.entries] == ['rare artist'],
    ),
    'download': Done(('complete', '01 - Track.flac'), downloaded),
    'manage': Done(('Music\\Artist\\01 - Track.flac',), lambda w: downloaded(w) and not client_of(w).transfers.list()),
    'progress': Done(('Music\\Artist\\01 - Track.flac', f'of {len(TRACK)}')),
    'queued': Done(('user is offline : away',)),
    'read-download': Done(check=lambda w: w.names['digest'].digest() == hashlib.sha256(TRACK).digest()),
    'download-directory': Done((str(Path('Artist') / '01 - Track.flac'),)),
    'destination-policy': Done(check=policy),
    'share': Done(('ShareStats',), lambda w: [d.alias for d in client_of(w).shares.directories] == ['My music']),
    'upload-policy': Done(check=uploads),
    'attribute-extractor': Done(check=lambda w: w.names['nothing'](Path('a')) is None),
    'browse': Done((f'Music\\Artist\\01 - Track.flac {len(TRACK)}',)),
    'open-shares': Done(
        ('complete 1 files', 'Music 0', f'Music\\Artist\\01 - Track.flac {len(TRACK)}'),
    ),
    'watch': Done(("name='my_friend'",)),
    'user-info': Done((f'{UserStatus.ONLINE} 1', 'I share music 0')),
    'friends': Done(("frozenset({'my_friend'})", "'someone'"), lambda w: not client_of(w).users.blocked),
    'chat': Done(check=lambda w: 'I am not here' in w.heard),
    'rooms': Done(("dict_keys(['my_user'])",), lambda w: not client_of(w).rooms.joined),
    'auto-join': Done(("('my room',)",)),
    'interests': Done(('my_friend', "('jazz',)")),
    'session': Done(
        ('my_user', 'privileges left :', 'searches come from'), lambda w: client_of(w).config.credentials.password == 'Secret456'
    ),
    'raw': Done(('my_friend Hi!', 'UserStats')),
    'errors': Done(('the user cannot be reached',)),
    'logging': Done(check=lambda w: logging.getLogger('aioslsk').level == logging.INFO),
    'logging-filter': Done(check=only_shows_alice),
    'logging-fields': Done(check=writes_fields),
    'settings': Done(check=lambda w: w.names['config'].transfers.upload_slots == 4),
    'mock-server': Done(check=lambda w: w.names['network'].server_host == 'localhost'),
    'version-2': Done(check=lambda w: downloaded(w) and w.heard == ['Done']),
    'convert-settings': Done(check=lambda w: w.names['config'].data_dir == w.root / 'aioslsk' and w.printed),
    'import-data': Done(('0 files 0 transfers',)),
}


def test_every_example_is_found_and_has_a_name():
    found = examples()

    assert len(found) == count_blocks()
    assert [example for example in found if not example.is_named] == []
    names = [example.name for example in found]
    assert len(set(names)) == len(names)
    assert set(names) == {*DONE, *OLD_NAMES}


@pytest.mark.parametrize('example', EXAMPLES, ids=lambda example: example.name)
async def test_an_example(world: World, example: Example):
    done = DONE[example.name]
    await world.start_friend()
    if example.name in BEFORE:
        BEFORE[example.name](world)

    async with asyncio.timeout(DEADLINE):
        async with asyncio.TaskGroup() as tasks:
            if example.name in DURING:
                tasks.create_task(DURING[example.name](world))

            await world.run(example)

        try:
            await eventually(lambda: all(text in world.words for text in done.printed))

        except AssertionError:
            pytest.fail(f"not everything was printed:\n{world.words}")

        await eventually(lambda: done.check is None or done.check(world))


@pytest.mark.parametrize(
    'example', [example for example in examples() if example.name in OLD_NAMES], ids=lambda example: example.name
)
def test_an_example_for_version_1_uses_what_has_a_replacement(example: Example):
    findings = scan_source(example.code)

    assert {finding.old for finding in findings} == OLD_NAMES[example.name], "one is not a name of version 1"
    assert [finding for finding in findings if finding.note == NOT_PUBLIC] == []
    assert {finding.old for finding in findings if not finding.new} <= {'client.execute'}, "it has a note"
