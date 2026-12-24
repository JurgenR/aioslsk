"""Find where source code uses the names of version 1

The code is read and not run. What a variable holds is only known from an
annotation, from an assignment of a new object, and from its name, so not
everything is found
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
import importlib
import os
from pathlib import Path
import tokenize
import warnings

from ._names import BY_NAME, CLIENT, NAMES, SETTINGS, Replacement, find

__all__ = ['Finding', 'python_files', 'scan_file', 'scan_source']

PACKAGE: str = 'aioslsk'
SAME_MODULE: str = 'aioslsk.protocol'
"""The names in it are nearly all still there"""
CLIENT_CLASS: str = 'aioslsk.client.SoulSeekClient'
SETTINGS_CLASS: str = 'aioslsk.settings.Settings'
NOT_PUBLIC: str = "it was for the library itself"
SKIPPED_DIRECTORIES: frozenset[str] = frozenset({'__pycache__', 'node_modules', 'site-packages'})
ENVIRONMENT_FILE: str = 'pyvenv.cfg'
"""Is in the directory of every virtual environment"""

MANAGERS: frozenset[str] = frozenset(
    name.old.split('.')[1] for name in NAMES if name.old.startswith(CLIENT) and name.old.count('.') > 1
)
MODULES: frozenset[str] = frozenset(
    '.'.join(parts[:length])
    for name in BY_NAME
    if name.startswith(f'{PACKAGE}.') and name.rpartition('.')[0] not in BY_NAME
    for parts in [name.split('.')]
    for length in range(1, len(parts))
)
"""The modules of version 1 with a public name, and the packages they are in"""
BY_VARIABLE: dict[str, str] = {
    'chat_message': 'aioslsk.user.model.ChatMessage',
    'room': 'aioslsk.room.model.Room',
    'room_message': 'aioslsk.room.model.RoomMessage',
    'search_request': 'aioslsk.search.model.SearchRequest',
    'search_result': 'aioslsk.search.model.SearchResult',
    'shared_directory': 'aioslsk.shares.model.SharedDirectory',
    'shared_item': 'aioslsk.shares.model.SharedItem',
    'transfer': 'aioslsk.transfer.model.Transfer',
    'user': 'aioslsk.user.model.User',
}
"""What a variable with this name most likely is, in a file that uses the
library
"""


@dataclass(frozen=True, slots=True)
class Finding:
    """A place where a name of version 1 is used"""

    line: int
    old: str
    new: tuple[str, ...]
    note: str

    @property
    def is_renamed(self) -> bool:
        return self.new != (self.old,)

    def __str__(self) -> str:
        if not self.is_renamed:
            return f"{self.old} : {self.note}"

        text = f"{self.old} -> {', '.join(self.new)}" if self.new else f"{self.old} has no replacement"
        return f"{text} ({self.note})" if self.note else text


def scan_source(source: str | bytes) -> list[Finding]:
    """The names of version 1 in the text of a module, in the order of the lines

    :raise SyntaxError: it is not Python
    :raise ValueError: it is not Python
    """
    with warnings.catch_warnings():
        # About the code that is read, such as an invalid escape
        warnings.simplefilter('ignore')
        tree = ast.parse(source)

    scanner = _Scanner(_imports(tree))
    scanner.visit(tree)
    if not scanner.is_old:
        # Only names that both versions have and guesses, so this is most
        # likely code for this version
        return []

    return sorted(scanner.findings, key=lambda finding: (finding.line, finding.old))


def scan_file(path: Path) -> list[Finding]:
    """
    :raise OSError: the file cannot be read
    :raise SyntaxError: it is not Python
    :raise ValueError: it is not Python
    """
    with tokenize.open(path) as file:
        return scan_source(file.read())


def python_files(paths: Iterable[Path]) -> Iterator[Path]:
    """The files, and the Python files in the directories. Hidden directories,
    virtual environments and installed packages are left out

    :raise OSError: one of the paths does not exist or cannot be read
    """
    for path in paths:
        if not path.is_dir():
            path.stat()
            yield path
            continue

        for root, directories, files in os.walk(path, onerror=_raise):
            directories[:] = sorted(name for name in directories if _is_source(Path(root, name)))
            yield from (Path(root, name) for name in sorted(files) if name.endswith('.py'))


def _raise(error: OSError) -> None:
    raise error


def _is_source(directory: Path) -> bool:
    name = directory.name
    hidden = name.startswith('.') or name in SKIPPED_DIRECTORIES
    return not hidden and not (directory / ENVIRONMENT_FILE).exists()


def _is_ours(name: str) -> bool:
    return name == PACKAGE or name.startswith(f'{PACKAGE}.')


def _imports(tree: ast.AST) -> dict[str, str]:
    """What the names mean that are imported from the library, anywhere in the
    module
    """
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                if _is_ours(name.name):
                    found.update({PACKAGE: PACKAGE} if name.asname is None else {name.asname: name.name})

        elif isinstance(node, ast.ImportFrom) and node.level == 0 and _is_ours(node.module or ''):
            found.update({name.asname or name.name: f'{node.module}.{name.name}' for name in node.names})

    return found


def _chain(node: ast.expr) -> list[str]:
    """``self.client.users`` as its parts. What is before a call or an index is
    an empty part
    """
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value

    parts.append(node.id if isinstance(node, ast.Name) else '')
    return parts[::-1]


def _exists(name: str) -> bool:
    """This version has the name as well, in the same module"""
    module_name, _, last = name.rpartition('.')
    try:
        return hasattr(importlib.import_module(module_name), last)

    except ImportError:
        return False


def _is_same(old: str, replacement: Replacement) -> bool:
    """Code that uses it does not have to change: it has the same name in what
    replaces its class
    """
    if replacement.note:
        return False

    owner, _, member = old.rpartition('.')
    owners = (owner,) if owner in ('client', 'settings') or owner.startswith((CLIENT, SETTINGS)) else ()
    if (parent := find(owner)) is not None:
        owners += parent.new[:1]

    return any(f'{name}.{member}' in replacement.new for name in owners)


class _Scanner(ast.NodeVisitor):
    """Reads one module

    :param imports: the names that come from the library
    """

    def __init__(self, imports: dict[str, str]) -> None:
        self.findings: set[Finding] = set()
        self.is_old: bool = False
        """It certainly uses a name that only version 1 has"""
        self._imports: dict[str, str] = imports
        self._types: list[dict[str, str]] = [{}]
        """The classes of variables, for the module and each function that is
        being read
        """

    # Imports

    def visit_Import(self, node: ast.Import) -> None:
        for name in node.names:
            if _is_ours(name.name) and name.name != PACKAGE:
                self._check_module(name.name, name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level or not _is_ours(node.module or ''):
            return

        for name in node.names:
            full = f'{node.module}.{name.name}'
            if name.name == '*':
                self._add(name, full, (), "import the names, so they can be found")

            else:
                self._check_import(full, name)

    def _check_module(self, name: str, node: ast.AST) -> None:
        """Names that are used from it are found where they are used"""
        if name not in MODULES and not name.startswith(SAME_MODULE):
            self._add(node, name, (), NOT_PUBLIC)

    def _check_import(self, name: str, node: ast.AST) -> None:
        replacement = find(name)
        if replacement is not None:
            if replacement.note or replacement.new != (name,):
                self._add(node, name, replacement.new, replacement.note)

        elif name not in MODULES and not _exists(name):
            self._add(node, name, (), NOT_PUBLIC)

    # What a variable is

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
        known = {argument.arg: self._annotated(argument.annotation) for argument in arguments}
        self._types.append({name: cls for name, cls in known.items() if cls is not None})
        self.generic_visit(node)
        self._types.pop()

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._remember(node.target, self._annotated(node.annotation))
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if isinstance(node.value, ast.Call):
            for target in node.targets:
                self._remember(target, self._class(node.value.func))

        self.generic_visit(node)

    def _remember(self, target: ast.expr, cls: str | None) -> None:
        if cls is None:
            return

        name = '.'.join(_chain(target))
        # An attribute of an object is there in its other methods as well
        types = self._types[0] if '.' in name else self._types[-1]
        types[name] = cls

    def _annotated(self, annotation: ast.expr | None) -> str | None:
        """The class of version 1 in an annotation, ``Optional`` and ``None`` do
        not matter
        """
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            try:
                annotation = ast.parse(annotation.value, mode='eval').body

            except SyntaxError:
                return None

        if annotation is None:
            return None

        names = (self._class(node) for node in ast.walk(annotation) if isinstance(node, (ast.Name, ast.Attribute)))
        found = {name for name in names if name is not None}
        return found.pop() if len(found) == 1 and not _is_collection(annotation) else None

    def _class(self, node: ast.expr) -> str | None:
        """The full name of a class of version 1"""
        name = self._imported(_chain(node))
        return name if name is not None and name.rpartition('.')[2][:1].isupper() and find(name) else None

    def _imported(self, chain: list[str]) -> str | None:
        found = self._imports.get(chain[0])
        return None if found is None else '.'.join([found, *chain[1:]])

    def _type(self, chain: list[str]) -> str | None:
        """What is known of a variable, the innermost function goes first"""
        name = '.'.join(chain)
        for types in reversed(self._types):
            if name in types:
                return types[name]

        return None

    # What is used

    def visit_Attribute(self, node: ast.Attribute) -> None:
        chain = _chain(node)
        # The longest name that is known counts, what follows it is not ours
        for end in range(len(chain), 1, -1):
            found = self._look_up(chain[:end])
            is_guess = found is None
            if found is None:
                found = self._guess(chain[:end])

            if found is None:
                continue

            old, replacement = found
            if not _is_same(old, replacement):
                self._add(node, old, replacement.new, replacement.note, is_guess=is_guess)
                break

            if self._imported(chain) is None:
                break

            # A member that is the same, of a class that can have another name

        # The parts of the chain were seen, calls and indexes in it were not
        inner: ast.expr = node
        while isinstance(inner, ast.Attribute):
            inner = inner.value

        self.visit(inner)

    def _look_up(self, chain: list[str]) -> tuple[str, Replacement] | None:
        """The name of version 1 that these parts are"""
        if (imported := self._imported(chain)) is not None:
            found = self._found(imported)
            # A member of a class that is reported as a whole
            covered = found is not None and found[1].old != imported
            return None if covered else found

        for start in range(len(chain) - 1, 0, -1):
            cls = self._type(chain[:start])
            if cls is not None:
                rest = '.'.join(chain[start:])
                prefix = {CLIENT_CLASS: 'client', SETTINGS_CLASS: 'settings'}.get(cls, cls)
                return self._found(f'{prefix}.{rest}')

        for index, part in enumerate(chain[:-1]):
            rest = chain[index + 1 :]
            owner = part.lower()
            # Without an import it can be the client of another library
            if owner.endswith('client') and (self._imports or (rest[0] in MANAGERS and len(rest) > 1)):
                if (found := self._found('.'.join(['client', *rest]))) is not None:
                    return found

            if owner.endswith('settings') and (found := self._found('.'.join(['settings', *rest]))) is not None:
                return found

        return None

    def _guess(self, chain: list[str]) -> tuple[str, Replacement] | None:
        """What the parts are by the name of a variable that can be anything, in
        a file that uses the library
        """
        if not self._imports or self._imported(chain) is not None or len(chain) < 2:
            return None

        *_, owner, member = chain
        if owner in MANAGERS and owner != 'events':
            return self._found(f'client.{owner}.{member}')

        cls = BY_VARIABLE.get(owner.lstrip('_'))
        return None if cls is None else self._found(f'{cls}.{member}')

    def _found(self, name: str) -> tuple[str, Replacement] | None:
        name = name.replace(f'{CLIENT}settings.', SETTINGS, 1)
        replacement = find(name)
        return None if replacement is None else (name, replacement)

    def _add(self, node: ast.AST, old: str, new: tuple[str, ...], note: str, *, is_guess: bool = False) -> None:
        finding = Finding(getattr(node, 'end_lineno', 0), old, new, note)
        self.findings.add(finding)
        self.is_old = self.is_old or (finding.is_renamed and not is_guess)


def _is_collection(annotation: ast.expr) -> bool:
    """``list[User]`` is not a user"""
    return any(
        isinstance(node, ast.Subscript) and _chain(node.value)[-1] not in ('Optional', 'Union')
        for node in ast.walk(annotation)
    )
