"""The code in the documentation"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import textwrap

ROOT: Path = Path(__file__).resolve().parents[1]
PAGES: tuple[Path, ...] = (
    ROOT / 'README.rst',
    ROOT / 'docs' / 'source' / 'USAGE.rst',
    ROOT / 'docs' / 'source' / 'EXAMPLES.rst',
    ROOT / 'docs' / 'source' / 'SETTINGS.rst',
    ROOT / 'docs' / 'source' / 'MIGRATING.rst',
)
BLOCK: re.Pattern[str] = re.compile(
    r'^(?P<indent> *)\.\. code-block:: python\n(?P<options>(?:(?P=indent) +:.*\n)*)\n'
    r'(?P<code>(?:(?P=indent) +\S.*\n| *\n)+)',
    re.MULTILINE,
)
NAME: re.Pattern[str] = re.compile(r':name: (\S+)')


@dataclass(frozen=True, slots=True)
class Example:
    """Python code in a page

    :param name: what the page calls it, or the place that it is in
    """

    name: str
    page: str
    line: int
    code: str
    is_named: bool


def examples() -> list[Example]:
    found = []
    for page in PAGES:
        text = page.read_text(encoding='utf-8')
        for block in BLOCK.finditer(text):
            line = text.count('\n', 0, block.start('code')) + 1
            name = NAME.search(block.group('options'))
            code = textwrap.dedent(block.group('code'))
            found.append(
                Example(name.group(1) if name else f'{page.stem}-{line}', page.name, line, code, name is not None)
            )

    return found


def count_blocks() -> int:
    """How often there is code, also what :func:`examples` does not understand"""
    return sum(page.read_text(encoding='utf-8').count('code-block:: python') for page in PAGES)
