import ast
import sys
from pathlib import Path

import flowforge.core

ALLOWED_THIRD_PARTY = {"pydantic"}


def imports_of(path: Path) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text("utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_core_imports_only_itself_pydantic_and_the_standard_library() -> None:
    for path in Path(flowforge.core.__file__).parent.glob("*.py"):
        for name in imports_of(path):
            top = name.split(".")[0]
            assert (
                name.startswith("flowforge.core")
                or top in sys.stdlib_module_names | ALLOWED_THIRD_PARTY
            ), f"{path.name} imports {name}"
