"""The table of the names of version 1 is complete, and its replacements exist"""

from __future__ import annotations

from collections import Counter
import dataclasses
import importlib
import json
from pathlib import Path
import typing

import pytest

from aioslsk import Client
from aioslsk.config import Config
from aioslsk.migrate._names import NAMES, find

SURFACE = json.loads((Path(__file__).parents[1] / 'snapshots' / 'v1_surface.json').read_text())
CLIENT = 'client.SoulSeekClient'
# What applications have an instance of, listed by the attribute it is in
BY_ATTRIBUTE = {'client.SoulSeekClient', 'events.EventBus', 'network.network.Network', 'peer.PeerManager'}


def names_of_version_1() -> set[str]:
    names = {f'settings.{name}' for name in SURFACE['settings']}
    # An alias, it is not in what version 1 writes
    names.add('settings.searches.max_results')
    names |= {f'client.{name}' for name in SURFACE['names'][CLIENT]}
    for attribute, members in SURFACE['client'].items():
        names |= {f'client.{attribute}.{member}' for member in members}

    for owner, members in SURFACE['names'].items():
        names.add(f'aioslsk.{owner}')
        if owner not in BY_ATTRIBUTE:
            names |= {f'aioslsk.{owner}.{member}' for member in members}

    return names


def member_of(owner: object, name: str) -> object:
    """What a member of a class is: the class of a property or field, or the
    function itself
    """
    if dataclasses.is_dataclass(owner) and name in {field.name for field in dataclasses.fields(owner)}:
        return typing.get_type_hints(owner)[name]

    found = getattr(owner, name)
    if isinstance(found, property):
        assert found.fget is not None
        return typing.get_type_hints(found.fget)['return']

    return found


def look_up(name: str) -> object:
    """
    :raise AttributeError: there is no such name
    """
    root, *parts = name.split('.')
    if root == 'client':
        found: object = Client

    elif root == 'config':
        found = Config

    else:
        found = importlib.import_module(root)

    for part in parts:
        if isinstance(found, type(importlib)) and part in ('config', 'events', 'errors', 'hooks', 'protocol'):
            found = importlib.import_module(f'{found.__name__}.{part}')
            continue

        if isinstance(found, type(importlib)):
            assert part in getattr(found, '__all__', [part]), f"{part} is not public"

        found = member_of(found, part)

    return found


def exists(name: str) -> bool:
    owner, _, last = name.rpartition('.')
    if owner.startswith('aioslsk.errors.'):
        # Errors keep what they are given, there is nothing on the class
        return last in look_up(owner).__init__.__annotations__  # type: ignore[attr-defined]

    try:
        look_up(name)

    except (AttributeError, KeyError, AssertionError):
        return False

    return True


def test_every_name_of_version_1_is_in_the_table():
    assert sorted(name for name in names_of_version_1() if find(name) is None) == []


def test_the_table_has_no_other_names():
    assert sorted({name.old for name in NAMES} - names_of_version_1()) == []


def test_no_name_is_in_the_table_twice():
    counts = Counter(name.old for name in NAMES)

    assert [name for name, count in counts.items() if count > 1] == []


def test_the_replacements_exist():
    assert [(name.old, new) for name in NAMES for new in name.new if not exists(new)] == []


@pytest.mark.parametrize(
    'name',
    [
        'aioslsk.Nothing',
        'aioslsk.events.RoomJoined.nothing',
        'aioslsk.errors.AuthenticationError.nothing',
        'client.nothing',
        'client.rooms.nothing',
        'config.network.nothing',
        'aioslsk.config.Nothing',
    ],
)
def test_a_name_that_does_not_exist_is_seen(name: str):
    assert not exists(name)


def test_without_a_replacement_there_is_a_reason():
    assert [name.old for name in NAMES if not name.new and not name.note] == []


def test_a_member_is_found_with_its_class():
    command = find('aioslsk.commands.JoinRoomCommand.room')

    assert command is not None and command.new == ('client.rooms.join',)
    assert find('aioslsk.commands.NoCommand') is None
    assert find('aioslsk.user.model.User.nothing') is None
