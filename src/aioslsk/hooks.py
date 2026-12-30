"""Hooks that an application writes as code, for :class:`.Client`

This module is provisional: signatures may change in a minor release, with an
entry in the changelog
"""

from ._core.shares.metadata import mutagen_extractor
from ._core.transfers.uploads.upload_rules import DefaultUploadPolicy
from ._model.enums import RejectReason
from ._model.hooks import (
    Allow,
    AttributeExtractor,
    Destination,
    DestinationPolicy,
    DestinationRequest,
    Reject,
    UploadPolicy,
    UploadRequest,
)
from ._model.paths import sanitize_path_component
from ._model.shares import AudioAttributes

__all__ = [
    'Allow',
    'AttributeExtractor',
    'AudioAttributes',
    'DefaultUploadPolicy',
    'Destination',
    'DestinationPolicy',
    'DestinationRequest',
    'Reject',
    'RejectReason',
    'UploadPolicy',
    'UploadRequest',
    'mutagen_extractor',
    'sanitize_path_component',
]
