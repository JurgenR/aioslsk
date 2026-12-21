"""The signals of the library are a short list, a new one is a reviewed change

Signals are how a lower service tells a higher one something, so each one is a
dependency that does not show in the imports
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / 'src' / 'aioslsk'

SIGNALS = {
    'server-closed',
    'transfers.added',
    'transfers.changed',
    'transfers.removed',
    'users.privileges_changed',
    'users.stats_updated',
    'users.status_changed',
}


def signal_names() -> set[str]:
    names: set[str] = set()
    for path in ROOT.rglob('*.py'):
        if path.name == 'signal.py':
            continue

        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'Signal':
                assert node.args and isinstance(node.args[0], ast.Constant), f"{path} : give the signal a name"
                names.add(node.args[0].value)

    return names


def test_the_signals_are_the_ones_that_were_reviewed():
    assert signal_names() == SIGNALS
