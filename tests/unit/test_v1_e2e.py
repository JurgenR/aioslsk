"""Every end-to-end test of version 1 has a test of this version that takes its
place
"""

from __future__ import annotations

import ast
from functools import cache
import json
from pathlib import Path

import pytest

from tests.docs_examples import ROOT, examples
from tests.v1_e2e import DIFFERENT, EXAMPLES, TESTS

OLD = json.loads((Path(__file__).parent / 'snapshots' / 'v1_e2e_tests.json').read_text())


@cache
def names_in(file: str) -> frozenset[str]:
    """The names of the tests in a file, as pytest has them"""
    tree = ast.parse((ROOT / file).read_text(encoding='utf-8'))
    found = set()
    for node in tree.body:
        members = node.body if isinstance(node, ast.ClassDef) else [node]
        prefix = f'{node.name}::' if isinstance(node, ast.ClassDef) else ''
        found |= {
            f'{prefix}{member.name}'
            for member in members
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith('test')
        }

    return frozenset(found)


def test_every_test_of_version_1_is_there():
    assert {file: sorted(tests) for file, tests in TESTS.items()} == OLD


def test_what_is_different_is_about_a_test():
    assert set(DIFFERENT) <= {test for tests in TESTS.values() for test in tests}


@pytest.mark.parametrize('new', sorted({new for tests in TESTS.values() for news in tests.values() for new in news}))
def test_the_test_in_its_place_exists(new: str):
    file, _, name = new.partition('::')
    if new.startswith(EXAMPLES):
        name, _, example = name.partition('[')
        assert example.removesuffix(']') in {found.name for found in examples()}

    assert name in names_in(file)


def test_every_test_has_one_in_its_place():
    assert [test for tests in TESTS.values() for test, news in tests.items() if not news] == []
