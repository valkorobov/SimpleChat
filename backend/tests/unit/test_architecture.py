"""Check ADR-001 import boundaries without importing the application."""

import ast
import sys
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "src" / "simplechat"
MODULES = {
    "identity",
    "calls",
    "conversations",
    "messaging",
    "sync",
    "media",
    "notifications",
    "inbox",
    "file_delivery",
    "presence",
    "profile",
}


def _imports(path: Path) -> Iterator[tuple[int, str]]:
    # A module and its sibling __init__.py resolve relative imports from the same package.
    package = ".".join(path.parent.relative_to(ROOT.parent).parts)
    tree = ast.parse(path.read_bytes(), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            # Include each name to catch e.g. "from .. import infrastructure as db".
            for alias in node.names:
                yield alias.lineno, f"{base}.{alias.name}"


def _allowed(source: tuple[str, ...], target: str) -> bool:
    consumer, layer = source[:2]
    parts = tuple(target.split("."))
    if layer in {"domain", "application"}:
        return (
            parts[0] in sys.stdlib_module_names
            or parts[:3] == ("simplechat", "shared", "errors")
            or parts[:3] == ("simplechat", "shared", "ports")
            or parts[:3] == ("simplechat", consumer, "domain")
            or (layer == "application" and parts[:3] == ("simplechat", consumer, "application"))
        )

    if parts[:2] == ("simplechat", "bootstrap"):
        return False
    if layer == "api" and parts[:3] == ("simplechat", consumer, "infrastructure"):
        return False
    if parts[0] == "simplechat" and len(parts) > 1 and parts[1] in MODULES - {consumer}:
        return source[1:3] == ("infrastructure", "integrations") and parts[2:5] == (
            "application",
            "ports",
            "inbound",
        )
    return True


def test_module_import_boundaries() -> None:
    files = sorted(path for module in MODULES for path in (ROOT / module).rglob("*.py"))
    assert files, f"No SimpleChat modules found under {ROOT}"
    violations = []
    for path in files:
        relative = path.relative_to(ROOT)
        source = relative.with_suffix("").parts
        for line, target in _imports(path):
            if not _allowed(source, target):
                violations.append(f"simplechat/{relative}:{line} imports {target}")
    assert not violations, "ADR-001 import violations:\n" + "\n".join(violations)
