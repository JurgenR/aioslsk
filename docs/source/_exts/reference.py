"""Parts of the documentation that are made from the code

``migration-table`` lists the names of version 1 and what replaces them, from
the same mapping as ``python -m aioslsk.migrate``. ``config-defaults`` shows
all settings as JSON. Links to a class by the private module that it is defined
in go to the public name
"""

from __future__ import annotations

from collections.abc import Iterable
import json

from docutils import nodes
from docutils.parsers.rst import directives
from sphinx.addnodes import pending_xref
from sphinx.application import Sphinx
from sphinx.environment import BuildEnvironment
from sphinx.util.docutils import SphinxDirective
from sphinx.util.typing import ExtensionMetadata

from aioslsk import Config, Credentials
from aioslsk.migrate._names import (
    CLIENT_NAMES,
    COMMAND_NAMES,
    ERROR_NAMES,
    EVENT_NAMES,
    MANAGER_NAMES,
    NAMES,
    NETWORK_NAMES,
    SETTING_NAMES,
    SHARES_NAMES,
    TRANSFER_NAMES,
    TRANSFER_TYPE_NAMES,
    TYPE_NAMES,
    Replacement,
)

PACKAGE: str = 'aioslsk.'
REMOVED: str = 'removed'
TABLES: dict[str, tuple[Replacement, ...]] = {
    'operations': (*CLIENT_NAMES, *COMMAND_NAMES, *NETWORK_NAMES, *MANAGER_NAMES, *SHARES_NAMES, *TRANSFER_NAMES),
    'events': tuple(EVENT_NAMES),
    'errors': tuple(ERROR_NAMES),
    'settings': tuple(SETTING_NAMES),
    'types': (*TYPE_NAMES, *TRANSFER_TYPE_NAMES),
}
"""What is in every table, without the names that have no replacement"""
WIDTHS: tuple[int, ...] = (35, 35, 30)


def names_in(table: str) -> list[Replacement]:
    """The names in a table, in the order of the mapping"""
    if table == REMOVED:
        return [name for name in NAMES if not name.new]

    return [name for name in TABLES[table] if name.new]


def short(name: str) -> str:
    """Without the name of the package, which every name would start with"""
    return name.removeprefix(PACKAGE)


def default_settings() -> str:
    config = Config(Credentials('my_user', 'Secret123'))
    return json.dumps(config.to_dict(), indent=4)


class MigrationTable(SphinxDirective):
    """``.. migration-table:: events``"""

    required_arguments = 1

    def run(self) -> list[nodes.Node]:
        kind = directives.choice(self.arguments[0], (*TABLES, REMOVED))
        names = names_in(kind)
        if kind == REMOVED:
            header = ("Version 1", "Why, or what to do")
            rows = [(_literals([name.old]), nodes.paragraph(text=name.note)) for name in names]
            return [_table(header, rows, (45, 55))]

        header = ("Version 1", "Version 2", "Notes")
        return [
            _table(
                header,
                [(_literals([name.old]), _literals(name.new), nodes.paragraph(text=name.note)) for name in names],
                WIDTHS,
            )
        ]


class ConfigDefaults(SphinxDirective):
    """``.. config-defaults::``"""

    def run(self) -> list[nodes.Node]:
        text = default_settings()
        return [nodes.literal_block(text, text, language='json')]


def _literals(names: Iterable[str]) -> nodes.paragraph:
    paragraph = nodes.paragraph()
    for index, name in enumerate(names):
        if index:
            paragraph += nodes.Text(', ')

        paragraph += nodes.literal(text=short(name))

    return paragraph


def _table(header: Iterable[str], rows: Iterable[tuple[nodes.Node, ...]], widths: tuple[int, ...]) -> nodes.table:
    group = nodes.tgroup(cols=len(widths))
    for width in widths:
        group += nodes.colspec(colwidth=width)

    head = nodes.thead()
    head += _row(nodes.paragraph(text=text) for text in header)
    body = nodes.tbody()
    for row in rows:
        body += _row(row)

    group += head
    group += body
    # The names are long, without the class they do not wrap
    table = nodes.table(classes=['names'])
    table += group
    return table


def _row(cells: Iterable[nodes.Node]) -> nodes.row:
    row = nodes.row()
    for cell in cells:
        entry = nodes.entry()
        entry += cell
        row += entry

    return row


def _find_public(
    app: Sphinx, env: BuildEnvironment, node: pending_xref, content: nodes.TextElement
) -> nodes.Node | None:
    """``aioslsk._model.config.Config`` is ``aioslsk.Config`` for a reader"""
    target = node.get('reftarget', '')
    if node.get('refdomain') != 'py' or not target.startswith(f'{PACKAGE}_'):
        return None

    parts = target.split('.')
    first = next((index for index, part in enumerate(parts) if part[:1].isupper()), len(parts) - 1)
    domain = env.get_domain('py')
    name = '.'.join(parts[first:])
    return domain.resolve_xref(env, node['refdoc'], app.builder, 'obj', name, _searching(node), content)


def _searching(node: pending_xref) -> pending_xref:
    found = node.copy()
    # Look in every module
    found['refspecific'] = True
    return found


def setup(app: Sphinx) -> ExtensionMetadata:
    app.add_directive('migration-table', MigrationTable)
    app.add_directive('config-defaults', ConfigDefaults)
    app.connect('missing-reference', _find_public)
    return {'version': '1', 'parallel_read_safe': True, 'parallel_write_safe': True}
