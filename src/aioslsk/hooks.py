"""Hooks that an application writes as code, for :class:`.Client`

This module is provisional: signatures may change in a minor release, with an
entry in the changelog
"""

from ._core.shares.metadata import mutagen_extractor
from ._model.hooks import AttributeExtractor, Destination, DestinationPolicy, DestinationRequest
from ._model.paths import sanitize_path_component
from ._model.shares import AudioAttributes

__all__ = [
    'AttributeExtractor',
    'AudioAttributes',
    'Destination',
    'DestinationPolicy',
    'DestinationRequest',
    'mutagen_extractor',
    'sanitize_path_component',
]
