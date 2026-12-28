from __future__ import annotations

import pytest

from aioslsk._util.text import on_one_line


@pytest.mark.parametrize(
    ('text', 'shown'),
    [
        ('', ''),
        ('music\\Björk - 01 日本.mp3', 'music\\Björk - 01 日本.mp3'),
        ('a\nb\r\x1b[31mc\u2028', 'a\ufffdb\ufffd\ufffd[31mc\ufffd'),
    ],
)
def test_a_name_stays_on_its_line(text: str, shown: str):
    assert on_one_line(text) == shown
