"""The quick start of the readme uses the library as it is"""

import ast
from pathlib import Path
import re

from aioslsk import Client, Config, Credentials

README = Path(__file__).resolve().parents[2] / 'README.rst'


def quick_start() -> str:
    text = README.read_text()
    section = text[text.index('Quick Start') :]
    block = re.search(r'\.\. code-block:: python\n\n((?:    .*\n|\n)+)', section)
    assert block is not None, "the quick start has no code"
    return '\n'.join(line[4:] for line in block.group(1).splitlines())


def test_the_quick_start_is_python_that_imports_what_exists():
    tree = ast.parse(quick_start())

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = __import__(node.module or '', fromlist=[alias.name for alias in node.names])
            for alias in node.names:
                assert hasattr(module, alias.name), f"{node.module} has no {alias.name}"


def test_the_quick_start_calls_what_the_client_has():
    code = quick_start()
    assert 'client.chat.send(' in code and 'client.transfers.download(' in code

    client = Client(Config(Credentials('my_user', 'Secret123')))

    assert callable(client.chat.send)
    assert callable(client.transfers.download)
    assert hasattr(client, 'events')
