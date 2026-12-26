#!/usr/bin/env python3
"""Enforce every ADR 0011 §2 repository invariant.

All rules are active: no ``assert`` in ``src/``, no ``_api_request`` outside
``transport.py``, no ``os.environ``/``os.getenv`` outside config,
``__main__``, and the default ACL resolver, no runtime ``jsonschema`` imports
in ``src/nextdns_mcp/``, no banned private upstream hooks, no coverage
suppression comments of any kind, no unredacted URL log arguments at INFO or
above, at most 10 ticket references in ``src/``, and the ``AGENT.md`` and ADR
prose budgets.
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import sys
import tokenize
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

# ADR 0011 §2 / AGENT.md: coverage suppression is banned outright in
# ``src/nextdns_mcp/`` - unreachable code is refactored or reached by a real
# behavioral test, never excluded from the 100% statement/branch gate. The
# match is unconditional and case-insensitive: ``# pragma: nocover``,
# ``# PRAGMA: NO COVER``, and every spacing variant are all rejected.
COVERAGE_SUPPRESSION_RE = re.compile(r"#\s*pragma:\s*no\s*(?:cover|branch)\b", re.IGNORECASE)

TICKET_REF_BUDGET = 10
# A ticket reference lives in prose, not code: ``Issue #123``, ``PR #45``,
# ``WORK-123``, or a bare ``#766``. The bare-number arm needs two or more
# digits behind a non-word boundary, so hex colors (``#10b981``), single
# digits (``#1``), and markdown headings never count.
TICKET_REF_RE = re.compile(
    r"(?:issue|pr)\s*#\d+|work-\d+|(?<![0-9A-Fa-f\w])#\d{2,}\b",
    re.IGNORECASE,
)

# ADR 0010 §5: URLs, query strings, and merged exception text stay out of
# records at INFO or above; ``logger.debug`` - and ``log`` at DEBUG - are the
# one allowed door.
LOG_METHODS_AT_INFO_OR_ABOVE = frozenset({"info", "warning", "warn", "error", "critical", "fatal", "exception"})
URL_MASKING_CALLS = frozenset({"redacted", "log_safe_error"})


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


def _is_raw_url_name(name: str) -> bool:
    """Whether a bare name reads as a raw URL: ``url``, any ``*_url``, or ``url_str``."""
    return name == "url" or name.endswith("_url") or name == "url_str"


def _is_debug_level(node: ast.expr) -> bool:
    """Whether a ``log()`` level argument is the DEBUG door: ``logging.DEBUG`` or ``10``."""
    if isinstance(node, ast.Constant):
        return node.value == 10
    return isinstance(node, ast.Attribute) and node.attr == "DEBUG"


def _is_logger_receiver(node: ast.expr) -> bool:
    """Whether a call receiver reads as a logger.

    Accepted shapes: the ``logger``/``*_logger`` name (or the ``logging``
    module itself), an attribute named ``logger`` or ending in ``_logger``
    (``self.logger``, ``app_logger``), and a ``logging.getLogger(...)`` call.
    ``task.exception()`` and friends are not log calls.
    """
    if isinstance(node, ast.Name):
        return node.id in ("logger", "logging") or node.id.endswith("_logger")
    if isinstance(node, ast.Attribute):
        return node.attr == "logger" or node.attr.endswith("_logger")
    if isinstance(node, ast.Call):
        func = node.func
        return isinstance(func, ast.Attribute) and func.attr == "getLogger"
    return False


def _logger_call_method(node: ast.Call) -> str | None:
    """The logging method of an INFO-or-above log call, or None.

    The receiver must read as a logger (see ``_is_logger_receiver``) and the
    method must be INFO-or-above. ``log`` counts only when its first level
    argument is not ``logging.DEBUG``/``10`` - the same door ``debug`` gets,
    because ADR 0010 §5 allows the full URL there.
    """
    func = node.func
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr == "log":
        if not _is_logger_receiver(func.value):
            return None
        if node.args and _is_debug_level(node.args[0]):
            return None
        return "log"
    if func.attr not in LOG_METHODS_AT_INFO_OR_ABOVE:
        return None
    if not _is_logger_receiver(func.value):
        return None
    return func.attr


def _is_url_masking_call(node: ast.AST) -> bool:
    """Whether ``node`` is a ``redacted(...)`` or ``log_safe_error(...)`` call."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in URL_MASKING_CALLS
    if isinstance(func, ast.Attribute):
        return func.attr in URL_MASKING_CALLS
    return False


def _carries_unredacted_url(node: ast.AST) -> bool:
    """True when ``node``'s subtree passes a raw URL identifier no masker wraps.

    A raw identifier is a ``url`` name, any ``*_url`` name (``raw_url``,
    ``request_url``, ``target_url``), ``url_str``, or any ``*.url`` attribute;
    a masking call hides everything under it, so the walk stops there.
    """
    if _is_url_masking_call(node):
        return False
    if isinstance(node, ast.Name) and _is_raw_url_name(node.id):
        return True
    if isinstance(node, ast.Attribute) and node.attr == "url":
        return True
    return any(_carries_unredacted_url(child) for child in ast.iter_child_nodes(node))


def _check_log_arguments(rel: str, node: ast.Call, method: str, errors: list[str]) -> None:
    """Flag every INFO-or-above log argument carrying an unredacted URL."""
    errors.extend(
        f"{rel}:{node.lineno}: logger.{method}() passes an unredacted URL argument; "
        "wrap it in redacted() or log_safe_error()"
        for argument in [*node.args, *(keyword.value for keyword in node.keywords)]
        if _carries_unredacted_url(argument)
    )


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
        if isinstance(node, ast.Call):
            method = _logger_call_method(node)
            if method is not None:
                _check_log_arguments(rel, node, method, errors)
        if isinstance(node, ast.Attribute) and node.attr in BANNED_PRIVATE_ATTRS:
            errors.append(f"{rel}:{node.lineno}: banned private upstream attribute {node.attr!r}")
        _check_import_node(rel, node, errors)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in _assignment_targets(node):
                _check_target_assignment(rel, node.lineno, target, errors)


def _ticket_reference_texts(text: str, tree: ast.AST) -> list[str]:
    """The comment tokens and docstring literals that may carry ticket references.

    Ticket references live in prose, not code, so only ``#`` comment tokens
    (via :mod:`tokenize`) and module/class/function docstrings are scanned:
    a hex color or a version string inside code never enters the budget.
    """
    chunks = [
        token.string for token in tokenize.generate_tokens(io.StringIO(text).readline) if token.type == tokenize.COMMENT
    ]
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            docstring = ast.get_docstring(node)
            if docstring:
                chunks.append(docstring)
    return chunks


def _check_source_files(root: Path, errors: list[str]) -> None:
    src_root = root / "src" / "nextdns_mcp"
    if not src_root.is_dir():
        return
    ticket_refs = 0
    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=rel)
        _check_src_ast(rel, tree, errors)
        ticket_refs += sum(len(TICKET_REF_RE.findall(chunk)) for chunk in _ticket_reference_texts(text, tree))
        for idx, line in enumerate(text.splitlines()):
            if COVERAGE_SUPPRESSION_RE.search(line):
                errors.append(
                    f"{rel}:{idx + 1}: coverage-suppression comment is banned in src/nextdns_mcp: {line.strip()!r}"
                )
    if ticket_refs > TICKET_REF_BUDGET:
        errors.append(
            f"src/nextdns_mcp carries {ticket_refs} ticket references, over the budget of {TICKET_REF_BUDGET}"
        )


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
