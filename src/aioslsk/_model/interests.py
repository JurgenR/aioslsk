"""What the server recommends"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    'Recommendation',
    'Recommendations',
    'SimilarUser',
]


@dataclass(frozen=True, slots=True)
class Recommendation:
    """An item with the score the server gave it"""

    item: str
    score: int


@dataclass(frozen=True, slots=True)
class Recommendations:
    """What the server recommends, and what it advises against"""

    recommendations: tuple[Recommendation, ...]
    unrecommendations: tuple[Recommendation, ...] = ()


@dataclass(frozen=True, slots=True)
class SimilarUser:
    """A user with similar interests"""

    username: str
    rating: int | None = None
    """How similar, ``None`` when the server does not say"""
