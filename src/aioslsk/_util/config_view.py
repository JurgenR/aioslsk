"""Typed access to a slice of the configuration"""

from __future__ import annotations

from collections.abc import Callable
from typing import Generic, TypeVar

T = TypeVar('T')
U = TypeVar('U')


class ConfigView(Generic[T]):
    """Reads one slice of the configuration at the moment it is used

    A component keeps the view and calls it every time it needs the value. It
    never keeps the value itself, so a changed setting is seen at the next
    use:

    .. code-block:: python

        config: ConfigView[TransferConfig] = ...
        limit = config().upload_slots

    This module knows nothing about ``Config``: the composition root builds
    the first view from the config holder and derives slices with
    :meth:`select`
    """

    def __init__(self, getter: Callable[[], T]) -> None:
        self._getter: Callable[[], T] = getter

    def __call__(self) -> T:
        return self._getter()

    def select(self, fn: Callable[[T], U]) -> ConfigView[U]:
        """A view of a part of this view

        Example: ``view.select(lambda c: c.transfers)``
        """
        getter = self._getter
        return ConfigView(lambda: fn(getter()))

    @classmethod
    def fixed(cls, value: T) -> ConfigView[T]:
        """A view that always returns ``value``, for tests"""
        return cls(lambda: value)
