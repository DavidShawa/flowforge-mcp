"""The layers of ARCHITECTURE.md, section 4. Every import between two of them is listed here."""

import ast
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

import flowforge

ROOT = Path(flowforge.__file__).parent
ALLOWED_THIRD_PARTY_IN_CORE = {"pydantic"}

# What each module or package imports from flowforge, besides itself. Lower layers come first.
MAY_IMPORT: dict[str, set[str]] = {
    "core": set(),
    "examples": set(),
    "audit_detail": {"core"},
    "seed": {"core"},
    "policy": {"core"},
    "store": {"audit_detail", "core", "seed"},
    "views": {"core", "store"},
    "usecases": {"audit_detail", "core", "examples", "policy", "store", "views"},
    "confirm": {"core", "store", "usecases", "views"},
    "identity": {"core", "store"},
    "calls": {"audit_detail", "confirm", "core", "identity", "policy", "store", "usecases"},
    "tools": {"calls", "confirm", "core", "store", "usecases", "views"},
    "server": {"calls", "identity", "tools"},
    "web": {"audit_detail", "core", "store", "views"},
    "http": {"calls", "server", "web"},
    "__main__": {"calls", "core", "http", "identity", "server", "store", "web"},
}
MAY_IMPORT_THE_MCP_SDK = {"calls", "http", "identity", "server", "tools"}


def imports_of(path: Path) -> Iterator[str]:
    """Full dotted names. `from flowforge import web` counts as an import of flowforge.web."""
    for node in ast.walk(ast.parse(path.read_text("utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path} has a relative import, which these tests cannot place"
            if node.module == "flowforge":
                yield from (f"flowforge.{alias.name}" for alias in node.names)
            elif node.module:
                yield node.module


def files_by_layer() -> dict[str, list[Path]]:
    files: dict[str, list[Path]] = {}
    for path in sorted(ROOT.rglob("*.py")):
        layer = path.relative_to(ROOT).with_suffix("").parts[0]
        if layer != "__init__":
            files.setdefault(layer, []).append(path)
    return files


FILES = files_by_layer()


def test_every_module_has_a_place_in_the_layers() -> None:
    assert FILES.keys() == MAY_IMPORT.keys()
    layers = list(MAY_IMPORT)
    for place, layer in enumerate(layers):
        assert MAY_IMPORT[layer] <= set(layers[:place]), f"{layer} imports a layer above it"


@pytest.mark.parametrize("layer", MAY_IMPORT)
def test_a_layer_imports_only_the_layers_below_it(layer: str) -> None:
    used = {
        name.split(".")[1]
        for path in FILES[layer]
        for name in imports_of(path)
        if name.startswith("flowforge.")
    }
    assert used - {layer} == MAY_IMPORT[layer]


def test_core_imports_only_itself_pydantic_and_the_standard_library() -> None:
    for path in FILES["core"]:
        for name in imports_of(path):
            top = name.split(".")[0]
            assert (
                name.startswith("flowforge.core")
                or top in sys.stdlib_module_names | ALLOWED_THIRD_PARTY_IN_CORE
            ), f"{path.name} imports {name}"


def test_only_the_server_boundary_imports_the_mcp_sdk() -> None:
    users = {
        layer
        for layer, paths in FILES.items()
        for path in paths
        if any(name.split(".")[0] == "mcp" for name in imports_of(path))
    }
    assert users == MAY_IMPORT_THE_MCP_SDK


def test_only_validation_and_publishing_make_a_definition_that_can_run() -> None:
    makers = {
        path.relative_to(ROOT).as_posix()
        for paths in FILES.values()
        for path in paths
        for node in ast.walk(ast.parse(path.read_text("utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "ValidatedDefinition"
    }
    assert makers == {"core/validation.py", "store/processes.py"}
