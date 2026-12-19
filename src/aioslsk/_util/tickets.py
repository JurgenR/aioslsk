"""Ticket generator for the protocol messages that carry one"""

from __future__ import annotations

MAX_TICKET: int = 0xFFFFFFFF


class TicketGenerator:
    """Hands out 32 bit tickets

    Tickets are unique until the counter goes around, after which it starts
    over at ``initial``
    """

    def __init__(self, initial: int = 1) -> None:
        if not 0 <= initial <= MAX_TICKET:
            raise ValueError("initial ticket must fit in 32 bits")

        self._initial: int = initial
        self._current: int = initial

    def next(self) -> int:
        self._current += 1
        if self._current > MAX_TICKET:
            self._current = self._initial
        return self._current

    def __iter__(self) -> TicketGenerator:
        return self

    def __next__(self) -> int:
        return self.next()
