"""Source checks that ruff and ty cannot do

    uv run python tools/check_conventions.py [src/aioslsk]

* ``create_task`` and ``ensure_future`` appear only in ``_util/tasks.py``:
  every task is spawned in a ``TaskScope``
* ``asyncio.sleep``, ``asyncio.timeout``, ``asyncio.wait_for``,
  ``time.sleep``, ``time.monotonic`` and ``call_later`` / ``call_at`` appear
  only in ``_util``: every timer goes through the controllable clock
* nothing touches the host's global state: no ``logging.basicConfig``, no
  loop exception handler
* the layers that know connections, transfers and users log with a
  ``FieldLogger``: with another logger a line has no fields, and nobody would
  notice
* the downloads, the uploads and the code that they share decide when a
  transfer changes state, and the runtime does for the operations of the
  application. All of them go through ``Workflow.move()``, and only the
  service calls the transition table. The state follows from the phase, so
  only the service and the record assign that

It looks at the syntax tree, so the words in a docstring or a comment are
fine. Exits with 1 and lists every violation
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

TASK_NAMES = frozenset({'create_task', 'ensure_future'})
TASK_HOME = Path('_util') / 'tasks.py'

CLOCK_CALLS = frozenset(
    {
        ('asyncio', 'sleep'),
        ('asyncio', 'timeout'),
        ('asyncio', 'wait_for'),
        ('time', 'sleep'),
        ('time', 'monotonic'),
    }
)
CLOCK_METHODS = frozenset({'call_later', 'call_at'})
CLOCK_HOME = '_util'

GLOBAL_STATE_NAMES = frozenset({'basicConfig', 'set_exception_handler'})

FIELD_LOGGING = frozenset({'_api', '_core', '_transport'})
"""The packages whose lines have fields"""

TRANSFERS = Path('_core') / 'transfers'
STATE_OWNER = TRANSFERS / 'service.py'
DOWNLOADS = 'downloads/workflow.py'
UPLOADS = 'uploads/workflow.py'
PHASE_OWNERS = (STATE_OWNER, TRANSFERS / 'record.py')
MOVERS = {DOWNLOADS, UPLOADS, 'workflow.py', 'runtime.py'}
"""Who may change a state with the ``move()`` of the downloads or the uploads"""
LIFECYCLE_OWNERS = {
    'move': {'workflow.py'},
    'complete_download': {DOWNLOADS},
    'set_retry': {DOWNLOADS, UPLOADS, 'workflow.py'},
    'remove': {'runtime.py'},
}


@dataclass(frozen=True)
class Violation:
    path: Path
    line: int
    rule: str
    detail: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule}: {self.detail}"


def _name_of(node: ast.expr) -> tuple[str | None, str | None]:
    """(object, attribute) of ``obj.attr``, (None, name) of a plain name"""
    if isinstance(node, ast.Attribute):
        owner = node.value.id if isinstance(node.value, ast.Name) else None
        return owner, node.attr
    if isinstance(node, ast.Name):
        return None, node.id
    return None, None


def _on_a_clock(node: ast.Attribute) -> bool:
    """The call is made on a ``Clock``, like ``self._clock.call_later``"""
    value = node.value
    name = value.attr if isinstance(value, ast.Attribute) else getattr(value, 'id', '')
    return name.lstrip('_') == 'clock'


def _on_a_service(node: ast.Attribute) -> bool:
    """The call is made on the transfer service, like ``self._service.move``"""
    value = node.value
    name = value.attr if isinstance(value, ast.Attribute) else getattr(value, 'id', '')
    return name.lstrip('_') == 'service'


def check_file(path: Path, relative: Path) -> Iterator[Violation]:
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    yield from _lifecycle(tree, relative)
    in_util = relative.parts[:1] == (CLOCK_HOME,)
    has_fields = relative.parts[0] in FIELD_LOGGING

    # Names bound by `from asyncio import sleep` and the like count as well
    imported: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in {'asyncio', 'time'}:
            for alias in node.names:
                imported[alias.asname or alias.name] = (node.module or '', alias.name)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute | ast.Name):
            owner, name = _name_of(node)
            if name in TASK_NAMES and relative != TASK_HOME:
                yield Violation(relative, node.lineno, 'create-task', f"{name}: spawn the task in a TaskScope")
            if name in GLOBAL_STATE_NAMES:
                yield Violation(
                    relative, node.lineno, 'global-state', f"{name}: the library never touches global state"
                )

            if name == 'getLogger' and has_fields:
                yield Violation(relative, node.lineno, 'logger', "getLogger: use a FieldLogger")

        if isinstance(node, ast.Call) and not in_util:
            owner, name = _name_of(node.func)
            target = (owner, name) if owner else imported.get(name or '', ('', ''))
            if target in CLOCK_CALLS:
                yield Violation(relative, node.lineno, 'clock', f"{target[0]}.{target[1]}: use the Clock")
            if isinstance(node.func, ast.Attribute) and node.func.attr in CLOCK_METHODS and not _on_a_clock(node.func):
                yield Violation(relative, node.lineno, 'clock', f"{node.func.attr}: use Clock.call_later")


def _lifecycle(tree: ast.AST, relative: Path) -> Iterator[Violation]:
    """Who decides what happens to a transfer"""
    if relative.parts[:2] != TRANSFERS.parts:
        return

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == 'phase' and isinstance(node.ctx, ast.Store):
            if relative not in PHASE_OWNERS:
                yield Violation(relative, node.lineno, 'lifecycle', "phase: only the transfer service assigns it")

        if not isinstance(node, ast.Call):
            continue

        func = node.func
        if isinstance(func, ast.Attribute):
            allowed = LIFECYCLE_OWNERS.get(func.attr) if _on_a_service(func) else None
            if allowed is None and func.attr == 'move':
                allowed = MOVERS

            if allowed is not None and relative != STATE_OWNER and not any(relative == TRANSFERS / p for p in allowed):
                owners = ', '.join(sorted(allowed))
                yield Violation(relative, node.lineno, 'lifecycle', f"{func.attr}: belongs in {owners}")

        owner, name = _name_of(node.func)
        if name == 'transition' and relative not in PHASE_OWNERS:
            yield Violation(relative, node.lineno, 'lifecycle', "transition: only the transfer service applies it")


def check_tree(root: Path) -> list[Violation]:
    violations: list[Violation] = []
    for path in sorted(root.rglob('*.py')):
        violations.extend(check_file(path, path.relative_to(root)))
    return violations


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent / 'src' / 'aioslsk'
    violations = check_tree(root)
    for violation in violations:
        print(violation)
    if violations:
        print(f"{len(violations)} violation(s)")
        return 1
    print("conventions ok")
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
