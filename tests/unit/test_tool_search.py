"""Unit tests for NEXTDNS_TOOL_SEARCH progressive tool disclosure.

Covers the config parser (``get_tool_search_mode``), name-aware and
morphological ranking, published and synthetic tool descriptions,
search-path guards, and the server wiring that swaps FastMCP's search
transforms in. The call-path half of the suite lives in
``test_tool_search_call_path.py``.
"""

import json
from collections.abc import Sequence
from typing import Any

import pytest

from nextdns_mcp import tool_search as ts
from nextdns_mcp import tool_search_answer as search_answer
from nextdns_mcp import tool_search_shape as search_shape
from nextdns_mcp.config import ConfigurationError, get_tool_search_mode
from nextdns_mcp.server import build_mcp_server, published_tool_names
from nextdns_mcp.spec_tools import spec_tool_names
from tests.unit.conftest import compact_search_results


class TestGetToolSearchMode:
    """Tests for the NEXTDNS_TOOL_SEARCH parser."""

    def test_default_is_bm25(self, monkeypatch):
        monkeypatch.delenv("NEXTDNS_TOOL_SEARCH", raising=False)
        assert get_tool_search_mode() == "bm25"

    def test_empty_value_is_bm25(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "")
        assert get_tool_search_mode() == "bm25"

    @pytest.mark.parametrize("mode", ["off", "bm25"])
    def test_accepted_modes(self, monkeypatch, mode):
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", mode)
        assert get_tool_search_mode() == mode

    def test_case_insensitive_and_trimmed(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "  BM25 ")
        assert get_tool_search_mode() == "bm25"

    def test_invalid_mode_raises(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "semantic")
        with pytest.raises(ConfigurationError, match="NEXTDNS_TOOL_SEARCH"):
            get_tool_search_mode()


class TestNameAwareRanking:
    """The caller's own words should surface the tool whose NAME says them."""

    def test_words_splits_camel_case_and_singularizes(self):
        from nextdns_mcp.tool_search_rank import comparable_words

        assert comparable_words("queryTimeSeries") == {"query", "time", "sery"}
        assert comparable_words("getAnalyticsDomains") == {"get", "analytic", "domain"}
        assert comparable_words("delete profile") == {"delete", "profile"}
        assert comparable_words("categories") == {"category"}
        assert "category" in comparable_words("getPrivacyCategories")

    def test_a_word_is_shared_by_share_not_by_count(self):
        """Two carriers out of four cancel a word; two out of forty do not.

        The rule was calibrated against an eight-tool catalog, where two carriers was
        a quarter of everything. On the 78-operation document nearly every verb and
        noun has a second carrier, which cancelled the words that actually say which
        tool is meant and left the ordering to alphabetical ties.
        """
        from nextdns_mcp.tool_search_rank import _shared_words

        small = {f"tool{i}": ({"denylist"} if i < 2 else set()) for i in range(4)}
        large = {f"tool{i}": ({"denylist"} if i < 2 else set()) for i in range(40)}
        assert "denylist" in _shared_words(small)
        assert "denylist" not in _shared_words(large)

    def test_a_word_the_whole_catalog_carries_is_still_shared(self):
        from nextdns_mcp.tool_search_rank import _shared_words

        every = {f"tool{i}": {"profile"} for i in range(40)}
        assert "profile" in _shared_words(every)

    def test_a_name_leads_with_the_verb_that_decides_between_two_tools(self):
        """`addToDenylist` and `updateDenylistEntry` share their object, not their verb.

        Ranking them on shared words alone answers the update tool to a caller who
        asked to add, because "entry" is in one name while the verb is discounted as
        common. The word a name leads with is never discounted, and counts for more
        than any other word in it.
        """
        from fastmcp.tools.base import Tool

        from nextdns_mcp.tool_search_rank import rank_by_name_overlap

        tools = [
            Tool.from_function(lambda: None, name="getDenylist"),
            Tool.from_function(lambda: None, name="updateDenylistEntry"),
            Tool.from_function(lambda: None, name="replaceDenylist"),
            Tool.from_function(lambda: None, name="addToDenylist"),
        ]
        assert rank_by_name_overlap(tools, "add entry to denylist")[0].name == "addToDenylist"
        assert rank_by_name_overlap(tools, "change an entry in the denylist")[0].name == "updateDenylistEntry"

    def test_rank_prefers_name_overlap_and_keeps_underlying_order_on_ties(self):
        from fastmcp.tools.base import Tool

        from nextdns_mcp.tool_search_rank import rank_by_name_overlap

        tools = [
            Tool.from_function(lambda: None, name="getAnalyticsDomains"),
            Tool.from_function(lambda: None, name="listProfiles"),
            Tool.from_function(lambda: None, name="plotAnalytics"),
        ]
        ranked = [t.name for t in rank_by_name_overlap(tools, "generate analytics plot")]
        assert ranked == ["plotAnalytics", "getAnalyticsDomains", "listProfiles"]

    @pytest.mark.asyncio
    async def test_plot_query_ranks_plot_analytics_first(self, monkeypatch):
        """'generate analytics plot' used to put the analytics query tools ahead of it."""
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": "generate analytics plot"}, raise_on_error=False)
            names = [t.get("name") for t in found.data]
            assert names[0] == "plotAnalytics"

    @pytest.mark.asyncio
    async def test_fallback_results_are_name_ranked_too(self, monkeypatch):
        """When nothing matched, the caller's words are the only signal left."""
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": "doh"}, raise_on_error=False)
            assert found.data[0].get("name") == "dohLookup"

    @pytest.mark.asyncio
    async def test_a_tool_named_for_the_query_is_never_crowded_out(self, monkeypatch):
        """BM25 ranks prose; a longer description must not drop the tool that is
        literally named for the request (seen when full docstrings went live)."""
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": "doh"}, raise_on_error=False)
        assert "dohLookup" in [tool.get("name") for tool in found.data]


SEVEN_NAMED_TOOLS = (
    "deleteRewrite",
    "clearLogs",
    "plotAnalytics",
    "dohLookup",
    "overviewDashboard",
    "addToDenylist",
    "addToAllowlist",
)


class TestExactNamedToolPrecedence:
    """A query spelling full tool names never loses them to the top-6 / 8 KB slice (ADR 0003)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            "deleteRewrite clearLogs plotAnalytics dohLookup overviewDashboard addToDenylist addToAllowlist",
            "delete_rewrite clear_logs plot_analytics doh_lookup overview_dashboard add_to_denylist add_to_allowlist",
            "DELETEREWRITE CLEARLOGS PLOTANALYTICS DOHLOOKUP OVERVIEWDASHBOARD ADDTODENYLIST ADDTOALLOWLIST",
        ],
    )
    async def test_naming_more_than_six_tools_keeps_every_one_first(self, monkeypatch, query):
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": query}, raise_on_error=False)

        names = [tool.get("name") for tool in found.data]
        assert len(names) >= len(SEVEN_NAMED_TOOLS)
        assert set(names[: len(SEVEN_NAMED_TOOLS)]) == set(SEVEN_NAMED_TOOLS)
        answer_bytes = len(json.dumps(found.data, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        assert ts.SEARCH_ANSWER_MAX_BYTES < answer_bytes <= ts.SEARCH_FALLBACK_MAX_BYTES

    @pytest.mark.asyncio
    async def test_an_exact_name_followed_by_a_scope_identifier_survives(self, monkeypatch):
        from fastmcp import Client

        query = (
            "deleteRewrite clearLogs plotAnalytics dohLookup overviewDashboard "
            "addToDenylist addToAllowlist getProfile 87c444"
        )
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": query}, raise_on_error=False)

        names = [tool.get("name") for tool in found.data]
        assert set(names[:8]) == {*SEVEN_NAMED_TOOLS, "getProfile"}

    def test_exact_name_matching_reads_whole_tokens_and_longest_names(self):
        from nextdns_mcp.tool_search_rank import exact_named_tools

        flat_lookup = {
            "clearlogs": "clearLogs",
            "deleterewrite": "deleteRewrite",
            "getanalyticsips": "getAnalyticsIPs",
            "getanalyticsipsseries": "getAnalyticsIPsSeries",
        }
        assert exact_named_tools("please call delete_rewrite now", flat_lookup, 5) == {"deleteRewrite"}
        assert exact_named_tools("delete rewrite", flat_lookup, 5) == {"deleteRewrite"}
        assert exact_named_tools("_deleteRewrite,", flat_lookup, 5) == {"deleteRewrite"}
        assert exact_named_tools("getAnalyticsIPsSeries", flat_lookup, 5) == {"getAnalyticsIPsSeries"}
        assert exact_named_tools("getAnalyticsIPs getAnalyticsIPsSeries", flat_lookup, 5) == {
            "getAnalyticsIPs",
            "getAnalyticsIPsSeries",
        }
        assert exact_named_tools("delete", flat_lookup, 5) == set()
        assert exact_named_tools("rewrite delete", flat_lookup, 5) == set()
        assert exact_named_tools("deleteRewrite", {}, 0) == set()
        assert exact_named_tools("... ---", flat_lookup, 5) == set()

    def test_exact_name_matching_ignores_fragments_of_longer_identifiers(self):
        from nextdns_mcp.tool_search_rank import exact_named_tools

        flat_lookup = {
            "clearlogs": "clearLogs",
            "deleterewrite": "deleteRewrite",
            "getanalyticsips": "getAnalyticsIPs",
        }
        # A name spelled only as a prefix or suffix inside one longer camelCase
        # identifier is not spelled at all: the boundary falls inside the word,
        # so the fragment must not earn the exact-name exemption.
        assert exact_named_tools("clearLogsBackup", flat_lookup, 5) == set()
        assert exact_named_tools("previewClearLogs", flat_lookup, 5) == set()
        assert exact_named_tools("deleteRewriteBackup", flat_lookup, 5) == set()
        assert exact_named_tools("getAnalyticsIPsBackup", flat_lookup, 5) == set()
        assert exact_named_tools("call deleteRewriteBackup now", flat_lookup, 5) == set()
        assert exact_named_tools("preview clearLogs", flat_lookup, 5) == {"clearLogs"}
        assert exact_named_tools("clearLogs backup", flat_lookup, 5) == {"clearLogs"}
        assert exact_named_tools("delete rewrite backup", flat_lookup, 5) == {"deleteRewrite"}

    @pytest.mark.asyncio
    async def test_embedded_names_get_ordinary_ranked_treatment(self, monkeypatch):
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        query = " ".join(f"{name}Backup" for name in SEVEN_NAMED_TOOLS)
        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": query}, raise_on_error=False)

        names = [tool.get("name") for tool in found.data]
        assert len(names) <= ts.CATALOG_MAX_RESULTS
        answer_bytes = len(json.dumps(found.data, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        assert answer_bytes <= ts.SEARCH_ANSWER_MAX_BYTES

    def test_exact_named_entries_keep_only_the_remaining_ranked_byte_budget(self):
        from nextdns_mcp.tool_search_answer import _fit_with_exact_names

        entries = [
            ({"name": "named_a"}, 6000),
            ({"name": "other_huge"}, 1500),
            ({"name": "named_b"}, 6000),
            ({"name": "other_small"}, 500),
        ]
        both = frozenset({"named_a", "named_b"})

        over_ranked = _fit_with_exact_names(entries, budget=8000, ceiling=131072, exact_names=both)
        assert [entry["name"] for entry in over_ranked] == ["named_a", "named_b"]

        partial = _fit_with_exact_names(entries, budget=8000, ceiling=131072, exact_names=frozenset({"named_a"}))
        assert [entry["name"] for entry in partial] == ["named_a", "other_huge"]

        capped = _fit_with_exact_names(entries, budget=20000, ceiling=12501, exact_names=both)
        assert [entry["name"] for entry in capped] == ["named_a", "named_b"]

        ceiling_skips = _fit_with_exact_names(entries, budget=8000, ceiling=6500, exact_names=both)
        assert [entry["name"] for entry in ceiling_skips] == ["named_a"]

        unnamed = _fit_with_exact_names(entries, budget=8000, ceiling=131072, exact_names=frozenset({"missing"}))
        assert [entry["name"] for entry in unnamed] == ["named_a", "other_huge"]

    def test_the_comma_between_exact_and_tail_entries_counts_against_the_budget(self):
        from nextdns_mcp.tool_search_answer import _fit_with_exact_names

        exact = frozenset({"named_a"})
        exact_fit = [({"name": "named_a"}, 6500), ({"name": "other_exact"}, 1499)]
        kept = _fit_with_exact_names(exact_fit, budget=8000, ceiling=131072, exact_names=exact)
        assert [entry["name"] for entry in kept] == ["named_a", "other_exact"]

        one_over = [({"name": "named_a"}, 6500), ({"name": "other_over"}, 1500)]
        kept_over = _fit_with_exact_names(one_over, budget=8000, ceiling=131072, exact_names=exact)
        assert [entry["name"] for entry in kept_over] == ["named_a"]

    @pytest.mark.asyncio
    async def test_exact_name_context_resets_after_render(self):
        from fastmcp.tools.base import Tool

        transform = ts.FallbackBM25SearchTransform(endpoints={})
        tools = [
            Tool.from_function(lambda: None, name="dohLookup"),
            Tool.from_function(lambda: None, name="listProfiles"),
        ]
        # Publish happens inside the answer scope, which is how the server
        # reaches the search; a bare ``_search()`` leaves the context alone.
        async with ts.fallback_answer_scope():
            ranked = await transform._search(tools, "dohLookup")
            assert ts.exact_named_answer.get() == frozenset({"dohLookup"})
            await transform._render_results(ranked)
        assert ts.exact_named_answer.get() == frozenset()


class TestWarmRankReusesTheCatalogsLeadingWords:
    """A warm search must not recompute the catalog's per-name leading words.

    ``_rank_by_name_overlap`` derived every name's leading word and the
    catalog's generic verbs on each call; measured at intake, a second
    'add to denylist' search against the 81-tool catalog ran 162 regex
    splits the word memo already held. The transform now hands its memoized
    ``catalog.leading`` and ``catalog.generic_verbs`` down, so the warm rank
    derives nothing and the answer comes out unchanged.
    """

    @pytest.mark.asyncio
    async def test_a_second_search_derives_no_leading_words(self, monkeypatch):
        from fastmcp import Client

        import nextdns_mcp.tool_search_rank as rank

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            first = await client.call_tool("search_tools", {"query": "add to denylist"}, raise_on_error=False)

            calls = 0
            original = rank._leading_word

            def counting(name):
                nonlocal calls
                calls += 1
                return original(name)

            monkeypatch.setattr(rank, "_leading_word", counting)
            second = await client.call_tool("search_tools", {"query": "add to denylist"}, raise_on_error=False)

        assert calls == 0
        assert [t.get("name") for t in second.data] == [t.get("name") for t in first.data]
        assert second.data[0].get("name") == "addToDenylist"


class TestMorphologicalQueryExpansion:
    """Lexical search has to bridge plurals: live gemma 12b queries failed on them.

    'parental categories' never surfaced updateParentalControlCategoryEntry and
    'update profile privacy_natives' never surfaced replacePrivacyNatives, so
    the model bulk-replaced through the only write tool the search had shown.
    """

    def test_variant_words_adds_catalog_partners(self):
        from nextdns_mcp.tool_search_rank import variant_words

        vocabulary = {"category", "categories", "native", "natives"}
        assert variant_words("categories natives", vocabulary) == {"category", "native"}

    def test_variant_words_ignores_partners_the_catalog_never_wrote(self):
        from nextdns_mcp.tool_search_rank import variant_words

        assert variant_words("categories aa", {"categories"}) == set()

    def test_variant_words_adds_plural_of_a_singular_word(self):
        from nextdns_mcp.tool_search_rank import variant_words

        assert variant_words("category entry", {"categories", "entries"}) == {"categories", "entries"}

    def test_variant_words_skips_words_that_name_every_tool(self):
        from nextdns_mcp.tool_search_rank import variant_words

        vocabulary = {"profile", "profiles", "category", "categories"}
        assert variant_words("delete profile categories", vocabulary, exclude={"profile"}) == {"category"}

    def test_bm25_concatenates_variants_into_the_query(self):
        from nextdns_mcp.tool_search import FallbackBM25SearchTransform

        assert (
            FallbackBM25SearchTransform(endpoints={})._augment_query("parental categories", {"category"})
            == "parental categories category"
        )

    def test_augmentation_without_variants_leaves_the_query_alone(self):
        from nextdns_mcp.tool_search import FallbackBM25SearchTransform

        assert FallbackBM25SearchTransform(endpoints={})._augment_query("natives", set()) == "natives"

    @pytest.mark.asyncio
    async def test_a_plural_noun_query_reaches_the_singular_named_tool(self, monkeypatch):
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": "parental categories"}, raise_on_error=False)
        assert "updateParentalControlCategoryEntry" in [tool.get("name") for tool in found.data]

    @pytest.mark.asyncio
    async def test_a_plural_query_reaches_the_bulk_replace_tool(self, monkeypatch):
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            found = await client.call_tool(
                "search_tools", {"query": "update profile privacy_natives"}, raise_on_error=False
            )
        assert "replacePrivacyNatives" in [tool.get("name") for tool in found.data]


class TestPublishedDescriptions:
    """What a caller sees after search_tools is the tool's `description` field."""

    @pytest.mark.asyncio
    async def test_the_whole_docstring_is_published_not_just_its_first_section(self, monkeypatch):
        """FastMCP publishes only the first text section, splitting at the first
        `Header:` line, so a hand-written tool has to hand over its whole docstring
        itself. For `plotAnalytics` the part that used to be cut is the accepted
        interval range and the worked example - exactly what a caller needs to make
        a call that is not rejected."""
        import inspect

        from fastmcp import Client

        from nextdns_mcp.tools.plots import plotAnalytics

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        async with Client(build_mcp_server()) as client:
            described = {t.name: (t.description or "") for t in await client.list_tools()}
        published = " ".join(described["plotAnalytics"].split())
        docstring = " ".join((inspect.getdoc(plotAnalytics) or "").split())
        assert published == docstring
        assert "interval`` must be between 60 and 86400 seconds" in published
        assert "Examples:" in published

    @pytest.mark.asyncio
    async def test_the_discovered_tool_carries_the_contract_that_decides_the_call(self, monkeypatch):
        """Under disclosure the search answer is where the contract is read, so it
        has to carry the endpoint the name executes and the full input schema, which
        is never cut. Long prose is what gets bounded."""
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": "denylist entry"}, raise_on_error=False)
        result = next(tool for tool in found.data if tool.get("name") == "updateDenylistEntry")
        description = " ".join((result.get("description") or "").split())
        for marker in ("denylist", "entry_id", "NextDNS API: PATCH"):
            assert marker in description
        schema = result.get("inputSchema") or {}
        assert sorted(schema.get("properties", {})) == ["active", "entry_id", "profile_id"]
        assert schema.get("required") == ["profile_id", "entry_id"]

    @pytest.mark.asyncio
    async def test_a_search_answer_stays_small_enough_to_be_worth_reading(self, monkeypatch):
        """Measured live: with the full descriptions and four results the answer
        was 10-18 KB for a one-line task, and the run stalled 27 times in 29
        steps. The payload is part of the contract, not an implementation detail.
        The count is CATALOG_MAX_RESULTS (six: a noun-only query must be able to
        show a whole operation family); the byte budget is what actually bounds
        the payload, and the compactor enforces it regardless of the count.
        """
        import json

        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            for query in ("add entry to allowlist", "analytics top domains", "query logs last hour"):
                found = await client.call_tool("search_tools", {"query": query}, raise_on_error=False)
                assert len(json.dumps(found.data)) < 8500, query
                assert len(found.data) <= ts.CATALOG_MAX_RESULTS, query

    def test_a_description_with_no_line_break_is_still_cut_at_the_budget(self):
        """Cutting at a line boundary is a preference, not a licence to overflow.

        A description that is one long line has no boundary to cut at, and the
        budget exists because the answer's size is what cost the run its steps;
        the fallback is a hard cut at the limit.
        """
        from fastmcp.tools.base import Tool

        from nextdns_mcp.tool_search import SEARCH_DESCRIPTION_CHARS

        one_line = "parameter details. " * 300
        assert len(one_line) > SEARCH_DESCRIPTION_CHARS
        tool = Tool.from_function(lambda: None, name="wideTool", description=one_line)

        [result] = compact_search_results([tool])
        assert result["description"].endswith("[description truncated]")
        assert len(result["description"]) <= SEARCH_DESCRIPTION_CHARS + len("\n[description truncated]")
        assert result["description"].startswith("parameter details.")

    def test_an_unresolvable_name_against_an_empty_catalog_answers_nothing(self):
        """No catalog, no suggestion — and no crash on the ranking's own bookkeeping."""
        assert search_shape._closest_tools("addToDenylist", []) == []


class TestSearchPathGuards:
    """The small refusals on the search path, where an empty input has an answer.

    Each of these is the case where there is nothing to rank: a query with no words,
    a name with no words, a catalog with fewer than two tools, a middleware with no
    transform to read the catalog from. An empty answer is correct; guessing is not.
    """

    def test_a_query_with_no_words_leaves_the_order_as_it_was(self):
        from fastmcp.tools.base import Tool

        from nextdns_mcp.tool_search_rank import rank_by_name_overlap

        tools = [
            Tool.from_function(lambda: None, name="getDenylist"),
            Tool.from_function(lambda: None, name="addToDenylist"),
        ]
        assert [tool.name for tool in rank_by_name_overlap(tools, "")] == ["getDenylist", "addToDenylist"]
        assert [tool.name for tool in rank_by_name_overlap(tools, "   ")] == ["getDenylist", "addToDenylist"]

    def test_a_name_with_no_words_has_no_leading_word(self):
        """The verb is the first word; a name that has none has nothing to score."""
        from nextdns_mcp.tool_search_rank import _leading_word

        assert _leading_word("") == ""
        assert _leading_word("---") == ""
        assert _leading_word("_addToDenylist") == "add"

    def test_a_one_tool_catalog_has_no_scope_words(self):
        """Nothing is shared by half a catalog of one, so nothing is discounted.

        With a single tool there is no "which tool does this word mean" to answer,
        and discounting its words would leave the query with no signal at all.
        """
        from fastmcp.tools.base import Tool

        from nextdns_mcp.tool_search_rank import _scope_words

        assert _scope_words([]) == set()
        assert _scope_words([Tool.from_function(lambda: None, name="getDenylist")]) == set()

    async def test_the_shape_middleware_without_a_transform_reads_no_catalog(self):
        """`call_tool` shaping needs the live catalog to know a name's arguments.

        With no transform — or a context that carries no FastMCP context — there is
        nothing to read, and the call must go through unshaped rather than fail on
        the way to reading it.
        """
        from types import SimpleNamespace

        from nextdns_mcp.tool_search import CallToolShapeMiddleware

        assert await CallToolShapeMiddleware(None)._catalog(SimpleNamespace()) == ()
        transform = SimpleNamespace(get_tool_catalog=lambda context: (_ for _ in ()).throw(RuntimeError("no ctx")))
        assert await CallToolShapeMiddleware(transform)._catalog(SimpleNamespace(fastmcp_context=None)) == ()


class TestSyntheticToolDescriptions:
    """Under disclosure the two synthetic tools are the only always-visible text."""

    @pytest.mark.asyncio
    async def test_they_describe_the_discovery_mechanism(self, monkeypatch):
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            described = {t.name: (t.description or "") for t in await client.list_tools()}
        search = " ".join(described["search_tools"].split()).casefold()
        assert "did not return" in search
        assert "exact name" in described["call_tool"].casefold()

    @pytest.mark.asyncio
    async def test_they_state_the_shape_of_the_answer_and_the_name_it_wants(self, monkeypatch):
        """The most common way a call never reaches a tool is a shape mistake.

        Observed live: `call_tool(name=<the whole search result array>)`. The
        descriptions have to say what search_tools returns and which part of it
        `name` takes, because nothing else in the disclosure flow does. The
        array is also resolved now (see TestSearchAnswerAsName), so the
        description states that as what the server does rather than warning
        against a mistake callers kept making anyway.
        """
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            described = {t.name: (t.description or "") for t in await client.list_tools()}
        search = " ".join(described["search_tools"].split()).casefold()
        call = " ".join(described["call_tool"].split()).casefold()
        assert "array" in search
        assert "one search result's `name` field" in call
        assert "highest-ranked tool in it" in call

    @pytest.mark.asyncio
    async def test_they_instruct_no_behaviour_and_name_no_client_or_real_tool(self, monkeypatch):
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        async with Client(build_mcp_server()) as client:
            described = {t.name: (t.description or "") for t in await client.list_tools()}
        blob = " ".join(described.values()).casefold()
        for marker in (
            "opencode",
            "claude",
            "code mode",
            "listprofiles",
            "getdenylist",
            "never guess",
            "instead of repeating",
        ):
            assert marker not in blob, f"synthetic tool description mentions {marker!r}"


class TestToolSearchServerWiring:
    """Tests for the transform wiring on the built MCP server."""

    @pytest.mark.asyncio
    async def test_default_is_bm25_disclosure(self, monkeypatch):
        """An unset flag gives bm25, the mode every live validation ran under."""
        monkeypatch.delenv("NEXTDNS_TOOL_SEARCH", raising=False)
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        server = build_mcp_server()
        names = {t.name for t in await server.list_tools()}
        assert names == {"search_tools", "call_tool"}

    @pytest.mark.asyncio
    async def test_off_lists_full_catalog(self, monkeypatch):
        """The explicit opt-out advertises the whole generated catalog."""
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        server = build_mcp_server()
        names = {t.name for t in await server.list_tools()}
        assert names == set(published_tool_names())
        assert {"listProfiles", "addToDenylist", "plotAnalytics", "dohLookup"} <= names
        assert "search_tools" not in names
        assert "call_tool" not in names

    @pytest.mark.asyncio
    async def test_enabled_mode_replaces_catalog(self, monkeypatch):
        """With bm25 only the synthetic discovery pair is listed."""
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        server = build_mcp_server()
        names = {t.name for t in await server.list_tools()}
        assert names == {"search_tools", "call_tool"}

    @pytest.mark.asyncio
    async def test_hidden_tools_remain_discoverable_and_callable(self, monkeypatch):
        """The transform controls discovery, not access: search finds the real
        tools and the call_tool proxy reaches them."""
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        server = build_mcp_server()
        async with Client(server) as client:
            found = await client.call_tool("search_tools", {"query": "addToDenylist"}, raise_on_error=False)
            assert any(t.get("name") == "addToDenylist" for t in found.data)

            tool = await server.get_tool("addToDenylist")
            assert tool is not None

    @pytest.mark.asyncio
    async def test_the_answer_on_the_wire_is_never_the_cached_payload(self, monkeypatch):
        """A warm render hands out its cached payloads, so the wire must not.

        FastMCP copies the answer on its way to the client, which is what keeps a
        caller that edits the answer it holds from poisoning every later answer
        for that tool. A FastMCP bump that passed our own objects through to the
        caller fails here instead of corrupting the cache silently.
        """
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        server = build_mcp_server()
        transform = next(t for t in server._transforms if isinstance(t, ts.FallbackBM25SearchTransform))
        async with Client(server) as client:
            first = await client.call_tool("search_tools", {"query": "addToDenylist"}, raise_on_error=False)
            names = [t["name"] for t in first.data]
            cached = {id(v[2]) for v in transform._compacted_cache.values()}
            assert names and not any(id(t) in cached for t in first.data)
            for entry in first.data:
                entry["name"] = "mutated-through-the-answer"
                entry["inputSchema"] = {}
            second = await client.call_tool("search_tools", {"query": "addToDenylist"}, raise_on_error=False)
        assert [t["name"] for t in second.data] == names


class TestSearchFallback:
    """Empty-result fallback: guessed-name queries still surface the catalog."""

    @pytest.mark.asyncio
    async def test_unmatchable_query_falls_back_to_a_usable_catalog(self, monkeypatch):
        """A guessed tool name sharing no tokens with any tool must not return empty.

        This is the small model's dominant failure: it searches for a name it
        invented (e.g. 'updateProfileZzz'), gets nothing, then calls that invented
        name and fails. The fallback answers with real tools instead of an empty
        list, and keeps the answer bounded so it stays readable.
        """
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        server = build_mcp_server()
        async with Client(server) as client:
            found = await client.call_tool("search_tools", {"query": "updateProfileZzz"}, raise_on_error=False)
            names = [t.get("name") for t in found.data]

        assert names, "an unmatchable query returned nothing"
        assert set(names) <= set(published_tool_names())
        assert set(names) & set(spec_tool_names())
        assert set(names) == set(published_tool_names()), "the fallback dropped catalog entries"
        answer_bytes = len(json.dumps(found.data, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        assert answer_bytes <= ts.SEARCH_FALLBACK_MAX_BYTES
        assert answer_bytes > ts.SEARCH_ANSWER_MAX_BYTES, "the whole catalog cannot fit the ranked 8 KB budget"

    def test_build_transform_types(self):
        from fastmcp.server.transforms.search import BM25SearchTransform

        from nextdns_mcp.tool_search import FallbackBM25SearchTransform, build_search_transform

        assert isinstance(build_search_transform("bm25", endpoints={}), FallbackBM25SearchTransform)
        assert isinstance(build_search_transform("bm25", endpoints={}), BM25SearchTransform)
        assert FallbackBM25SearchTransform.__mro__[1] is BM25SearchTransform
        assert build_search_transform("off", endpoints={}) is None

    def test_an_unimplemented_mode_raises_rather_than_silencing_disclosure(self):
        """A mode the factory has not implemented must fail, not mean 'off' (PRIN-9).

        config.TOOL_SEARCH_MODES and this factory are two lists; returning None
        for anything unknown meant a mode added to config would silently turn
        discovery off. The raise is the seam where they cannot drift quietly.
        """
        with pytest.raises(ValueError, match="tool-search"):
            ts.build_search_transform("regex", endpoints={})


class TestSearchAnswerAsName:
    """`name: result.result` is what the disclosure flow actually produces.

    Live runs, repeatedly: the caller pipes the search answer straight into
    call_tool's `name`. FastMCP refuses it against that parameter's own
    `name: str`, so the step ends with no tool call anywhere - the single most
    common way a call never reaches a tool.
    """

    @pytest.fixture(autouse=True)
    def _server_env(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")

    async def test_the_whole_answer_resolves_to_its_top_ranked_tool(self):
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": "list profiles"}, raise_on_error=False)
            assert found.data[0]["name"] == "listProfiles"
            result = await client.call_tool("call_tool", {"name": found.data, "arguments": {}}, raise_on_error=False)
        assert "/profiles" in json.dumps(getattr(result, "structured_content", None) or {})

    async def test_one_result_object_resolves_to_its_name(self):
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": "list profiles"}, raise_on_error=False)
            result = await client.call_tool("call_tool", {"name": found.data[0], "arguments": {}}, raise_on_error=False)
        assert "/profiles" in json.dumps(getattr(result, "structured_content", None) or {})

    async def test_a_name_that_says_nothing_still_fails_the_schema(self):
        """Tolerance has a limit: nothing to read means the original rejection."""
        from fastmcp import Client

        assert search_shape._name_from_search_answer(42) == ""
        assert search_shape._name_from_search_answer([{"id": 1}]) == ""
        async with Client(build_mcp_server()) as client:
            with pytest.raises(Exception, match="Input should be"):
                await client.call_tool("call_tool", {"name": 42, "arguments": {}})

    async def test_a_plain_name_is_left_exactly_as_sent(self):
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            result = await client.call_tool(
                "call_tool", {"name": "listProfiles", "arguments": {}}, raise_on_error=False
            )
        assert "/profiles" in json.dumps(getattr(result, "structured_content", None) or {})


class TestANestedSearchAnswerIsRefusedNotResolved:
    """A list inside a search answer is not another answer the server will read.

    The answer this server renders is a flat list of tool objects, so the name
    a call uses is read one level: a caller-built nest cannot walk off the
    recursion limit, and no name buried under a wrap becomes the name the call
    runs. What the write gate counts is the whole answer, nests included, so
    wrapping siblings in a list cannot cut a write down to one candidate.
    """

    @staticmethod
    def _nested(depth: int) -> list:
        value: list = [[]]
        for _ in range(depth):
            value = [value]
        return value

    def test_a_deep_nest_reads_as_no_name_at_all(self):
        assert search_shape._name_from_search_answer(self._nested(500)) == ""
        assert search_shape._named_entries(self._nested(500)) == []
        assert search_shape._answer_candidates(self._nested(500)) == []

    def test_a_double_wrapped_answer_resolves_to_no_name(self):
        answer = [[{"name": "deleteProfile"}, {"name": "getProfile"}]]
        assert search_shape._named_entries(answer) == []
        assert search_shape._name_from_search_answer(answer) == ""

    def test_the_write_gate_counts_every_name_the_answer_carries(self):
        double_wrapped = [[{"name": "deleteProfile"}, {"name": "getProfile"}]]
        mixed = [{"name": "deleteProfile"}, [{"name": "getProfile"}]]
        assert search_shape._answer_candidates(double_wrapped) == ["deleteProfile", "getProfile"]
        assert search_shape._answer_candidates(mixed) == ["deleteProfile", "getProfile"]

    def test_a_nested_entry_is_not_a_name_beside_a_flat_one(self):
        answer = [[{"name": "deleteProfile"}], {"name": "listProfiles"}, "getProfile"]
        assert search_shape._named_entries(answer) == ["listProfiles", "getProfile"]

    def test_the_flat_readings_still_resolve(self):
        assert (
            search_shape._name_from_search_answer([{"name": "listProfiles"}, {"name": "getProfile"}]) == "listProfiles"
        )
        assert search_shape._name_from_search_answer(["listProfiles"]) == "listProfiles"
        assert search_shape._name_from_search_answer({"name": " getProfile "}) == "getProfile"

    @pytest.fixture(autouse=True)
    def _server_env(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")

    async def test_a_deep_nest_fails_the_schema_instead_of_crashing_the_call(self):
        """The middleware reads nothing, so the schema rejection fires unchanged."""
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            with pytest.raises(Exception) as raised:
                await client.call_tool("call_tool", {"name": self._nested(500), "arguments": {}})
        assert not isinstance(raised.value, RecursionError), raised.value
        assert "depth" in str(raised.value)


class TestMistypedToolName:
    """A name typed from memory, not copied from a search result.

    Live, from one plots step: `call_tool(name: 'analytics/plot')`, then
    `Unknown tool: 'analytics/plot'` - and under disclosure the caller cannot
    see the names that do exist, so the dead end is total.
    """

    def test_separators_and_case_are_not_part_of_a_name(self):
        names = ["getDenylist", "listRewrites", "plotAnalytics"]
        assert search_shape._match_tool_name("get_denylist", names) == "getDenylist"
        assert search_shape._match_tool_name("getdenylist", names) == "getDenylist"

    def test_the_same_words_in_another_order_are_the_same_tool(self):
        names = ["listProfiles", "getAnalyticsDomains", "plotAnalytics"]
        assert search_shape._match_tool_name("analytics/plot", names) == "plotAnalytics"

    def test_an_ambiguous_or_unmatched_name_is_left_alone(self):
        assert search_shape._match_tool_name("get", ["getDenylist", "getLogs"]) == ""
        assert search_shape._match_tool_name("totallyDifferent", ["getDenylist"]) == ""
        assert search_shape._match_tool_name("getDenylist", ["getDenylist"]) == ""

    @pytest.fixture(autouse=True)
    def _server_env(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")

    async def test_a_normalised_name_reaches_the_tool(self):
        """`get_denylist` is the same call as `getDenylist`, so it runs."""
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            result = await client.call_tool(
                "call_tool", {"name": "get_denylist", "arguments": {"profile_id": "abc123"}}, raise_on_error=False
            )
        content = json.dumps(getattr(result, "structured_content", None) or {})
        assert "/profiles/abc123/denylist" in content, content

    async def test_a_name_that_means_nothing_says_where_names_come_from(self):
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            with pytest.raises(Exception, match="is not a tool of this server") as raised:
                await client.call_tool("call_tool", {"name": "analytics", "arguments": {}})
        assert "search_tools" in str(raised.value)


class TestParametersSentBesideTheName:
    """`call_tool({name, profile_id})` - the parameter, sent beside the wrapper.

    Live, 16 times in one run, all on the profile delete step: the caller named
    the tool and gave its parameters beside `name` instead of inside
    `arguments`. The filter that drops unknown fields dropped them, and the
    server answered about a required argument the call had just supplied.
    """

    @pytest.fixture(autouse=True)
    def _server_env(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")

    async def test_the_parameters_reach_the_tool_they_belong_to(self):
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            result = await client.call_tool(
                "call_tool", {"name": "getDenylist", "profile_id": "abc123"}, raise_on_error=False
            )
        content = json.dumps(getattr(result, "structured_content", None) or {})
        assert "/profiles/abc123/denylist" in content, content

    async def test_what_is_inside_arguments_stays_wins(self):
        """Lifting fills a gap; it never overwrites what was sent correctly."""
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            result = await client.call_tool(
                "call_tool",
                {"name": "getDenylist", "profile_id": "zzz999", "arguments": {"profile_id": "abc123"}},
                raise_on_error=False,
            )
        content = json.dumps(getattr(result, "structured_content", None) or {})
        assert "/profiles/abc123/denylist" in content, content
        assert "zzz999" not in content, content

    async def test_a_key_the_named_tool_does_not_declare_is_still_reported_as_ignored(self):
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            result = await client.call_tool(
                "call_tool", {"name": "getDenylist", "profile_id": "abc123", "totally_made_up": 1}, raise_on_error=False
            )
        assert "totally_made_up" in json.dumps(getattr(result, "structured_content", None) or {})


class TestFallbackAnswerScope:
    """The fallback flag is scoped to search-and-render, never stamped False or left set."""

    @staticmethod
    def _catalog():
        from fastmcp.tools.base import Tool

        return [
            Tool.from_function(lambda: None, name="listProfiles", description="List the profiles on the account."),
            Tool.from_function(lambda: None, name="getProfile", description="Read one profile by id."),
        ]

    @pytest.mark.asyncio
    async def test_a_fallback_answer_restores_the_mode_it_found(self):
        transform = ts.FallbackBM25SearchTransform(endpoints={})
        tools = self._catalog()

        async with search_answer.fallback_answer_scope():
            ranked = await transform._search(tools, "qxqv zzxj unmatchable words")
            assert ts.fallback_answer.get() is True, "the fallback budget must be visible to the render"
            await transform._render_results(ranked)
        assert ts.fallback_answer.get() is False, "leaving the scope must restore the prior mode"

    @pytest.mark.asyncio
    async def test_an_unrendered_search_yields_to_the_next_one(self):
        transform = ts.FallbackBM25SearchTransform(endpoints={})
        tools = self._catalog()

        async with search_answer.fallback_answer_scope():
            await transform._search(tools, "qxqv zzxj unmatchable words")
            ranked = await transform._search(tools, "profile")
            assert ts.fallback_answer.get() is False, "a second search must not inherit the first's mode"
            await transform._render_results(ranked)
        assert ts.fallback_answer.get() is False

    @pytest.mark.asyncio
    async def test_a_preexisting_mode_survives_the_search_and_render(self):
        transform = ts.FallbackBM25SearchTransform(endpoints={})
        tools = self._catalog()
        token = ts.fallback_answer.set(True)
        try:
            async with search_answer.fallback_answer_scope():
                ranked = await transform._search(tools, "profile")
                await transform._render_results(ranked)
            assert ts.fallback_answer.get() is True, "reset must restore the caller's value, not stamp False"
        finally:
            ts.fallback_answer.reset(token)

    @pytest.mark.asyncio
    async def test_a_failed_render_still_restores_the_mode(self, monkeypatch):
        from unittest.mock import Mock

        transform = ts.FallbackBM25SearchTransform(endpoints={})
        monkeypatch.setattr(ts, "budget_results", Mock(side_effect=RuntimeError("render failed")))

        async with search_answer.fallback_answer_scope():
            ranked = await transform._search(self._catalog(), "qxqv zzxj unmatchable words")
            with pytest.raises(RuntimeError, match="render failed"):
                await transform._render_results(ranked)
        assert ts.fallback_answer.get() is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_async", [False, True])
    async def test_a_caller_supplied_serializer_is_used(self, is_async):
        """The base render path invokes the supplied serializer instead of our own."""
        from fastmcp import Client, FastMCP

        seen: list[bool] = []

        def serializer(tools):
            seen.append(ts.fallback_answer.get())
            return [{"name": "custom", "count": len(tools)}]

        async def async_serializer(tools):
            return serializer(tools)

        server = FastMCP("serializer-test")
        for tool in self._catalog():
            server.add_tool(tool)
        server.add_transform(
            ts.FallbackBM25SearchTransform(
                search_result_serializer=async_serializer if is_async else serializer,
                endpoints={},
            )
        )

        async with Client(server) as client:
            result = await client.call_tool("search_tools", {"query": "qxqv zzxj unmatchable words"})

        assert result.data == [{"name": "custom", "count": 2}]
        assert seen == [True], "the fallback flag must stay visible to a supplied serializer"
        assert ts.fallback_answer.get() is False, "the flag must not leak past a supplied serializer"

    @pytest.mark.asyncio
    async def test_a_supplied_serializer_failure_restores_the_fallback_mode(self):
        """A serializer that raises must not leave the task's fallback flag set."""
        from fastmcp import Client, FastMCP

        seen: list[bool] = []

        def exploding_serializer(tools):
            seen.append(ts.fallback_answer.get())
            raise RuntimeError("supplied serializer failed")

        server = FastMCP("failing-serializer-test")
        for tool in self._catalog():
            server.add_tool(tool)
        server.add_transform(
            ts.FallbackBM25SearchTransform(search_result_serializer=exploding_serializer, endpoints={})
        )

        async with Client(server) as client:
            failed = await client.call_tool(
                "search_tools", {"query": "qxqv zzxj unmatchable words"}, raise_on_error=False
            )
            assert failed.is_error
            assert seen == [True]
            assert ts.fallback_answer.get() is False

            await client.call_tool("search_tools", {"query": "profile"}, raise_on_error=False)
            assert seen == [True, False], "a ranked search after the failure must start from the prior mode"
            assert ts.fallback_answer.get() is False

    @pytest.mark.asyncio
    async def test_a_falsy_but_callable_serializer_still_renders(self):
        """A callable that reports itself falsy survives registration and answers the call.

        FastMCP's own constructor registers the serializer with `or`, so the
        assertion is on what `search_tools` returns, not on what was forwarded.
        """
        from fastmcp import Client, FastMCP
        from fastmcp.tools.base import Tool

        class FalsySerializer:
            def __bool__(self) -> bool:
                return False

            def __call__(self, tools: Sequence[Tool]) -> list[dict[str, Any]]:
                return [{"name": "falsy_supplied", "count": len(tools)}]

        server = FastMCP("falsy-serializer-test")
        for tool in self._catalog():
            server.add_tool(tool)
        server.add_transform(ts.FallbackBM25SearchTransform(search_result_serializer=FalsySerializer(), endpoints={}))

        async with Client(server) as client:
            result = await client.call_tool("search_tools", {"query": "qxqv zzxj unmatchable words"})
        assert result.data == [{"name": "falsy_supplied", "count": 2}]

    @pytest.mark.asyncio
    async def test_a_supplied_serializer_scope_restores_the_exact_named_context(self):
        """A supplied serializer that bypasses `_serialize_results` must not leak exact names.

        The base renderer never reaches `_serialize_results`'s finally, so the
        scope has to restore the exact-name context on exit like the fallback
        flag. Asserted in the search's own task: a mounted `Client` call runs
        the tool body in a different one and would never observe the leak.
        """
        transform = ts.FallbackBM25SearchTransform(search_result_serializer=lambda tools: [], endpoints={})
        tools = self._catalog()

        assert ts.exact_named_answer.get() == frozenset()
        async with search_answer.fallback_answer_scope():
            ranked = await transform._search(tools, "getProfile")
            assert ts.exact_named_answer.get() == frozenset({"getProfile"}), "the search must publish exact names"
            await transform._render_results(ranked)
            assert ts.exact_named_answer.get() == frozenset({"getProfile"}), "the supplied serializer cannot clear them"
        assert ts.exact_named_answer.get() == frozenset(), "leaving the scope must restore the exact-name context"

    @pytest.mark.asyncio
    async def test_a_raising_supplied_serializer_scope_erases_the_exact_named_context(self):
        """A supplied serializer that raises must also leave no exact names behind."""

        def exploding_serializer(tools):
            raise RuntimeError("supplied serializer failed")

        transform = ts.FallbackBM25SearchTransform(search_result_serializer=exploding_serializer, endpoints={})
        tools = self._catalog()

        async with search_answer.fallback_answer_scope():
            ranked = await transform._search(tools, "getProfile")
            with pytest.raises(RuntimeError, match="supplied serializer failed"):
                await transform._render_results(ranked)
        assert ts.exact_named_answer.get() == frozenset()
        assert ts.fallback_answer.get() is False

    @pytest.mark.asyncio
    async def test_a_standalone_search_publishes_no_answer_state(self):
        """A search outside the scope leaves both answer contexts untouched.

        Exact names are published for the render, so a search that never
        renders must not publish them either - the same contract as the mode.
        """
        transform = ts.FallbackBM25SearchTransform(endpoints={})
        await transform._search(self._catalog(), "getProfile")

        assert ts.exact_named_answer.get() == frozenset()
        assert ts.fallback_answer.get() is False

    @pytest.mark.asyncio
    async def test_a_standalone_search_does_not_break_the_next_server_search(self):
        """A bare search must not poison a later server search in the same process.

        The search runs in the test's context and the tool body in a child task;
        state the search leaves behind is inherited by that task, and a reset
        token from the parent context fails there.
        """
        from fastmcp import Client, FastMCP

        transform = ts.FallbackBM25SearchTransform(endpoints={})
        await transform._search(self._catalog(), "getProfile")

        server = FastMCP("inherit-after-search-test")
        server.add_transform(transform)
        for tool in self._catalog():
            server.add_tool(tool)

        async with Client(server) as client:
            failed = await client.call_tool("search_tools", {"query": "getProfile"}, raise_on_error=False)
            assert not failed.is_error, failed
            assert ts.exact_named_answer.get() == frozenset()

    @pytest.mark.asyncio
    async def test_a_standalone_search_leaves_the_task_mode_alone(self):
        """A direct `_search` that never renders must not publish the fallback budget."""
        transform = ts.FallbackBM25SearchTransform(endpoints={})
        tools = self._catalog()

        assert ts.fallback_answer.get() is False
        await transform._search(tools, "qxqv zzxj unmatchable words")
        assert ts.fallback_answer.get() is False, "a standalone fallback search must not publish its mode"

        token = ts.fallback_answer.set(True)
        try:
            await transform._search(tools, "profile")
            assert ts.fallback_answer.get() is True, "a standalone search must not stamp the mode False"
        finally:
            ts.fallback_answer.reset(token)

    def test_a_search_tool_without_a_writable_fn_fails_loudly(self, monkeypatch):
        """A FastMCP bump that changes `FunctionTool.fn` must raise, not silently drop the scope."""
        from fastmcp.server.transforms.search import BM25SearchTransform
        from fastmcp.tools.base import Tool

        from nextdns_mcp.config import ConfigurationError

        plain_tool = Tool.model_construct(name="search_tools")
        monkeypatch.setattr(BM25SearchTransform, "_make_search_tool", lambda self: plain_tool)
        transform = ts.FallbackBM25SearchTransform(endpoints={})
        with pytest.raises(ConfigurationError, match="search_tools"):
            transform._make_search_tool()

    def test_a_search_tool_with_a_frozen_fn_fails_loudly(self, monkeypatch):
        """A frozen `fn` must raise ConfigurationError too, not the raw assignment error."""
        from fastmcp.tools.function_tool import FunctionTool

        from nextdns_mcp.config import ConfigurationError

        real_setattr = FunctionTool.__setattr__

        def freezing_setattr(instance: FunctionTool, name: str, value: Any) -> None:
            if name == "fn":
                raise ValueError("model is frozen")
            real_setattr(instance, name, value)

        monkeypatch.setattr(FunctionTool, "__setattr__", freezing_setattr)
        transform = ts.FallbackBM25SearchTransform(endpoints={})
        with pytest.raises(ConfigurationError, match="search_tools"):
            transform._make_search_tool()


class TestAcronymPluralWords:
    """A plural acronym in a tool name keeps the word the caller actually types.

    `getAnalyticsIPsSeries` is the tool for the metric 'ips', but the camel
    splitter has to choose between "IP"+"s" and "I"+"Ps" and picks the second:
    the catalog held {'i', 'ps'} and never 'ips', so the metric the caller named
    matched nothing. Measured on "analytics ips series": plotAnalytics scored 1
    and getAnalyticsIPsSeries 0, which is how a live sweep asking for a time
    series was handed the plotting tool first.
    """

    def test_the_splitter_loses_the_acronym(self):
        from nextdns_mcp.tool_search_rank import comparable_words

        assert comparable_words("getAnalyticsIPsSeries") == {"get", "analytic", "i", "ps", "sery"}
        assert "ips" not in comparable_words("getAnalyticsIPsSeries")

    def test_the_acronym_plural_is_recovered(self):
        from nextdns_mcp.tool_search_rank import _acronym_words

        assert _acronym_words("getAnalyticsIPsSeries") == {"ips"}
        assert _acronym_words("replaceSecurityTLDs") == {"tld"}
        assert _acronym_words("getAnalyticsDNSSECSeries") == set()
        assert _acronym_words("listProfiles") == set()

    def test_a_named_metric_finds_the_tool_named_for_it(self):
        from fastmcp.tools.base import Tool

        from nextdns_mcp.tool_search_rank import rank_by_name_overlap

        tools = [
            Tool.from_function(lambda: None, name="plotAnalytics"),
            Tool.from_function(lambda: None, name="overviewDashboard"),
            Tool.from_function(lambda: None, name="getAnalyticsIPsSeries"),
            Tool.from_function(lambda: None, name="getAnalyticsStatusSeries"),
        ]
        ranked = [t.name for t in rank_by_name_overlap(tools, "analytics ips series")]
        assert ranked[0] == "getAnalyticsIPsSeries"

    def test_a_plot_query_still_reaches_the_plot_tool(self):
        from fastmcp.tools.base import Tool

        from nextdns_mcp.tool_search_rank import rank_by_name_overlap

        tools = [
            Tool.from_function(lambda: None, name="getAnalyticsIPsSeries"),
            Tool.from_function(lambda: None, name="plotAnalytics"),
        ]
        assert rank_by_name_overlap(tools, "plot analytics chart")[0].name == "plotAnalytics"


class TestQueryIntentOrdering:
    """A query that says "read" must not answer with writes first.

    Measured: "read the current parental_services" ranked
    updateParentalControlServiceEntry, removeFromParentalControlServices and
    addToParentalControlServices above getParentalControlServices. gemma-4-12b
    stopped at the wrong tool, which is what a small model does with a list whose
    first three entries are the wrong direction.
    """

    QUERIES = (
        ("read the current parental_services for profile X", "getParentalControlServices", False),
        ("remove 'zip' from the security tlds for profile X", "removeSecurityTLD", True),
    )

    @pytest.mark.parametrize(("query", "expected_first", "is_write"), QUERIES)
    def test_the_named_direction_leads(self, query, expected_first, is_write):
        from nextdns_mcp import spec_tools as spec
        from nextdns_mcp.tool_search import prefer_intent
        from nextdns_mcp.tool_search_rank import rank_by_name_overlap

        tools = [spec.SpecApiTool(route) for route in spec.spec_routes(spec.load_spec()) if route.operation_id]
        endpoints = {
            route.operation_id: (str(route.method).upper(), route.path)
            for route in spec.spec_routes(spec.load_spec())
            if route.operation_id
        }
        ranked = rank_by_name_overlap(tools, query)
        ordered = prefer_intent(ranked, query, endpoints)
        assert ordered[0].name == expected_first
        assert ordered[0].annotations.read_only_hint is (not is_write)

    def test_a_query_without_a_direction_keeps_the_ranking(self):
        from nextdns_mcp.tool_search import prefer_intent

        class T:
            def __init__(self, name):
                self.name = name
                self.annotations = None

        ranked = [T("a"), T("b"), T("c")]
        assert [t.name for t in prefer_intent(ranked, "parental services", {})] == ["a", "b", "c"]


class TestPreferSeries:
    """A query naming series data puts the raw ``*Series`` tools first."""

    @staticmethod
    def _tools(*names):
        from fastmcp.tools.base import Tool

        return [Tool.from_function(lambda: None, name=name) for name in names]

    def test_a_series_query_reorders_series_first(self):
        from nextdns_mcp.tool_search import prefer_series

        ranked = self._tools("plotAnalytics", "getAnalyticsIPsSeries", "overviewDashboard", "getAnalyticsStatusSeries")
        ordered = [t.name for t in prefer_series(ranked, "time series")]
        assert ordered == ["getAnalyticsIPsSeries", "getAnalyticsStatusSeries", "plotAnalytics", "overviewDashboard"]

    def test_a_query_without_series_keeps_the_ranking(self):
        from nextdns_mcp.tool_search import prefer_series

        ranked = self._tools("plotAnalytics", "getAnalyticsIPsSeries")
        assert [t.name for t in prefer_series(ranked, "plot analytics chart")] == [
            "plotAnalytics",
            "getAnalyticsIPsSeries",
        ]

    def test_a_series_query_with_no_series_tools_keeps_the_ranking(self):
        from nextdns_mcp.tool_search import prefer_series

        ranked = self._tools("plotAnalytics", "overviewDashboard")
        assert [t.name for t in prefer_series(ranked, "time series")] == ["plotAnalytics", "overviewDashboard"]

    def test_a_series_query_with_only_series_tools_keeps_the_ranking(self):
        from nextdns_mcp.tool_search import prefer_series

        ranked = self._tools("getAnalyticsIPsSeries", "getAnalyticsStatusSeries")
        assert [t.name for t in prefer_series(ranked, "series")] == [
            "getAnalyticsIPsSeries",
            "getAnalyticsStatusSeries",
        ]

    def test_series_matches_through_its_folded_stem(self):
        from nextdns_mcp.tool_search import _SERIES_WORDS, _wants_series
        from nextdns_mcp.tool_search_rank import comparable_words

        assert comparable_words("series") == {"sery"}
        assert comparable_words("series") <= _SERIES_WORDS
        assert _wants_series("time series") is True


class TestPartition:
    """The stable single-pass partition every reordering in tool_search shares."""

    def test_groups_keep_the_order_the_items_arrived_in(self):
        from nextdns_mcp.tool_search import _partition

        matched, rest = _partition(["b", "a", "d", "c"], lambda name: name in {"a", "c"})
        assert matched == ["a", "c"]
        assert rest == ["b", "d"]

    def test_empty_input_answers_two_empty_groups(self):
        from nextdns_mcp.tool_search import _partition

        assert _partition([], lambda name: name in {"a", "b"}) == ([], [])

    def test_all_match_and_none_match_keep_everything_in_the_first_group(self):
        from nextdns_mcp.tool_search import _partition

        assert _partition(["a", "b"], lambda name: name in {"a", "b"}) == (["a", "b"], [])
        assert _partition(["c", "d"], lambda name: name in {"a", "b"}) == ([], ["c", "d"])

    def test_the_predicate_runs_once_per_item(self):
        from nextdns_mcp.tool_search import _partition

        seen = []

        def is_pick(name):
            seen.append(name)
            return name == "b"

        assert _partition(["a", "b", "c"], is_pick) == (["b"], ["a", "c"])
        assert seen == ["a", "b", "c"]
