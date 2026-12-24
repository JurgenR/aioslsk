"""The commands that help to go from version 1 to this version"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys

from ._scan import python_files, scan_file
from ._settings import config_from_v1

PROGRAM: str = 'python -m aioslsk.migrate'
EXIT_OK: int = 0
EXIT_ERROR: int = 2


def main(arguments: Sequence[str] | None = None) -> int:
    """
    :return: the exit code, 2 when something could not be read
    """
    parser = argparse.ArgumentParser(prog=PROGRAM, description="Help to go from version 1 of aioslsk to version 2")
    commands = parser.add_subparsers(dest='command', required=True)

    settings = commands.add_parser(
        'settings',
        help="convert a settings file",
        description="Write the JSON for Config.from_dict() to the output, and what is different now to the errors. "
        "The password is in it as readable text",
    )
    settings.add_argument('file', type=Path, help="JSON of Settings.model_dump() of version 1")
    settings.add_argument('--data-dir', type=Path, help="where the client keeps its data, nothing is kept without it")

    scan = commands.add_parser(
        'scan',
        help="find the names of version 1 in source code",
        description="Tell where the source code uses names of version 1, and what replaces them. The code is not run. "
        "Not everything can be found this way",
    )
    scan.add_argument('paths', type=Path, nargs='+', help="Python files, or directories with them")

    options = parser.parse_args(arguments)
    if options.command == 'settings':
        return _settings(options.file, options.data_dir)

    return _scan(options.paths)


def _settings(file: Path, data_dir: Path | None) -> int:
    try:
        # From bytes JSON finds the encoding, a shell can have written UTF-16
        config, warnings = config_from_v1(json.loads(file.read_bytes()), data_dir=data_dir)

    except (OSError, ValueError) as exc:
        return _error(f"{file} : {exc}")

    print(json.dumps(config.to_dict(), indent=2))
    for warning in warnings:
        print(warning, file=sys.stderr)

    return EXIT_OK


def _scan(paths: Sequence[Path]) -> int:
    code = EXIT_OK
    try:
        for path in python_files(paths):
            try:
                for finding in scan_file(path):
                    print(f"{path}:{finding.line}: {finding}")

            except (SyntaxError, ValueError, RecursionError) as exc:
                code = _error(f"{path} was not scanned : {exc}")

    except OSError as exc:
        return _error(str(exc))

    return code


def _error(text: str) -> int:
    print(f"error : {text}", file=sys.stderr)
    return EXIT_ERROR


if __name__ == '__main__':
    sys.exit(main())
