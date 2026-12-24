"""The parts of the documentation that are made from the code"""

from __future__ import annotations

from collections import Counter
import importlib.util
import json
from types import ModuleType

import pytest

from aioslsk import Config
from aioslsk.migrate._names import NAMES
from tests.docs_examples import ROOT

DOCS = ROOT / 'docs' / 'source'


@pytest.fixture(scope='module')
def reference() -> ModuleType:
    spec = importlib.util.spec_from_file_location('reference', DOCS / '_exts' / 'reference.py')
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_name_is_in_one_table_of_the_guide(reference: ModuleType):
    page = (DOCS / 'MIGRATING.rst').read_text(encoding='utf-8')
    tables = [line.split('::')[1].strip() for line in page.splitlines() if line.startswith('.. migration-table::')]

    assert sorted(tables) == sorted([*reference.TABLES, reference.REMOVED])
    shown = Counter(name.old for table in tables for name in reference.names_in(table))
    assert shown == Counter(name.old for name in NAMES)


def test_what_has_no_replacement_says_why(reference: ModuleType):
    assert [name.old for name in reference.names_in(reference.REMOVED) if not name.note] == []


def test_the_defaults_are_a_configuration(reference: ModuleType):
    values = json.loads(reference.default_settings())

    assert Config.from_dict(values).to_dict() == values
