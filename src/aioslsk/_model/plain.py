"""Values as what JSON can hold, and back

Works for the frozen dataclasses of the configuration, by their annotations
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping, Sequence
import dataclasses
from datetime import timedelta
import enum
import os
import types
import typing
from typing import Any, TypeVar

__all__ = ['from_plain', 'to_plain']

T = TypeVar('T')

SCALARS: tuple[type, ...] = (bool, int, float, str, bytes, timedelta)
UNIONS: tuple[object, ...] = (types.UnionType, typing.Union)


def to_plain(value: object) -> Any:
    """What JSON can hold, with every field of a dataclass by its name"""
    if dataclasses.is_dataclass(value):
        return {field.name: to_plain(getattr(value, field.name)) for field in dataclasses.fields(value)}

    if isinstance(value, enum.Flag):
        return [_flag_name(flag) for flag in type(value) if flag in value]

    if isinstance(value, enum.Enum):
        return value.value

    if isinstance(value, timedelta):
        return value.total_seconds()

    if isinstance(value, bytes):
        return base64.b64encode(value).decode('ascii')

    if isinstance(value, os.PathLike):
        return os.fspath(value)

    if isinstance(value, Mapping):
        return {key: to_plain(item) for key, item in value.items()}

    if isinstance(value, frozenset):
        return sorted(to_plain(item) for item in value)

    if isinstance(value, tuple):
        return [to_plain(item) for item in value]

    return value


def from_plain(cls: type[T], values: object, path: str = '') -> T:
    """Build a dataclass from what :func:`to_plain` made of one. A field that is
    not there has its default

    The errors name the place and what belongs there, never the value: it can
    be a password

    :param path: the place of the values, for the errors
    :raise ValueError: a value is not valid, or there is no such field
    """
    if not isinstance(values, Mapping):
        raise _wrong(path, "an object with fields")

    fields = {field.name: field for field in dataclasses.fields(typing.cast(Any, cls))}
    for name in values:
        if name not in fields:
            raise ValueError(f"{_join(path, str(name))} does not exist, there is : {', '.join(fields)}")

    hints = typing.get_type_hints(cls)
    arguments = {name: _build(hints[name], value, _join(path, name)) for name, value in values.items()}
    for name, field in fields.items():
        required = field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING
        if required and name not in arguments:
            raise ValueError(f"{_join(path, name)} is missing")

    try:
        return cls(**arguments)

    except ValueError as exc:
        raise ValueError(f"{path} : {exc}" if path else str(exc)) from exc


def _build(hint: Any, value: object, path: str) -> object:
    """The value of a field with this annotation"""
    origin = typing.get_origin(hint)
    if origin in UNIONS:
        return _build_union(typing.get_args(hint), value, path)

    if origin is tuple or origin is frozenset:
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
            raise _wrong(path, "a list")

        item_hint = typing.get_args(hint)[0]
        return origin(_build(item_hint, item, f"{path}[{index}]") for index, item in enumerate(value))

    if isinstance(origin, type) and issubclass(origin, Mapping):
        if not isinstance(value, Mapping):
            raise _wrong(path, "an object")

        item_hint = typing.get_args(hint)[1]
        return {name: _build(item_hint, item, _join(path, str(name))) for name, item in value.items()}

    if dataclasses.is_dataclass(hint):
        return from_plain(typing.cast(type, hint), value, path)

    if origin is not None or not isinstance(hint, type):
        raise _unsupported(path, hint)

    if issubclass(hint, enum.Flag):
        return _build_flag(hint, value, path)

    if issubclass(hint, enum.Enum):
        values = [member.value for member in hint]
        if value not in values:
            raise _wrong(path, f"one of {', '.join(values)}")

        return hint(value)

    return _build_scalar(hint, value, path)


def _build_union(hints: tuple[Any, ...], value: object, path: str) -> object:
    """A value that can be ``None``, or a path"""
    others = [hint for hint in hints if hint is not types.NoneType]
    if value is None and len(others) < len(hints):
        return None

    # The one annotation with more than one type is that of a path
    if len(others) > 1:
        if str not in others:
            raise _unsupported(path, hints)

        return value if isinstance(value, os.PathLike) else _build(str, value, path)

    return _build(others[0], value, path)


def _build_flag(cls: type[enum.Flag], value: object, path: str) -> enum.Flag:
    flags = {_flag_name(flag): flag for flag in cls}
    wrong = _wrong(path, f"a list with any of {', '.join(flags)}")
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise wrong

    result = cls(0)
    for name in value:
        if not isinstance(name, str) or name not in flags:
            raise wrong

        result |= flags[name]

    return result


def _build_scalar(hint: Any, value: object, path: str) -> object:
    # A bool is an int for Python, a setting that is a number is not on or off
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if hint not in SCALARS:
        raise _unsupported(path, hint)

    if hint is timedelta:
        if not isinstance(value, (int, float)) or not is_number:
            raise _wrong(path, "a number of seconds")

        try:
            return timedelta(seconds=value)

        except (OverflowError, ValueError) as exc:
            raise _wrong(path, "a number of seconds that is not this large") from exc

    if hint is bytes:
        try:
            return base64.b64decode(value if isinstance(value, str) else '?', validate=True)

        except (binascii.Error, ValueError) as exc:
            raise _wrong(path, "a text in base64") from exc

    if hint is bool and not isinstance(value, bool):
        raise _wrong(path, "true or false")

    if hint is int and not (is_number and isinstance(value, int)):
        raise _wrong(path, "a whole number")

    if hint is float and not is_number:
        raise _wrong(path, "a number")

    if hint is str and not isinstance(value, str):
        raise _wrong(path, "a text")

    return value


def _flag_name(flag: enum.Flag) -> str:
    assert flag.name is not None
    return flag.name.lower()


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _wrong(path: str, expected: str) -> ValueError:
    return ValueError(f"{path or 'the value'} has to be {expected}")


def _unsupported(path: str, hint: object) -> TypeError:
    return TypeError(f"{path} has an annotation that is not supported : {hint}")
