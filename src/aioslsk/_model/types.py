"""Identifiers"""

from __future__ import annotations

from typing import NewType

__all__ = ['TransferId']

TransferId = NewType('TransferId', int)
"""The id of a transfer, stable across restarts and never given out twice"""
