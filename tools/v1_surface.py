"""List the public names of version 1, for the test of the migration table

Version 1 has the same package name, so this runs with the source of its last
release instead of ours. The result is committed, version 1 does not change::

    git worktree add ../aioslsk-v1 v1.7.4
    PYTHONPATH=../aioslsk-v1/src python tools/v1_surface.py > tests/unit/snapshots/v1_surface.json
"""

import dataclasses
import enum
import importlib
import inspect
import json
import sys
from typing import Any, TypeVar

from pydantic import BaseModel

MODULES: tuple[str, ...] = (
    'client',
    'commands',
    'events',
    'exceptions',
    'log_utils',
    'naming',
    'network.connection',
    'network.network',
    'peer',
    'room.model',
    'search.model',
    'session',
    'settings',
    'shares.cache',
    'shares.model',
    'transfer.cache',
    'transfer.interface',
    'transfer.model',
    'transfer.state',
    'user.model',
    'utils',
)
"""The modules that an application imports names from"""
MANAGERS: dict[str, str] = {
    'users': 'user.manager.UserManager',
    'rooms': 'room.manager.RoomManager',
    'interests': 'interest.manager.InterestManager',
    'shares': 'shares.manager.SharesManager',
    'transfers': 'transfer.manager.TransferManager',
    'peers': 'peer.PeerManager',
    'searches': 'search.manager.SearchManager',
    'server_manager': 'server.ServerManager',
    'network': 'network.network.Network',
    'distributed_network': 'distributed.DistributedNetwork',
    'events': 'events.EventBus',
}
"""The attributes of the client that are objects with methods"""


def load(path: str) -> Any:
    module, _, name = path.rpartition('.')
    return getattr(importlib.import_module(f'aioslsk.{module}'), name)


def members(cls: type) -> list[str]:
    """The methods, properties and fields that version 1 gives a class"""
    names: set[str] = set()
    for base in cls.__mro__:
        if base.__module__.startswith('aioslsk.'):
            names |= vars(base).keys() | getattr(base, '__annotations__', {}).keys()

    return sorted(name for name in names if not name.startswith('_'))


def attributes(cls: type) -> list[str]:
    """What ``__init__`` puts on the object, for a class that is no dataclass"""
    ours = getattr(cls.__init__, '__module__', '').startswith('aioslsk.') and not dataclasses.is_dataclass(cls)
    source = inspect.getsource(cls.__init__) if ours else ''
    lines = (line.strip() for line in source.splitlines())
    names = (line.removeprefix('self.').partition(' ')[0].rstrip(':') for line in lines if line.startswith('self.'))
    return sorted({name for name in names if name.isidentifier() and not name.startswith('_')})


def settings(cls: type[BaseModel], prefix: str = '') -> dict[str, Any]:
    """The fields with what they are when nobody sets them"""
    found: dict[str, Any] = {}
    for name, info in cls.model_fields.items():
        kind = info.annotation
        if isinstance(kind, type) and issubclass(kind, BaseModel):
            found.update(settings(kind, f'{prefix}{name}.'))
            continue

        default = None if info.is_required() else info.get_default(call_default_factory=True)
        default = sorted(default) if isinstance(default, set) else default
        found[prefix + name] = default.value if isinstance(default, enum.Enum) else default

    # It is where version 1 was started
    if not prefix:
        found['shares.download'] = None

    return found


def surface() -> dict[str, Any]:
    names: dict[str, list[str]] = {}
    for module_name in MODULES:
        module = importlib.import_module(f'aioslsk.{module_name}')
        for name, value in vars(module).items():
            if name.startswith('_') or getattr(value, '__module__', None) != module.__name__:
                continue

            if isinstance(value, TypeVar):
                continue

            # The settings are listed by the path of their fields
            own = isinstance(value, type) and module_name != 'settings'
            names[f'{module_name}.{name}'] = sorted({*members(value), *attributes(value)}) if own else []

    # Their members are listed by the attribute of the client
    names |= {path: [] for path in MANAGERS.values()}
    managers = {
        attribute: sorted({*members(load(path)), *attributes(load(path))}) for attribute, path in MANAGERS.items()
    }
    return {'names': names, 'client': managers, 'settings': settings(load('settings.Settings'))}


if __name__ == '__main__':
    json.dump(surface(), sys.stdout, indent=1, sort_keys=True)
    print()
