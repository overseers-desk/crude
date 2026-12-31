"""Every package that installs crude asks for each library the code imports.

The .deb left out rich, which pip installs along with Typer and Ubuntu does not, and
every site program then ended in a ModuleNotFoundError.
"""

import ast
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _imported() -> set:
    """The third-party modules that src imports, by top-level name."""
    names = set()
    for path in (ROOT / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level:
                names.add(node.module)
    tops = {name.split(".")[0] for name in names}
    return {t for t in tops if t not in sys.stdlib_module_names and not t.startswith("crude_")
            and t not in ("tomllib", "urllib3")}       # requests is built on urllib3


@pytest.mark.skipif(sys.version_info < (3, 10), reason="sys.stdlib_module_names is new in 3.10")
@pytest.mark.parametrize("path, form", [
    ("pyproject.toml", r'^    "{}\b'),
    ("debian/control", r"^ python3-{},$"),
    ("crude.spec", r"^Requires: +python3-{}\b"),
])
def test_the_package_asks_for_every_library_the_code_imports(path, form):
    text = (ROOT / path).read_text()
    # tomli stands in for tomllib before Python 3.11: Debian takes that from
    # pyproject.toml, and no Fedora that the spec serves has a Python so old.
    wanted = _imported() - (set() if path == "pyproject.toml" else {"tomli"})
    missing = {name for name in wanted if not re.search(
        form.format(name.replace("_", "[_-]")), text, re.MULTILINE)}
    assert {"typer", "rich", "requests"} <= wanted and missing == set()
