"""Fails if a cross-module private import is restored (issues #783, #992).

The checklist finding PRIN-3 named six import sites that reached into a
sibling module's ``_``-prefixed names, contradicting the public-name boundary
rule the error package and the dashboard package already enforce
(``test_error_boundaries.py``, ``test_dashboard_boundaries.py``). A private
rename in the owning module breaks such a consumer silently, because the
consumer's import is the only record of the coupling.

The reported dependencies now cross under public names: each owning module
defines the helper without the underscore, and the consumer imports that. This
test reads the source rather than the behaviour, in the shape of the two
precedents: it parses each reported importer - deferred imports included -
and fails if one of the reported private names is imported from its reported
source again, and it checks the public name is really the owning module's own
definition, not an alias parked beside a surviving private one.

Issue #992 widened the same rule from the six reported sites to the whole
package: every ``src/nextdns_mcp`` module is scanned, in every spelling that
crosses a boundary — relative and absolute imports, deferred imports, and
attribute calls through an imported module (``client._log_safe_error(e)`` is
the same coupling with a dot instead of a ``from``). The edges the scan still
finds are listed by name in ``LEGACY_CROSS_MODULE_PRIVATES``: the
compatibility re-export blocks whose owning cards and boundary suites pin the
private name (``config``, ``server``, ``call_log/__init__``, ``tools/logs``),
and the intra-``tools/logs`` helpers that card has not moved yet. The list is
exact so every edge stays someone's decision, and it only ever shrinks.

``lifespan.py`` no longer imports ``download_registry`` at all: the lifespan
publishes the whole ``ServerResources`` in one ambient var rather than writing
each holder's override var (issue #954).

SPDX-License-Identifier: MIT
"""

import ast
import importlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = REPO_ROOT / "src"
SRC_DIR = SOURCE_ROOT / "nextdns_mcp"
PACKAGE = "nextdns_mcp"

REPORTED_PRIVATE_IMPORTS: dict[str, dict[str, frozenset[str]]] = {
    "generative.py": {"chart_placement": frozenset({"_validate_chart_placement"})},
    "utils.py": {"config": frozenset({"_BOOL_FALSE_TOKENS", "_BOOL_TRUE_TOKENS"})},
    "transport.py": {"client": frozenset({"_log_safe_error", "_redacted"})},
    "spec_tools.py": {
        "spec_arguments": frozenset({"_PATH_PLACEHOLDER", "_malformed_profile_id_payload", "_unsafe_path_arguments"}),
        "spec_descriptions": frozenset({"_required"}),
        "spec_series": frozenset(
            {
                "_capped_transport_kwargs",
                "_ceiling_measured_on_the_wire",
                "_series_budget_for_generated_call",
                "_series_refusal",
            }
        ),
        "spec_validation": frozenset({"_normalized_for_validation", "_schema_validation_payload"}),
        "transport": frozenset({"_api_request_payload"}),
    },
    "tool_search.py": {
        "tool_search_answer": frozenset({"_budget_results", "_compact_entry", "_fallback_answer"}),
        "tool_search_rank": frozenset(
            {
                "_CatalogWordMemos",
                "_CatalogWords",
                "_catalog_words_memo",
                "_named_tools",
                "_rank_by_name_overlap",
                "_strip_scope_mentions",
                "_variant_words",
                "_words",
            }
        ),
        "constants": frozenset({"_is_write_tool"}),
    },
    "tool_search_shape.py": {
        "relaxation": frozenset({"_append_content_note", "_sync_result_content"}),
        "tool_search_rank": frozenset(
            {
                "_CatalogWordMemos",
                "_CatalogWords",
                "_catalog_words_for",
                "_catalog_words_memo",
                "_flat_key",
                "_tool_properties",
                "_word_scorer",
                "_words",
            }
        ),
    },
    "spec_validation.py": {"spec_arguments": frozenset({"_mapped_location", "_query_value"})},
    "spec_descriptions.py": {"utils": frozenset({"_truncate_at_boundary"})},
    "tool_search_answer.py": {"utils": frozenset({"_truncate_at_boundary"})},
    "tools/doh.py": {"client": frozenset({"_log_safe_error"})},
    "call_log/middleware.py": {"call_log.store": frozenset({"_append_row"})},
    "call_log/record.py": {
        "call_log.evidence": frozenset({"_result_evidence"}),
        "call_log.projection": frozenset({"_result_text"}),
    },
}

PUBLIC_DEFINITIONS: dict[str, frozenset[str]] = {
    "chart_placement": frozenset({"validate_chart_placement"}),
    "profile_access": frozenset({"BOOL_FALSE_TOKENS", "BOOL_TRUE_TOKENS"}),
    "client": frozenset({"log_safe_error", "redacted"}),
    "tools.logs.retention": frozenset({"download_registry"}),
    "spec_arguments": frozenset(
        {"PATH_PLACEHOLDER", "malformed_profile_id_payload", "unsafe_path_arguments", "mapped_location", "query_value"}
    ),
    "spec_descriptions": frozenset({"required"}),
    "spec_series": frozenset(
        {
            "capped_transport_kwargs",
            "ceiling_measured_on_the_wire",
            "series_budget_for_generated_call",
            "series_refusal",
        }
    ),
    "spec_validation": frozenset({"normalized_for_validation", "schema_validation_payload"}),
    "transport": frozenset({"api_request_payload"}),
    "tool_search_answer": frozenset({"budget_results", "compact_entry", "fallback_answer"}),
    "tool_search_rank": frozenset(
        {
            "CatalogWordMemos",
            "CatalogWords",
            "catalog_words_for",
            "catalog_words_memo",
            "comparable_words",
            "flat_key",
            "named_tools",
            "rank_by_name_overlap",
            "strip_scope_mentions",
            "tool_properties",
            "variant_words",
            "word_scorer",
        }
    ),
    "relaxation": frozenset({"append_content_note", "sync_result_content"}),
    "utils": frozenset({"truncate_at_boundary"}),
    "call_log.store": frozenset({"append_row"}),
    "constants": frozenset({"is_write_tool"}),
    "server": frozenset({"run_server"}),
}

# Every private edge the whole-package scan still finds, named exactly. Each
# entry is another card's (or another boundary suite's) decision, not this
# rule's exception: pinned by test_mcp_run_options.py (server's run-option
# rebinds), test_json_bounds.py (call_log's bounds re-export), and
# test_log_boundaries.py (the tools.logs package surface and its intra-package
# helpers). Add nothing here without naming the card that owns the edge.
LEGACY_CROSS_MODULE_PRIVATES: dict[str, dict[str, frozenset[str]]] = {
    "call_log/__init__.py": {"call_log.projection": frozenset({"_PROJECTION_BOUNDS"})},
    "config.py": {
        "profile_access": frozenset(
            {
                "_BOOL_FALSE_TOKENS",
                "_BOOL_TOKENS",
                "_BOOL_TRUE_TOKENS",
                "_combine_readable",
                "_combine_set_readable",
                "_is_allow_all",
                "_is_empty_profile_list",
                "_mutable_profile_set",
                "_normalized_profile_ids",
                "_parse_bool_env",
                "_profile_ids_env",
                "_profile_list_env",
                "_read_only_from_env",
                "_strict_bool_env",
            }
        )
    },
    "server.py": {
        "run_options": frozenset({"_is_loopback_host", "_parse_port", "_resolve_transport"}),
        "tools.logs": frozenset({"_download_logs_to_tempfile"}),
    },
    "tools/logs/__init__.py": {
        "tools.logs.guard": frozenset({"_check_download_redirect_target", "_is_public_address"}),
        "tools.logs.redirects": frozenset(
            {"_MAX_DOWNLOAD_REDIRECTS", "_follow_redirects_to_tempfile", "_redirect_client_owner"}
        ),
        "tools.logs.retention": frozenset({"_download_registry", "_note_successful_download", "_remove_temp_file"}),
        "tools.logs.stream": frozenset({"_raise_for_streamed_status", "_write_stream_to_tempfile"}),
        "tools.logs.tool": frozenset({"_download_error_details", "_download_logs_to_tempfile"}),
    },
    "tools/logs/redirects.py": {
        "tools.logs.guard": frozenset({"_BorrowedTransport", "_PinnedTransport", "_check_download_redirect_target"}),
        "tools.logs.stream": frozenset({"_write_stream_to_tempfile"}),
    },
    "tools/logs/stream.py": {
        "tools.logs.preview": frozenset(
            {"_append_preview", "_flush_tail", "_preview_full", "_previewable", "_skip_dropped_record_tail"}
        )
    },
    "tools/logs/tool.py": {
        "tools.logs.redirects": frozenset({"_stream_download_to_path"}),
        "tools.logs.retention": frozenset(
            {"_commit_download", "_forget_download", "_note_successful_download", "_remove_temp_file"}
        ),
    },
}


def _importer_parts(module_file: Path) -> list[str]:
    """The dotted parts of an importing file under ``src``, ``__init__`` dropped."""
    parts = list(module_file.relative_to(SOURCE_ROOT).parts)
    parts[-1] = parts[-1][:-3]
    if parts[-1] == "__init__":
        parts.pop()
    return parts


def _resolved_source(module_file: Path, node: ast.ImportFrom) -> str:
    """The module an ``ImportFrom`` pulls its names from, as a dotted name.

    Relative to ``SOURCE_ROOT`` (``src``), not to ``SRC_DIR``, so the
    ``nextdns_mcp`` root survives every spelling — resolution that dropped it
    is the WORK-339 send-back shape, where a relative import matched none of
    the absolute guards and the rule passed whatever the module imported.
    A package ``__init__`` anchors on itself; a module file anchors on its
    parent package; each further leading dot walks one level up.
    """
    parts = _importer_parts(module_file)
    if module_file.name != "__init__.py":
        parts = parts[:-1]
    for _ in range(node.level - 1):
        parts = parts[:-1]
    if node.module:
        parts.append(node.module)
    return ".".join(parts)


def _relative(dotted: str) -> str:
    """A resolved dotted name without the package root, as the tables spell it."""
    if dotted == PACKAGE:
        return ""
    if dotted.startswith(PACKAGE + "."):
        return dotted[len(PACKAGE) + 1 :]
    return dotted


def _is_package_module(dotted: str) -> bool:
    """Whether a dotted name names a module of this package, not a symbol."""
    if not dotted.startswith(PACKAGE + "."):
        return False
    path = SOURCE_ROOT.joinpath(*dotted.split("."))
    return path.with_suffix(".py").is_file() or (path / "__init__.py").is_file()


def _import_bindings(module_file: Path, node: ast.Import | ast.ImportFrom) -> dict[str, str]:
    """Names one import statement binds in its own scope, resolved to absolute dotted names.

    ``import a.b``, ``from .. import x`` and ``from .m import sub`` all bind a
    name that code can later dot into (``x._helper(...)``). Each resolves to
    the same absolute module an import spelling would name; binding in the
    scope where the import actually executes is what keeps two deferred
    imports that reuse a local name (`helper`) from overwriting one another.
    """
    bindings: dict[str, str] = {}
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name == PACKAGE or alias.name.startswith(PACKAGE + "."):
                if alias.asname:
                    bindings[alias.asname] = alias.name
                else:
                    bindings[alias.name.split(".")[0]] = alias.name.split(".")[0]
    else:
        source = _resolved_source(module_file, node) if node.level else (node.module or "")
        if source == PACKAGE or source.startswith(PACKAGE + "."):
            for alias in node.names:
                bindings[alias.asname or alias.name] = f"{source}.{alias.name}"
    return bindings


def _import_targets(module_file: Path, node: ast.Import | ast.ImportFrom) -> set[str]:
    """Every module of this package one import statement reaches, in any spelling.

    Both ``Import`` and ``ImportFrom`` count: ``import nextdns_mcp.tool_search_shape``
    and ``from .. import tool_search_shape`` wire the same edge as
    ``from ..tool_search_shape import is_write_tool``, and a check that only
    reads ``ImportFrom`` misses the first two.
    """
    if isinstance(node, ast.Import):
        return {alias.name for alias in node.names if alias.name == PACKAGE or alias.name.startswith(PACKAGE + ".")}
    source = _resolved_source(module_file, node) if node.level else (node.module or "")
    if not (source == PACKAGE or source.startswith(PACKAGE + ".")):
        return set()
    targets = {source}
    for alias in node.names:
        submodule = f"{source}.{alias.name}"
        if _is_package_module(submodule):
            targets.add(submodule)
    return targets


class _ScopeScanner(ast.NodeVisitor):
    """Collects private crossings with aliases resolved in their lexical scope.

    Function and class bodies get their own alias table layered over the
    enclosing one; ``if``/``try``/``with`` blocks share their function's table,
    just as Python binds those names. A sibling function's deferred import of
    the same local name therefore neither hides nor forges an edge here.
    """

    def __init__(self, module_file: Path) -> None:
        self.module_file = module_file
        self.scopes: list[dict[str, str]] = [{}]
        self.found: set[tuple[str, str]] = set()

    def visit_Module(self, node: ast.Module) -> None:
        # Module-scope imports bind wherever they sit in the file: a function
        # defined above the import it uses still sees that name at call time,
        # so the module table is built from the whole module body first.
        # Only module scope is pre-seeded; function bodies keep their own
        # table, which is what keeps two deferred imports reusing one local
        # name from masking each other.
        self._seed_module_scope(node.body)
        self.generic_visit(node)

    def _seed_module_scope(self, body: list[ast.stmt]) -> None:
        for stmt in body:
            if isinstance(stmt, ast.Import | ast.ImportFrom):
                self.scopes[0].update(_import_bindings(self.module_file, stmt))
            elif not isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                for _, value in ast.iter_fields(stmt):
                    if isinstance(value, list):
                        self._seed_module_scope(value)

    def _lookup(self, local: str) -> str | None:
        for scope in reversed(self.scopes):
            if local in scope:
                return scope[local]
        return None

    def _in_new_scope(self, node: ast.AST) -> None:
        self.scopes.append({})
        self.generic_visit(node)
        self.scopes.pop()

    visit_FunctionDef = _in_new_scope
    visit_AsyncFunctionDef = _in_new_scope
    visit_ClassDef = _in_new_scope

    def visit_Import(self, node: ast.Import) -> None:
        self.scopes[-1].update(_import_bindings(self.module_file, node))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.scopes[-1].update(_import_bindings(self.module_file, node))
        dotted = _resolved_source(self.module_file, node) if node.level else (node.module or "")
        if dotted == PACKAGE or dotted.startswith(PACKAGE + "."):
            for alias in node.names:
                if alias.name.startswith("_") and not alias.name.startswith("__"):
                    self.found.add((_relative(dotted), alias.name))

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith("_") and not node.attr.startswith("__"):
            chain = _attribute_chain(node)
            module = self._lookup(chain[0]) if chain is not None else None
            if chain is not None and module is not None:
                if len(chain) > 2:
                    module = ".".join([module, *chain[1:-1]])
                if _is_package_module(module):
                    self.found.add((_relative(module), node.attr))
        self.generic_visit(node)


def _attribute_chain(node: ast.Attribute) -> list[str] | None:
    """The full dotted chain of an attribute access, or None if it starts on a call."""
    chain = [node.attr]
    current: ast.expr = node.value
    while isinstance(current, ast.Attribute):
        chain.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    chain.append(current.id)
    chain.reverse()
    return chain


def _crossings_in_source(module_file: Path, source: str) -> set[tuple[str, str]]:
    """``(source module, name)`` for every private name this file takes across a boundary.

    Covers the three spellings #992 found: ``from .m import _x`` (relative or
    absolute, at any nesting level or deferred inside a function), and dotted
    calls through an imported module — ``client._log_safe_error(e)`` couples
    the caller to the private name exactly as an import does. Names the
    owning module itself spells (locals, methods, class attributes) never
    match: only chains rooted at a module of this package are reported.
    """
    scanner = _ScopeScanner(module_file)
    scanner.visit(ast.parse(source, filename=str(module_file)))
    return scanner.found


def _crossings(module_file: Path) -> set[tuple[str, str]]:
    return _crossings_in_source(module_file, module_file.read_text(encoding="utf-8"))


def test_scan_sees_every_spelling_of_a_private_crossing():
    """The scan itself is proven against the shapes the #992 findings took.

    A boundary rule that resolves one spelling and misses the next is the
    WORK-339 send-back: these are the exact forms the surviving findings used,
    each written as it would have to reappear.
    """
    cases = [
        ("tools/doh.py", "from ..client import _log_safe_error\n"),
        ("tools/logs/tool.py", "from ... import client\n\nclient._log_safe_error(exc)\n"),
        ("tools/logs/redirects.py", "from . import guard\n\nawait guard._check_download_redirect_target(url)\n"),
        ("server.py", "import nextdns_mcp.run_options\n\nnextdns_mcp.run_options._parse_port()\n"),
        ("lifespan.py", "from nextdns_mcp.tools.logs import _redirect_client_owner\n"),
        ("tool_search_shape.py", "from .tool_search_rank import _flat_key\n"),
    ]
    for importer_rel, source in cases:
        found = _crossings_in_source(SRC_DIR / importer_rel, source)
        assert found, f"the scan missed a private crossing in {importer_rel}: {source!r}"
    shadowed = _crossings_in_source(
        SRC_DIR / "lifespan.py",
        "def one():\n"
        "    from . import client as helper\n"
        "    return helper._relative_request_path('/profiles/abc')\n"
        "\n"
        "def two():\n"
        "    from .utils import schema_required as helper\n"
        "    return helper\n",
    )
    assert shadowed == {("client", "_relative_request_path")}, shadowed

    ordered = _crossings_in_source(
        SRC_DIR / "lifespan.py",
        "def use():\n    return client._relative_request_path('/profiles/abc')\n\nuse()\nfrom . import client\n",
    )
    assert ordered == {("client", "_relative_request_path")}, ordered


def test_inverted_edge_guards_see_every_import_spelling():
    """Both inverted-edge checks catch ``Import`` and ``ImportFrom``, relative or absolute."""
    module_file = SRC_DIR / "call_log/middleware.py"
    for source in (
        "from .. import tool_search_shape\n",
        "from ..tool_search_shape import is_write_tool\n",
        "import nextdns_mcp.tool_search_shape\n",
        "import nextdns_mcp.tool_search_shape as shape\n",
        "def deferred():\n    from .. import tool_search_shape\n",
        "from nextdns_mcp import tool_search_shape\n",
    ):
        tree = ast.parse(source)
        targets = set().union(
            *(_import_targets(module_file, n) for n in ast.walk(tree) if isinstance(n, ast.Import | ast.ImportFrom))
        )
        assert "nextdns_mcp.tool_search_shape" in targets, source
    clean = ast.parse("from ..constants import is_write_tool\n")
    targets = set().union(
        *(_import_targets(module_file, n) for n in ast.walk(clean) if isinstance(n, ast.Import | ast.ImportFrom))
    )
    assert targets == {"nextdns_mcp.constants"}


def test_no_private_name_crosses_a_module_boundary_anywhere_in_src():
    """A name that crosses a module boundary is that module's API: no underscore.

    Deferred (function-level) imports count too - a lazy import is the same
    coupling with a delay on it - and so does an attribute call through an
    imported module. What the scan finds and this test allows is exactly
    ``LEGACY_CROSS_MODULE_PRIVATES``, edge by edge.
    """
    for module_file in sorted(SRC_DIR.rglob("*.py")):
        importer = str(module_file.relative_to(SRC_DIR))
        allowed = LEGACY_CROSS_MODULE_PRIVATES.get(importer, {})
        for source, name in _crossings(module_file):
            assert name in allowed.get(source, frozenset()), (
                f"{importer} reaches across the module boundary into {source}.{name}; "
                "a cross-module helper crosses under the public name its owning "
                "module defines (issues #783, #992)"
            )


def test_legacy_entries_are_all_still_present():
    """The exception table documents the tree as it is: a cleaned-up edge stays cleaned up.

    Without this, deleting the last use of a legacy private name would leave
    its allow-list entry behind, and the next private import of that name
    would ride in on an entry nobody still needs.
    """
    for importer_rel, sources in LEGACY_CROSS_MODULE_PRIVATES.items():
        found = _crossings(SRC_DIR / importer_rel)
        for source, names in sources.items():
            missing = names - {name for edge_source, name in found if edge_source == source}
            assert not missing, (
                f"{importer_rel} no longer reaches {source}.{sorted(missing)}; drop the allow-list entry"
            )


def test_no_reported_private_import_is_restored():
    """A name that crosses a module boundary is that module's API: no underscore.

    Deferred (function-level) imports count too - a lazy import is the same
    coupling with a delay on it.
    """
    for importer_rel, sources in REPORTED_PRIVATE_IMPORTS.items():
        importer = SRC_DIR / importer_rel
        tree = ast.parse(importer.read_text(encoding="utf-8"), filename=str(importer))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            forbidden = sources.get(_relative(_resolved_source(importer, node)))
            if not forbidden:
                continue
            for alias in node.names:
                assert alias.name not in forbidden, (
                    f"{importer_rel} imports private {node.module}.{alias.name} again; "
                    "cross-module helpers cross under public names (issue #783)"
                )


def test_every_reported_helper_is_defined_publicly_in_its_owning_module():
    """The public name is the owning module's own definition, and the reported
    importer binds that same object - not a copy, and not an alias over a
    surviving private definition."""
    for source, names in PUBLIC_DEFINITIONS.items():
        module = importlib.import_module(f"nextdns_mcp.{source}")
        for name in names:
            assert hasattr(module, name), f"nextdns_mcp.{source}.{name} is missing"
    for importer_rel, sources in REPORTED_PRIVATE_IMPORTS.items():
        importer = importlib.import_module(f"nextdns_mcp.{importer_rel.removesuffix('.py').replace('/', '.')}")
        for source in sources:
            defining = importlib.import_module(f"nextdns_mcp.{source}")
            for private_name in sources[source]:
                public_name = private_name.lstrip("_")
                if public_name == "words":
                    public_name = "comparable_words"  # `words` would shadow locals in the owning module
                assert getattr(importer, public_name, None) is getattr(defining, public_name), (
                    f"{importer_rel} does not bind nextdns_mcp.{source}.{public_name}"
                )


def test_the_compat_aliases_stay_deleted():
    """#992 removed the aliases instead of repointing them; they stay removed.

    An alias re-added beside the public name is how the private spelling comes
    back without any import line showing the coupling.
    """
    for module_name, names in (
        ("client", ("_redacted", "_log_safe_error")),
        ("tool_search_rank", ("_words", "_catalog_words_memo", "_CatalogWords", "_CatalogWordMemos")),
    ):
        module = importlib.import_module(f"nextdns_mcp.{module_name}")
        for name in names:
            assert not hasattr(module, name), f"nextdns_mcp.{module_name}.{name} came back"


def test_the_call_log_does_not_import_the_disclosure_modules():
    """#992's inverted edge: the log asked ``tool_search_shape`` what a write is.

    ``is_write_tool`` lives in ``constants`` beside ``is_write_operation``, so
    the log and the disclosure paths read one definition without importing
    each other; the row digest moved to ``payload`` for the same reason.
    """
    disclosure = {"tool_search", "tool_search_answer", "tool_search_rank", "tool_search_shape"}
    for module_file in sorted((SRC_DIR / "call_log").rglob("*.py")):
        tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Import | ast.ImportFrom):
                continue
            for dotted in _import_targets(module_file, node):
                root = _relative(dotted).split(".")[0]
                assert root not in disclosure, f"{module_file.name} imports the disclosure module {dotted} again"


def test_the_generator_does_not_reach_into_the_call_log():
    """The second inverted edge #992 closed: ``generative.py`` imported ``call_log.projection.code_sha256``.

    The digest now lives in dependency-free ``payload``; the generator has no
    business reaching into the log package under any import spelling.
    """
    module_file = SRC_DIR / "generative.py"
    tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        for dotted in _import_targets(module_file, node):
            root = _relative(dotted).split(".")[0]
            assert root != "call_log", f"generative.py imports the call_log package {dotted} again"
