"""How many connections the system lets us have"""

from __future__ import annotations

import asyncio
import selectors
import sys

if sys.platform != 'win32':
    import resource

__all__ = ['max_connections']

SELECT_LIMIT: int = 512 if sys.platform == 'win32' else 1024
"""What ``select()`` can watch, the other ways to wait for sockets have no limit
of their own
"""


def max_connections(most: int) -> int:
    """The connections of one kind that can be open on the running loop

    A quarter of what the system allows is left for everything else: the files,
    the other kinds of connections and the application itself

    :param most: the result when the system allows more than enough
    """
    allowed = [limit for limit in (_select_limit(), _open_files_limit()) if limit is not None]
    return max(1, min([most, *(limit * 3 // 4 for limit in allowed)]))


def _select_limit() -> int | None:
    # Every loop has its own way to wait, and only this one is limited. A loop
    # that is not from asyncio does not have the attribute
    selector = getattr(asyncio.get_running_loop(), '_selector', None)
    return SELECT_LIMIT if isinstance(selector, selectors.SelectSelector) else None


def _open_files_limit() -> int | None:
    """What the process may have open, sockets are files except on Windows"""
    if sys.platform == 'win32':
        return None

    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    return None if soft == resource.RLIM_INFINITY else soft
