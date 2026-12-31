"""Log lines that also have their data as fields

What a line is about, such as a connection, tells its fields. They are put on
the record of the line, so a formatter can write them and a filter can use them
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any, Protocol, TypeAlias, runtime_checkable

__all__ = ['FieldLogger', 'LogFields', 'Loggable']

LogFields: TypeAlias = Mapping[str, str | int]
"""Fields by name. A name cannot be one that a record has of itself, such as
``name``, ``args`` or ``filename``
"""


@runtime_checkable
class Loggable(Protocol):
    """Something that log lines are about"""

    def log_fields(self) -> LogFields: ...


class FieldLogger(logging.LoggerAdapter[logging.Logger]):
    """A logger that takes the fields from the arguments of a line

    Every argument that is :class:`Loggable` gives its fields, of two with the
    same name the first counts. Fields given with ``extra`` go before those.
    Nothing is collected for a line that is not logged
    """

    def __init__(self, name: str) -> None:
        super().__init__(logging.getLogger(name), {})

    def log(self, level: int, msg: object, *args: object, **kwargs: Any) -> None:
        if not self.isEnabledFor(level):
            return

        fields: dict[str, object] = {}
        for arg in reversed(args):
            if isinstance(arg, Loggable):
                fields.update(arg.log_fields())

        fields.update(kwargs.pop('extra', None) or {})
        # The line is of who called this, and not of this method
        kwargs['stacklevel'] = kwargs.get('stacklevel', 1) + 1
        self.logger.log(level, msg, *args, extra=fields, **kwargs)
