"""Hooks that an application writes as code, for :class:`.Client`

This module is provisional: signatures may change in a minor release, with an
entry in the changelog
"""

from ._model.hooks import Destination, DestinationPolicy, DestinationRequest
from ._model.paths import sanitize_path_component

__all__ = [
    'Destination',
    'DestinationPolicy',
    'DestinationRequest',
    'sanitize_path_component',
]
