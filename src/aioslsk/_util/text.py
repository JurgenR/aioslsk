"""Text that others chose, made safe to show"""

from __future__ import annotations

__all__ = ['on_one_line']

UNPRINTABLE: str = '\N{REPLACEMENT CHARACTER}'


def on_one_line(text: str) -> str:
    """The text without what cannot be printed. A user can name a file with a
    line break in it, which would look like another line in a log
    """
    if text.isprintable():
        return text

    return ''.join(character if character.isprintable() else UNPRINTABLE for character in text)
