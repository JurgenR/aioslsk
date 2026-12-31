"""The source checks of ``tools/check_conventions.py``

Run on the library and on samples that break each rule
"""

import importlib.util
from pathlib import Path
import sys
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location('check_conventions', ROOT / 'tools' / 'check_conventions.py')
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up
    spec.loader.exec_module(module)
    return module


tool = load_tool()


def test_library_follows_the_conventions():
    assert [str(violation) for violation in tool.check_tree(ROOT / 'src' / 'aioslsk')] == []


@pytest.mark.parametrize(
    'path, source, rule',
    [
        ('_core/x.py', 'import asyncio\nasyncio.create_task(f())\n', 'create-task'),
        ('_core/x.py', 'import asyncio\nloop = asyncio.get_running_loop()\nloop.create_task(f())\n', 'create-task'),
        ('_core/x.py', 'from asyncio import create_task\ncreate_task(f())\n', 'create-task'),
        ('_transport/x.py', 'import asyncio\nasyncio.ensure_future(f())\n', 'create-task'),
        ('_util/waiters.py', 'import asyncio\nasyncio.create_task(f())\n', 'create-task'),
        ('_core/x.py', 'import asyncio\nawait asyncio.sleep(1)\n', 'clock'),
        ('_core/x.py', 'from asyncio import sleep\nawait sleep(1)\n', 'clock'),
        ('_core/x.py', 'import time\ntime.monotonic()\n', 'clock'),
        ('_core/x.py', 'import asyncio\nasync with asyncio.timeout(3): pass\n', 'clock'),
        ('_core/x.py', 'import asyncio\nawait asyncio.wait_for(f(), 3)\n', 'clock'),
        ('_core/x.py', 'loop.call_later(3, f)\n', 'clock'),
        ('_core/x.py', 'self._loop.call_later(3, f)\n', 'clock'),
        ('_core/transfers/uploads/workflow.py', 'self._service.complete_download(record)\n', 'lifecycle'),
        ('_core/transfers/downloads/workflow.py', 'self._service.remove(record)\n', 'lifecycle'),
        ('_core/transfers/attempts.py', 'service.move(record, state)\n', 'lifecycle'),
        ('_core/transfers/runtime.py', 'self.service.move(record, state)\n', 'lifecycle'),
        ('_core/transfers/uploads/workflow.py', 'self._service.move(record, state)\n', 'lifecycle'),
        ('_core/transfers/handlers.py', 'self._downloads.move(record, state)\n', 'lifecycle'),
        ('_core/transfers/downloads/readers.py', 'runtime.workflow(record).move(record, state)\n', 'lifecycle'),
        ('_core/transfers/workflow.py', 'transition(record, state)\n', 'lifecycle'),
        ('_core/transfers/downloads/workflow.py', 'record.data.phase = Waiting()\n', 'lifecycle'),
        ('_core/transfers/handlers.py', 'record.data.phase, x = phase, 1\n', 'lifecycle'),
        ('_core/x.py', 'import logging\nlogging.basicConfig()\n', 'global-state'),
        ('_core/x.py', 'loop.set_exception_handler(handler)\n', 'global-state'),
        ('_core/x.py', 'import logging\nlogger = logging.getLogger(__name__)\n', 'logger'),
        ('_transport/x.py', 'from logging import getLogger\nlogger = getLogger(__name__)\n', 'logger'),
    ],
)
def test_violation_is_found(tmp_path: Path, path: str, source: str, rule: str):
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text(source)

    violations = tool.check_tree(tmp_path)

    assert violations
    assert {violation.rule for violation in violations} == {rule}


@pytest.mark.parametrize(
    'path, source',
    [
        ('_util/tasks.py', 'import asyncio\nasyncio.create_task(f())\n'),
        ('_util/clock.py', 'import asyncio\nawait asyncio.sleep(1)\nloop.call_later(1, f)\n'),
        ('_core/x.py', '"""Mentions asyncio.create_task and asyncio.sleep in a docstring"""\n# asyncio.sleep(1)\n'),
        ('_core/x.py', 'clock.call_later(3, f)\nself._clock.call_later(3, f)\n'),
        ('_core/transfers/workflow.py', 'self._service.move(record, state)\n'),
        ('_core/transfers/uploads/workflow.py', 'self.move(record, state)\n'),
        ('_core/transfers/runtime.py', 'self.workflow(record).move(record, state)\n'),
        ('_core/x.py', 'await clock.sleep(1)\nasync with clock.timeout(3): pass\nscope.spawn(f(), name="x")\n'),
    ],
)
def test_allowed_code_is_not_reported(tmp_path: Path, path: str, source: str):
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text(source)

    assert tool.check_tree(tmp_path) == []
