"""Identifiers"""

from __future__ import annotations

from typing import NewType

__all__ = ['ShareId', 'TransferId']

ShareId = NewType('ShareId', int)
"""The id of a shared directory, stable while its path stays in the
configuration and never given out twice
"""

TransferId = NewType('TransferId', int)
"""The id of a transfer, stable across restarts and never given out twice"""
