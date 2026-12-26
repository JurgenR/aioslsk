"""What is known about our place in the distributed network"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ['DistributedSnapshot']


@dataclass(frozen=True, slots=True)
class DistributedSnapshot:
    """Our place in the network that searches are passed on through, as it is
    now

    Everybody gets the searches of others from a parent and passes them on to
    their children. Who has no parent is the root of a branch, and gets them
    from the server
    """

    parent: str | None = None
    """The user that we get searches from, ``None`` while we have no parent"""
    children: tuple[str, ...] = ()
    """The users that we pass searches on to"""
    max_children: int = 0
    """How many children we take, which follows from our upload speed. There
    can be more for a while when it goes down
    """
    branch_root: str | None = None
    """The user that our branch starts with, which is ourselves without a
    parent. ``None`` when we are not in the network
    """
    branch_level: int | None = None
    """How far we are from the root, 0 when that is ourselves. ``None`` when we
    are not in the network
    """
