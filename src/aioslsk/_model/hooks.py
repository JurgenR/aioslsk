"""Hooks that the application supplies as code"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .paths import StrPath

__all__ = [
    'Destination',
    'DestinationPolicy',
    'DestinationRequest',
]


@dataclass(frozen=True, slots=True)
class DestinationRequest:
    """What a destination policy is asked about"""

    username: str
    remote_path: str
    size: int | None
    """From the search or browse result, when the caller passed it"""


@dataclass(frozen=True, slots=True)
class Destination:
    """Where a policy puts a download

    The ``directory`` is the policy's own: it is checked to stay inside the
    download directory, but its names are not changed, so a policy that builds
    them from what a peer sent has to use ``sanitize_path_component``. The
    ``filename`` is made safe like any file name, under the setting for
    portable names, and room is left for a number
    """

    directory: StrPath
    """Relative to the download directory, or absolute"""
    filename: str | None = None
    """One name without a separator, ``None`` keeps the remote name"""


DestinationPolicy = Callable[[DestinationRequest], Destination]
"""Called once when a download is queued. It does no I/O"""
