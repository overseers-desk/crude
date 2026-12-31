"""No help text holds a word in square brackets that its help page would lose.

A recent Typer prints help through Rich, which takes ``[name]`` for a style and
leaves it out, and ends in a traceback at ``[/name]``. The texts are checked here
and not the pages, since an older Typer prints them as they are.
"""

import importlib
import re
import sys
from pathlib import Path

import pytest
import typer

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]

STYLE = re.compile(r"\[[a-z#/@][^\[]*?\]")      # what rich.markup reads as a tag


def _commands(command, path):
    yield path, command
    for name, sub in getattr(command, "commands", {}).items():
        yield from _commands(sub, f"{path} {name}")


@pytest.mark.parametrize("script", sorted(SCRIPTS))
def test_no_help_text_holds_what_rich_reads_as_a_style(script):
    module, attr = SCRIPTS[script].split(":")
    app = getattr(importlib.import_module(module), attr)
    lost = {}
    for path, command in _commands(typer.main.get_command(app), script):
        texts = [command.help, *(getattr(p, "help", None) for p in command.params)]
        found = [tag for text in texts if text for tag in STYLE.findall(text)]
        if found:
            lost[path] = found
    assert lost == {}
