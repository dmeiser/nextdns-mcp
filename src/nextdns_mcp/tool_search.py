"""Mount FastMCP's BM25 progressive tool disclosure.

The transform adds a full-catalog fallback and name-aware re-ranking. Ranking,
answer construction, and call-shape repair live in ``tool_search_rank``,
``tool_search_answer``, and ``tool_search_shape`` respectively. ADR 0003 owns
the disclosure decision, synthetic tool contract, and middleware invariants.

SPDX-License-Identifier: MIT
"""

import functools
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from fastmcp.server.transforms.search import BM25SearchTransform
from fastmcp.tools.base import Tool
from fastmcp.tools.function_tool import FunctionTool

from .config import ConfigurationError
from .tool_search_answer import (
    SEARCH_ANSWER_MAX_BYTES,
    SEARCH_FALLBACK_MAX_BYTES,
    begin_exact_named_answer,
    begin_fallback_answer,
    budget_results,
    compact_entry,
    end_exact_named_answer,
    exact_named_answer,
    fallback_answer,
    fallback_answer_scope,
)
from .tool_search_rank import (
    CatalogWordMemos,
    CatalogWords,
    catalog_words_memo,
    comparable_words,
    exact_named_tools,
    named_tools,
    rank_by_name_overlap,
    strip_scope_mentions,
    variant_words,
)
from .tool_search_shape import is_write_tool

CATALOG_MAX_RESULTS = 6

# How many leading characters of a caller's query take part in scoring. The
# scope-mention walk backtracks quadratically on query length (measured: 8 KB
# ~1.4 s, 64 KB ~88 s, synchronously on every search), so the query is cut
# before any scoring runs.
MAX_SEARCH_QUERY_CHARS = 512

_SEARCH_TOOL_DESCRIPTION = """Search this server's tools with the words of the task.

Takes one argument object, {"query": "<words of the task>"}. The answer is an
array of the matching tools in rank order, each an object with its exact `name`,
its `description`, and its full input schema. A name that search_tools did not
return, and that the server's instructions do not list, is not a tool of this
server.
"""

_CALL_TOOL_DESCRIPTION = """Run one of this server's tools by the exact name returned by search_tools.

Takes exactly one argument object, {"name": "<tool>", "arguments": {<that tool's
parameters>}}; the name and the arguments are not two separate inputs. `name`
selects one tool: one search result's `name` field. If the search answer itself
is passed instead - the array of results, or one result object - it resolves to
the highest-ranked tool in it, because the answer is in rank order; a
multi-result answer whose highest-ranked tool is a write is refused rather than
executed, and the refusal names the candidates so the call can be re-sent with
one name. Anything search_tools did not return is not a tool of this server. A
failed call returns a JSON payload with an error `code` and, when available, a
`hint`.
"""


class FallbackBM25SearchTransform(BM25SearchTransform):
    """BM25 search with a full-catalog fallback and name-aware ranking.

    Keeps the disclosure flow intact (tools/list still hides the real tools;
    the model must still search then call_tool) but makes discovery robust to
    unhelpful queries. FastMCP keeps ``_search``, ``_make_search_tool`` and
    ``_make_call_tool`` private, and ``BaseSearchTransform.__init__`` sets
    ``_max_results`` privately too; this subclass borrows exactly that surface
    (rendering through the base's ``search_result_serializer`` hook, plus the
    synthetic search tool's ``FunctionTool.fn``), on the only subclass there
    is, and keeps the ``fastmcp>=4.1.8`` floor with it - the annotations below
    name the borrowed attributes and ``_build_search_tool`` checks the ``fn``
    hook at build time, so a FastMCP bump finds them instead of failing at
    request time.

    The catalog-derived word structures, the compacted per-tool payloads, and
    the two synthetic Tools are memoized on the instance: all of them are
    constants of a static catalog, and rebuilding them per query was the
    measured hot path.
    """

    _max_results: int

    def __init__(
        self,
        *,
        max_results: int = 5,
        always_visible: list[str] | None = None,
        search_tool_name: str = "search_tools",
        call_tool_name: str = "call_tool",
        search_result_serializer: Any = None,
        endpoints: Mapping[str, tuple[str, str]],
    ) -> None:
        super().__init__(
            max_results=max_results,
            always_visible=always_visible,
            search_tool_name=search_tool_name,
            call_tool_name=call_tool_name,
            search_result_serializer=search_result_serializer,
        )
        # FastMCP's own constructor registers the serializer with ``or``, which
        # discards a supplied callable that evaluates false (a callable object
        # with __bool__/__len__). Register it on the instance instead so the
        # caller's shape always reaches the base ``_render_results``.
        self._search_result_serializer = (
            self._serialize_results if search_result_serializer is None else search_result_serializer
        )
        self._endpoints: dict[str, tuple[str, str]] = dict(endpoints)
        self._word_memos = CatalogWordMemos()
        self._compacted_cache: dict[str, tuple[tuple[Any, ...], tuple[Any, ...], dict[str, Any], int]] = {}
        self._synthetic_tools: dict[str, Tool] = {}

    def _catalog_words(self, tools: Sequence[Tool]) -> CatalogWords:
        """The catalog's word structures, memoized by its tool names (see catalog_words_memo)."""
        return catalog_words_memo(self._word_memos, tools)

    def _augment_query(self, query: str, variants: set[str]) -> str:
        """Widen a lexical query with the catalog's own other spellings.

        bm25 indexes raw text with no stemming, so the partner spellings ride
        along as extra terms (see variant_words). Without variants, the
        caller's query is exactly what was asked and stays untouched.
        """
        if not variants:
            return query
        return " ".join([query, *sorted(variants)])

    async def _search(self, tools: Sequence[Tool], query: str) -> Sequence[Tool]:
        """BM25 with named-tool rescue and fallback, then the name re-rank.

        The re-rank runs over the FULL merged list and the slice comes last:
        slicing to max_results first cut tools that belonged in the answer
        before the name scorer ever saw them, worst on the fallback path where
        the ranking is the only signal left.

        Publishes whether this query fell back (``begin_fallback_answer``) for
        the following render to pick the matching byte budget, but only inside
        ``fallback_answer_scope()`` - the synthetic search tool installs that
        scope, and an in-process caller rendering its own answer has to wrap
        the search-and-render pair in it. Outside a scope the task's mode is
        left untouched, so a search that never renders leaks nothing.
        """
        query = query[:MAX_SEARCH_QUERY_CHARS] if isinstance(query, str) else query
        catalog = self._catalog_words(tools)
        stripped = strip_scope_mentions(query, catalog.scope)
        # Name matching must use the caller's words, not the widened scoring query.
        scored = self._augment_query(
            stripped,
            variant_words(stripped, catalog.raw_names, exclude=catalog.name_shared | catalog.vocab_shared),
        )
        results = list(await super()._search(tools, scored) or [])
        stripped_words = comparable_words(stripped)
        words = stripped_words | ((comparable_words(query) - stripped_words) & catalog.scope)
        named = named_tools(words, catalog)
        exact = exact_named_tools(query, catalog.flat_lookup, catalog.max_name_words)
        if not results:
            results = sorted(
                tools,
                key=lambda t: (is_write_tool(getattr(t, "name", ""), self._endpoints, t), getattr(t, "name", "")),
            )
            fell_back = True
        else:
            fell_back = False
        merged = _merge_named_results(results, tools, named | exact)
        ranked = rank_by_name_overlap(merged, stripped, catalog, query_words=stripped_words)
        ranked = prefer_intent(ranked, stripped, self._endpoints, query_words=stripped_words)
        ranked = prefer_series(ranked, stripped, query_words=stripped_words)
        begin_fallback_answer(fell_back)
        return _select_results(ranked, exact, self._max_results, fell_back)

    def _make_synthetic_tool(self, key: str, build: Callable[[], Tool], description: str) -> Tool:
        """The cached build of one synthetic tool, with this server's contract on it.

        FastMCP rebuilds a Tool on every listing; these two are constants of
        this transform, so the first build is the one kept, and its description
        is replaced once at that moment.
        """
        tool = self._synthetic_tools.get(key)
        if tool is None:
            tool = build()
            tool.description = description
            self._synthetic_tools[key] = tool
        return tool

    def _make_search_tool(self) -> Tool:
        """FastMCP's search tool, with this server's discovery contract on it.

        Under disclosure these two synthetic tools are the only entries in
        ``tools/list``, so their descriptions are the always-visible place to
        state how the server is meant to be used. FastMCP's own wording is a
        one-liner that never says the catalog is hidden or that guessing fails.
        """
        return self._make_synthetic_tool("search", self._build_search_tool, _SEARCH_TOOL_DESCRIPTION)

    def _build_search_tool(self) -> Tool:
        """The base search tool with ``fallback_answer`` scoped around search-and-render.

        ``FunctionTool.fn`` is a new borrowed upstream hook (ADR 0008): the
        scope is installed by replacing the callable ``Tool.run`` invokes, so
        a FastMCP bump that makes the base builder return another subtype,
        renames ``fn``, or freezes it raises ``ConfigurationError`` here
        instead of silently leaking ``fallback_answer`` at request time.
        ``functools.wraps`` keeps the base body as ``__wrapped__`` so FastMCP
        still resolves the ``ctx`` parameter from its original signature.
        """
        search_tool = super()._make_search_tool()
        if not isinstance(search_tool, FunctionTool) or not callable(getattr(search_tool, "fn", None)):
            raise ConfigurationError(
                "FastMCP's search_tools builder no longer returns a FunctionTool with a writable `fn`; "
                "the fallback-answer scope cannot be installed."
            )
        search_body = search_tool.fn

        @functools.wraps(search_body)
        async def scoped_search_body(*args: Any, **kwargs: Any) -> Any:
            async with fallback_answer_scope():
                return await search_body(*args, **kwargs)

        try:
            search_tool.fn = scoped_search_body
        except (AttributeError, TypeError, ValueError) as exc:  # frozen model / read-only property
            raise ConfigurationError(
                "FastMCP's search_tools builder no longer returns a FunctionTool with a writable `fn`; "
                "the fallback-answer scope cannot be installed."
            ) from exc
        return search_tool

    def _make_call_tool(self) -> Tool:
        """FastMCP's call_tool proxy, with this server's contract on it (cached)."""
        return self._make_synthetic_tool("call", super()._make_call_tool, _CALL_TOOL_DESCRIPTION)

    def _serialize_results(self, tools: Sequence[Tool]) -> list[dict[str, Any]]:
        """FastMCP's search shape, from the cache, under the mode's byte budget.

        Ranked answers are held to SEARCH_ANSWER_MAX_BYTES for non-exact
        entries, with exact full-name matches kept ahead of them up to
        SEARCH_FALLBACK_MAX_BYTES; the full-catalog fallback (every tool,
        reads first) is held to SEARCH_FALLBACK_MAX_BYTES and must contain
        every catalog entry - a fallback that dropped entries silently taught
        the caller the catalog was smaller than it is.
        The answer is a fresh LIST per render, so a caller that reorders,
        replaces, or clears the answer it holds cannot change the next one. Its
        entries are the cached payloads themselves. The cache is read-only by
        convention, not by enforcement: nothing on the mounted path writes to
        an answer - FastMCP serializes the returned list straight to the wire,
        so every client receives its own decoded copy - but an in-process
        caller that edits a returned entry writes into the cache, and the write
        is visible to later answers for that tool. That is the same boundary
        the compacted payload already had one level down, where `inputSchema`
        is the cache's own object either way; the per-entry shallow copy this
        replaced paid a dict per kept entry per answer to fence only the top
        level of it.
        """
        fell_back = fallback_answer.get()
        budget = SEARCH_FALLBACK_MAX_BYTES if fell_back else SEARCH_ANSWER_MAX_BYTES
        exact_names = frozenset[str]() if fell_back else exact_named_answer.get()
        try:
            return budget_results([self._cached_compaction(tool) for tool in tools], budget, exact_names)
        finally:
            end_exact_named_answer()

    def _cached_compaction(self, tool: Tool) -> tuple[dict[str, Any], int]:
        """One tool's compacted payload and byte cost, cached per tool name.

        Keyed on the tool's NAME with a metadata fingerprint (see
        _tool_fingerprint), not on the Tool instance: FastMCP hands the search
        catalog a fresh ``model_copy`` of every app tool on every read, so an
        instance key missed the cache on each search and leaked one entry per
        app tool per query for the life of the server. A fingerprint hit
        reuses the payload; a miss - a re-registered tool, a changed
        description - rebuilds it and REPLACES the entry, so the cache holds
        one entry per tool name however often the catalog is re-read.

        What an answer receives is the cached payload dict itself, handed out
        as-is. The cache is read-only by convention, not enforcement: nothing
        in this module writes to a payload after it is built, and isolation
        for callers is guaranteed at the wire, not inside the process (see
        _serialize_results for the boundary an in-process write crosses).
        """
        fingerprint = _tool_fingerprint(tool)
        cached = self._compacted_cache.get(tool.name)
        if cached is None or cached[0] != fingerprint:
            dumped, cost = compact_entry(tool)
            pins = (
                tool.parameters,
                tool.output_schema,
                tool.annotations,
                tool.icons,
                tool.execution,
                tool.task_config,
            )
            cached = (fingerprint, pins, dumped, cost)
            self._compacted_cache[tool.name] = cached
        return cached[2], cached[3]


def _meta_key(meta: Mapping[str, Any] | None) -> str | None:
    """A content key for a tool's meta dict, which a per-read copy rebuilds.

    The wire meta of an app tool is a fresh dict on every catalog read with
    the same content, so identity cannot key it; the dict is small (the UI
    wiring), so content can. ``default=str`` keeps a non-JSON value from
    failing the render the key only guards.
    """
    if not meta:
        return None
    return json.dumps(meta, sort_keys=True, default=str)


def _tool_fingerprint(tool: Tool) -> tuple[Any, ...]:
    """A cheap change-detector for the metadata ``compact_entry`` renders.

    Compares by IDENTITY the structures a shallow ``model_copy`` shares with
    the registered tool (the schemas, annotations, icons, execution and task
    config - the heavy fields, and the reason a per-read copy of an unchanged
    tool must hit the cache), and by CONTENT the small values a copy rebuilds
    or the dump derives (name, version, title, description, tags, and the
    wire meta). The entry pins the identity-compared objects, so an id cannot
    be recycled under a live entry; a re-registered tool with new metadata
    misses and replaces. An in-place mutation of a shared schema is not
    detected - the instance key this replaced had the same blind spot.
    """
    return (
        tool.name,
        tool.version,
        tool.title,
        tool.description,
        id(tool.parameters),
        id(tool.output_schema),
        id(tool.annotations),
        id(tool.icons),
        id(tool.execution),
        id(tool.task_config),
        tuple(sorted(tool.tags)),
        _meta_key(tool.meta),
    )


# Incident: "read the current parental_services" ranked three writes above
# getParentalControlServices, and gemma-4-12b never reached the requested read.
_READ_VERBS = frozenset({"read", "show", "get", "list", "fetch", "view", "retrieve", "inspect", "check", "current"})
_WRITE_VERBS = frozenset(
    {"add", "remove", "delete", "replace", "update", "set", "create", "rename", "clear", "change", "put", "insert"}
)


def prefer_intent(
    ranked: Sequence[Tool],
    query: str,
    endpoints: Mapping[str, tuple[str, str]] | None,
    query_words: set[str] | None = None,
) -> list[Tool]:
    """Order reads before writes (or the reverse) when the query states which it wants.

    A stable partition, not a re-score: tools keep the order the name-overlap
    ranker gave them inside their own direction, so this only settles the case
    the ranker cannot see - a query whose verb names one direction while several
    tools of the other direction carry the same nouns. A query with no verb of
    either kind, or with both, is left exactly as ranked.
    """
    if query_words is None:
        query_words = comparable_words(query)
    wants_read = bool(query_words & _READ_VERBS)
    wants_write = bool(query_words & _WRITE_VERBS)
    if wants_read == wants_write:
        return list(ranked)
    reads, writes = _split_reads_writes(ranked, endpoints)
    return [*reads, *writes] if wants_read else [*writes, *reads]


def _partition[ItemT](items: Sequence[ItemT], predicate: Callable[[ItemT], bool]) -> tuple[list[ItemT], list[ItemT]]:
    """Stable single-pass partition: the items the predicate matches, then the ones it doesn't.

    Order inside each group is the order in ``items``, and each predicate runs
    once per item, so a match cannot disagree with itself between two passes.
    """
    matched: list[ItemT] = []
    rest: list[ItemT] = []
    for item in items:
        (matched if predicate(item) else rest).append(item)
    return matched, rest


def _split_reads_writes(
    ranked: Sequence[Tool], endpoints: Mapping[str, tuple[str, str]] | None
) -> tuple[list[Tool], list[Tool]]:
    """Stable partition of ranked tools into reads and writes, order kept inside each."""
    return _partition(ranked, lambda tool: not is_write_tool(tool.name, endpoints, tool))


def prefer_series(ranked: Sequence[Tool], query: str, query_words: set[str] | None = None) -> list[Tool]:
    """Put the raw series (``*Series``) tools first when the query asks for series data.

    ``plotAnalytics`` renders a chart from a series endpoint, so its description
    carries every word a series tool carries and it otherwise outranks them on
    prose. A query that names "series" (or "time series") is asking for the
    underlying data, and the ``*Series`` tools are the ones that answer it; the
    stable partition keeps their relative order and only settles the
    plot-versus-data case the ranker cannot see.
    """
    if not _wants_series(query, query_words):
        return list(ranked)
    series, rest = _split_series(ranked)
    if not series or not rest:
        return list(ranked)
    return [*series, *rest]


_SERIES_WORDS = frozenset({"serie", "series"})


def _wants_series(query: str, query_words: set[str] | None = None) -> bool:
    """The query names series data ("series" or its stem)."""
    if query_words is None:
        query_words = comparable_words(query)
    return bool(query_words & _SERIES_WORDS or "series" in (query or "").casefold())


def _split_series(ranked: Sequence[Tool]) -> tuple[list[Tool], list[Tool]]:
    """Stable partition of ranked tools into series tools and the rest, order kept inside each."""
    return _partition(ranked, lambda tool: "series" in tool.name.casefold())


def _select_results(ranked: Sequence[Tool], exact: set[str], max_results: int, fell_back: bool) -> list[Tool]:
    """Put exact full-name matches first and fill the remaining count budget."""
    named, rest = _partition(ranked, lambda tool: tool.name in exact)
    limit = len(ranked) if fell_back else max_results
    chosen = [*named, *rest[: max(0, limit - len(named))]]
    begin_exact_named_answer(frozenset(tool.name for tool in named))
    return chosen


def _merge_named_results(results: Sequence[Tool], tools: Sequence[Tool], named: set[str]) -> list[Tool]:
    """Put every tool the caller named into the answer, keeping BM25's order.

    A tool the caller named is never left out, but one BM25 already ranked keeps
    the place BM25 gave it: when two tools tie on the words they carry, the tie
    should fall back to how well their descriptions matched, not to the order
    the tools happen to be registered in. So: named-and-ranked first, then
    named-but-unranked, then everything else in ranked order.
    """
    picked, rest = _partition(results, lambda tool: tool.name in named)
    ranked_names = {tool.name for tool in results}
    missing = [tool for tool in tools if tool.name in named and tool.name not in ranked_names]
    return picked + missing + rest


def build_search_transform(mode: str, endpoints: Mapping[str, tuple[str, str]]) -> BM25SearchTransform | None:
    """Return the configured search transform for ``mode`` (``off`` -> None).

    ``endpoints`` is the ``tool name -> (method, path template)`` map from the
    server's route parse. The factory wires it into the transform so the
    full-catalog fallback classifies reads and writes from the spec itself -
    the fallback needs the map because a name-shape guess misreads every
    list* tool as a write.

    Any other mode raises: ``config`` validates NEXTDNS_TOOL_SEARCH against
    its own accepted list, and the factory must not turn a mode added there
    into silent "no disclosure" - this raise is the seam where the two lists
    meet, so a mode this module has not implemented fails loudly at startup
    instead of quietly disabling discovery.
    """
    if mode == "bm25":
        return FallbackBM25SearchTransform(max_results=CATALOG_MAX_RESULTS, endpoints=endpoints)
    if mode == "off":
        return None
    raise ConfigurationError(f"Unknown tool-search mode {mode!r}; expected 'bm25' or 'off'.")


from fastmcp.exceptions import ToolError

from .tool_search_answer import SEARCH_DESCRIPTION_CHARS
from .tool_search_shape import CallToolShapeMiddleware

__all__ = [
    "CATALOG_MAX_RESULTS",
    "SEARCH_ANSWER_MAX_BYTES",
    "SEARCH_DESCRIPTION_CHARS",
    "SEARCH_FALLBACK_MAX_BYTES",
    "CallToolShapeMiddleware",
    "FallbackBM25SearchTransform",
    "ToolError",
    "build_search_transform",
]
