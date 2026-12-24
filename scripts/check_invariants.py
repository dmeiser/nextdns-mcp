#!/usr/bin/env python3
"""Enforce ADR 0011 repository invariants (Phases 0, 1, 2A, and 2B search bans).

Rules still migrating out of legacy code are listed below by target phase:
- Phase 3: unredacted URL log arguments.
- Phase 4: cap security/upstream ticket references in ``src/`` comments at <= 10.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

AGENT_MAX_LINES = 40
AGENT_MAX_BYTES = 5000

REQUIRED_ADR_HEADINGS = ("## Context", "## Decision", "## Consequences")
ADR_AMENDMENT_RE = re.compile(r"^>\s*\*\*Amendment\b", re.MULTILINE)
INLINE_CODE_RE = re.compile(r"`[^`]*`")
FILE_LINE_REF_RE = re.compile(r"\b[\w/.-]+\.py:\d+\b")

BANNED_PRIVATE_ATTRS = frozenset(
    {
        "_add_component",
        "_pyodide",
        "_ssl_context",
        "_make_search_tool",
        "_make_call_tool",
        "_search_result_serializer",
    }
)

ENV_ACCESS_ALLOWED_FILES = frozenset(
    {
        "src/nextdns_mcp/config.py",
        "src/nextdns_mcp/__main__.py",
        "src/nextdns_mcp/profile_access.py",
    }
)


def _is_os_environ_or_getenv(node: ast.Attribute) -> bool:
    return isinstance(node.value, ast.Name) and node.value.id == "os" and node.attr in ("environ", "getenv")


def _is_direct_api_request(node: ast.Call) -> bool:
    return (isinstance(node.func, ast.Name) and node.func.id == "_api_request") or (
        isinstance(node.func, ast.Attribute) and node.func.attr == "_api_request"
    )


def _is_private_pyodide_from(node: ast.ImportFrom) -> bool:
    if node.module is None:
        return False
    if node.module == "prefab_ui.sandbox._pyodide" or node.module.startswith("prefab_ui.sandbox._pyodide."):
        return True
    return node.module == "prefab_ui.sandbox" and any(alias.name == "_pyodide" for alias in node.names)


def _is_private_pyodide_import(node: ast.Import) -> bool:
    return any(
        alias.name == "prefab_ui.sandbox._pyodide" or alias.name.startswith("prefab_ui.sandbox._pyodide.")
        for alias in node.names
    )


def _is_jsonschema_from(node: ast.ImportFrom) -> bool:
    return node.module == "jsonschema" or (node.module is not None and node.module.startswith("jsonschema."))


def _is_jsonschema_import(node: ast.Import) -> bool:
    return any(alias.name == "jsonschema" or alias.name.startswith("jsonschema.") for alias in node.names)


def _check_import_node(rel: str, node: ast.AST, errors: list[str]) -> None:
    if isinstance(node, ast.ImportFrom):
        if _is_private_pyodide_from(node):
            errors.append(f"{rel}:{node.lineno}: banned private import {node.module!r}")
        if _is_jsonschema_from(node):
            errors.append(f"{rel}:{node.lineno}: runtime jsonschema import forbidden in src/nextdns_mcp")
    elif isinstance(node, ast.Import):
        if _is_private_pyodide_import(node):
            errors.append(f"{rel}:{node.lineno}: banned private import of prefab_ui.sandbox._pyodide")
        if _is_jsonschema_import(node):
            errors.append(f"{rel}:{node.lineno}: runtime jsonschema import forbidden in src/nextdns_mcp")


AssignmentNode = ast.Assign | ast.AnnAssign | ast.AugAssign


def _assignment_targets(node: AssignmentNode) -> list[ast.expr]:
    if isinstance(node, ast.Assign):
        return list(node.targets)
    return [node.target]


def _check_target_assignment(rel: str, lineno: int, target: ast.expr, errors: list[str]) -> None:
    if not isinstance(target, ast.Attribute):
        return
    if target.attr == "__class__":
        errors.append(f"{rel}:{lineno}: forbidden __class__ reassignment")
    if target.attr == "fn":
        errors.append(f"{rel}:{lineno}: FunctionTool.fn reassignment forbidden in src/nextdns_mcp")


def _check_src_ast(rel: str, tree: ast.AST, errors: list[str]) -> None:
    is_transport = rel == "src/nextdns_mcp/transport.py"
    check_env = rel not in ENV_ACCESS_ALLOWED_FILES
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            errors.append(f"{rel}:{node.lineno}: assert statement forbidden in src/nextdns_mcp")
        if check_env and isinstance(node, ast.Attribute) and _is_os_environ_or_getenv(node):
            errors.append(
                f"{rel}:{node.lineno}: os.environ/os.getenv forbidden outside config, __main__, profile_access"
            )
        if not is_transport and isinstance(node, ast.Call) and _is_direct_api_request(node):
            errors.append(f"{rel}:{node.lineno}: direct _api_request call outside transport.py")
        if isinstance(node, ast.Attribute) and node.attr in BANNED_PRIVATE_ATTRS:
            errors.append(f"{rel}:{node.lineno}: banned private upstream attribute {node.attr!r}")
        _check_import_node(rel, node, errors)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in _assignment_targets(node):
                _check_target_assignment(rel, node.lineno, target, errors)


def _has_reason_comment(lines: list[str], index: int) -> bool:
    """True when ``# pragma: no cover`` carries a reason inline or on the next line."""
    trailing = lines[index].split("pragma: no cover", 1)[1].strip()
    if trailing.startswith("#") and len(trailing.lstrip("#").strip()) > 0:
        return True
    next_idx = index + 1
    return next_idx < len(lines) and lines[next_idx].lstrip().startswith("#")


def _check_source_files(root: Path, errors: list[str]) -> None:
    src_root = root / "src" / "nextdns_mcp"
    if not src_root.is_dir():
        return
    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=rel)
        _check_src_ast(rel, tree, errors)
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            if "pragma: no cover" in line and not _has_reason_comment(lines, idx):
                errors.append(f"{rel}:{idx + 1}: '# pragma: no cover' missing adjacent reason comment")


def _check_agent_md(root: Path, errors: list[str]) -> None:
    agent_path = root / "AGENT.md"
    if not agent_path.is_file():
        return
    raw = agent_path.read_bytes()
    line_count = len(raw.decode("utf-8").splitlines())
    if line_count > AGENT_MAX_LINES:
        errors.append(f"AGENT.md: {line_count} lines exceeds budget ({AGENT_MAX_LINES})")
    if len(raw) > AGENT_MAX_BYTES:
        errors.append(f"AGENT.md: {len(raw)} bytes exceeds budget ({AGENT_MAX_BYTES})")


def _check_adr_text(rel: str, text: str, errors: list[str]) -> None:
    status_lines = re.findall(r"^Status:.*$", text, flags=re.MULTILINE)
    if status_lines != ["Status: accepted"]:
        errors.append(f"{rel}: ADR status lines must be exactly ['Status: accepted'], got {status_lines!r}")
    headings = re.findall(r"^## .*$", text, flags=re.MULTILINE)
    if headings != list(REQUIRED_ADR_HEADINGS):
        errors.append(f"{rel}: ADR headings must be exactly {list(REQUIRED_ADR_HEADINGS)!r}, got {headings!r}")
    if ADR_AMENDMENT_RE.search(text):
        errors.append(f"{rel}: forbidden amendment banner")
    prose = INLINE_CODE_RE.sub("", text)
    errors.extend(
        f"{rel}: file.py:NN reference outside inline code: {match.group(0)!r}"
        for match in FILE_LINE_REF_RE.finditer(prose)
    )


def _check_adrs(root: Path, errors: list[str]) -> None:
    adr_dir = root / "docs" / "architecture"
    if not adr_dir.is_dir():
        return
    for path in sorted(adr_dir.glob("*.md")):
        if not re.match(r"^\d{4}-", path.name):
            continue
        _check_adr_text(path.relative_to(root).as_posix(), path.read_text(encoding="utf-8"), errors)


def check_invariants(root: Path) -> list[str]:
    """Return all active ADR 0011 invariant violations under ``root``."""
    errors: list[str] = []
    _check_source_files(root, errors)
    _check_agent_md(root, errors)
    _check_adrs(root, errors)
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("."),
        help="Repository root to inspect (default: .)",
    )
    args = parser.parse_args(argv)
    errors = check_invariants(args.root)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("Repository invariants passed.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    # Script entry point; main() is tested in-process.
    raise SystemExit(main())
