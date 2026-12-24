"""Public API snapshot

The ``__all__`` of the public modules and the signature of what they export,
compared with a committed file. A breaking change shows up in review as a
change to ``snapshots/public_api.json``

To accept a deliberate change::

    UPDATE_SNAPSHOT=1 uv run pytest tests/unit/test_public_api.py
"""

import dataclasses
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

CONTEXT_MANAGER_METHODS = {'__aenter__', '__aexit__', '__aiter__', '__anext__', '__enter__', '__exit__'}

PUBLIC_MODULES = [
    'aioslsk',
    'aioslsk.config',
    'aioslsk.errors',
    'aioslsk.events',
    'aioslsk.hooks',
    'aioslsk.migrate',
    'aioslsk.protocol',
    'aioslsk.storage',
]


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


def describe_members(cls: type) -> dict[str, str]:
    """The public methods and properties of a class, the fields of plain data are
    in its signature
    """
    if issubclass(cls, (enum.Enum, BaseException)):
        return {}

    fields = {field.name for field in dataclasses.fields(cls)} if dataclasses.is_dataclass(cls) else set()
    members: dict[str, str] = {}
    for name in sorted(dir(cls)):
        if name in fields or (name.startswith('_') and name not in CONTEXT_MANAGER_METHODS):
            continue
        member = inspect.getattr_static(cls, name)
        if isinstance(member, property):
            hints = typing.get_type_hints(member.fget) if member.fget else {}
            returned = hints.get('return')
            # A union is a class with a name on some Python versions and not on others
            shown = returned.__name__ if isinstance(returned, type) else returned
            members[name] = f"property -> {shown}"
        elif inspect.isfunction(member):
            kind = 'async def' if inspect.iscoroutinefunction(member) else 'def'
            members[name] = f"{kind}{inspect.signature(member)}"
        elif isinstance(member, classmethod):
            members[name] = f"classmethod def{inspect.signature(member.__func__)}"
    return members


def current_api() -> dict[str, dict[str, str]]:
    api: dict[str, dict[str, str]] = {}
    for name in PUBLIC_MODULES:
        module = importlib.import_module(name)
        entries: dict[str, str] = {}
        for export in sorted(module.__all__):
            obj = getattr(module, export)
            entries[export] = describe(obj)
            if isinstance(obj, type):
                entries.update({f"{export}.{member}": text for member, text in describe_members(obj).items()})
        api[name] = entries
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


NOT_PATHS = {
    ('aioslsk.config.SharesConfig', 'exclude'),
    ('aioslsk.DirectoryListing', 'directory'),
    ('aioslsk.ScanIssue', 'path'),
    ('aioslsk.ShareScanResult', 'path'),
    ('aioslsk.SharedDirectorySnapshot', 'path'),
    ('aioslsk.SharedDirectorySnapshot', 'exclude'),
    ('aioslsk.RemoteDirectory', 'path'),
    ('aioslsk.RemoteShares.files', 'directory'),
}
"""Has the name of a path parameter but holds rules, which check their own
paths, or is a value that the library gives: always a ``Path``, or a ``str``
for a remote path. Or it asks for a remote path
"""
PATH_PARAMETERS = {'path', 'paths', 'directory', 'data_dir', 'incomplete_directory', 'exclude'}


def public_callables():
    for name in PUBLIC_MODULES:
        module = importlib.import_module(name)
        for export in module.__all__:
            obj = getattr(module, export)
            if inspect.isclass(obj):
                yield f"{name}.{export}", obj
                for member in dir(obj):
                    if not member.startswith('_') and inspect.isfunction(inspect.getattr_static(obj, member)):
                        yield f"{name}.{export}.{member}", getattr(obj, member)
            elif inspect.isfunction(obj):
                yield f"{name}.{export}", obj


def test_every_path_parameter_is_annotated_strpath():
    wrong: list[str] = []
    for qualified_name, obj in public_callables():
        try:
            hints = typing.get_type_hints(obj)
        except (TypeError, NameError):
            continue
        for parameter, hint in hints.items():
            if (qualified_name, parameter) in NOT_PATHS:
                continue

            if parameter in PATH_PARAMETERS and 'StrPath' not in repr(hint) and 'PathLike' not in repr(hint):
                wrong.append(f"{qualified_name}({parameter}: {hint})")

    assert not wrong, wrong
