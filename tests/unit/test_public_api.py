"""Public API snapshot

The ``__all__`` of the public modules and the signature of what they export,
compared with a committed file. A breaking change shows up in review as a
change to ``snapshots/public_api.json``

To accept a deliberate change::

    UPDATE_SNAPSHOT=1 uv run pytest tests/unit/test_public_api.py
"""

import enum
import importlib
import inspect
import json
import os
from pathlib import Path
import types
import typing
from typing import Any

import pytest

import aioslsk

SNAPSHOT = Path(__file__).parent / 'snapshots' / 'public_api.json'

PUBLIC_MODULES = ['aioslsk', 'aioslsk.config', 'aioslsk.errors', 'aioslsk.events', 'aioslsk.protocol']


def describe(obj: Any) -> str:
    if isinstance(obj, types.UnionType):
        # The repr of a union differs between Python versions, the names of its members do not
        return f"union({', '.join(sorted(getattr(arg, '__name__', repr(arg)) for arg in typing.get_args(obj)))})"
    if isinstance(obj, type) and issubclass(obj, enum.Enum):
        return f"enum({', '.join(member.name for member in obj)})"
    if isinstance(obj, type):
        bases = ', '.join(base.__name__ for base in obj.__bases__)
        try:
            return f"class {obj.__name__}({bases}) init{inspect.signature(obj)}"
        except ValueError:  # exceptions that do not define their own __init__
            return f"class {obj.__name__}({bases})"
    if callable(obj):
        return f"def{inspect.signature(obj)}"
    return repr(obj)


def current_api() -> dict[str, dict[str, str]]:
    api: dict[str, dict[str, str]] = {}
    for name in PUBLIC_MODULES:
        module = importlib.import_module(name)
        api[name] = {export: describe(getattr(module, export)) for export in sorted(module.__all__)}
    return api


def test_public_api_matches_the_snapshot():
    api = current_api()

    if os.environ.get('UPDATE_SNAPSHOT'):
        SNAPSHOT.write_text(json.dumps(api, indent=2, sort_keys=True) + '\n')

    assert json.loads(SNAPSHOT.read_text()) == api, "public API changed: review it, then UPDATE_SNAPSHOT=1"


@pytest.mark.parametrize('name', PUBLIC_MODULES)
def test_everything_in_all_exists_and_is_public(name: str):
    module = importlib.import_module(name)

    assert len(module.__all__) == len(set(module.__all__))
    for export in module.__all__:
        assert not export.startswith('_')
        assert hasattr(module, export)


def test_top_level_package_exports_exactly_all():
    """Names without an underscore and not in ``__all__`` are modules"""
    exported = {
        name for name in vars(aioslsk) if not name.startswith('_') and not inspect.ismodule(getattr(aioslsk, name))
    }

    assert exported == set(aioslsk.__all__)


def test_package_is_typed():
    package = Path(aioslsk.__file__).parent

    assert (package / 'py.typed').is_file()
