"""Unit tests for the tool-search call path and answer shaping.

Covers ranking on the words the catalog owns, unknown-name reuse, the
generic-verb gate, memoized catalog structures, compaction cache keying,
answer byte budgets, the write gate on the call path, and shape repair.
The mode/ranking half of the suite lives in ``test_tool_search.py``.
"""

import json
import re

import pytest

from nextdns_mcp import tool_search as ts
from nextdns_mcp import tool_search_shape as search_shape
from nextdns_mcp.server import build_mcp_server
from tests.unit.conftest import compact_search_results


def _call_tool_context(name, arguments=None):
    """A real middleware context for a ``call_tool`` request as a client sent it."""
    from fastmcp.server.middleware import MiddlewareContext
    from mcp.types import CallToolRequestParams

    return MiddlewareContext(
        message=CallToolRequestParams(name="call_tool", arguments={"name": name, "arguments": arguments or {}}),
        fastmcp_context=object(),
    )


class TestRankingOnTheWordsTheCatalogOwns:
    """With `name: result.result` resolving to the top-ranked tool, ranking chooses the tool.

    The queries below are the shape the actor writes: a verb, the object it names,
    and the profile the work is on. `profile 87c444` says which account, not which
    tool, so it is scored out before anything ranks; the subject words stay, because
    they are the only signal about what the caller wants done.
    """

    @pytest.fixture(autouse=True)
    def _server_env(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")

    @pytest.mark.parametrize(
        ("query", "kept"),
        [
            ("remove zip from security_tlds for profile 87c444", "remove zip from security_tlds for"),
            ("Update the general settings for profile '87c444' to web3", "Update the general settings for to web3"),
            ("delete profile", "delete profile"),
            ("delete profile TEST_PROFILE_20261029", "delete profile TEST_PROFILE_20261029"),
            ("plot aa11aa", "plot aa11aa"),
            # The regex must strip compound `profile_id=...` tokens even though
            # the scope set contains only split words.
            ("delete profile_id=87c444", "delete"),
            ("update profile_id 87c444 now", "update now"),
            # `added` and `facade` are entirely hex letters, but they are
            # words: a bare run of hex letters is not an identifier. A digit
            # or an explicit 0x prefix still marks one.
            ("profile added", "profile added"),
            ("profile facade", "profile facade"),
            ("profile abcdef", "profile abcdef"),
            ("profile 0xabcdef", ""),
        ],
    )
    def test_a_scope_reference_comes_out_and_a_subject_stays(self, query, kept):
        """`profile 87c444` names which account, not which tool."""
        stripped = ts.strip_scope_mentions(query, {"profile"})
        assert " ".join(stripped.split()) == " ".join(kept.split())

    def test_the_scope_words_are_read_from_the_catalog(self):
        """profile_id is on every tool; a word two of four carry is not."""
        from fastmcp.tools.base import Tool

        tools = [
            Tool.from_function(lambda profile_id, limit: None, name="getDenylist"),
            Tool.from_function(lambda profile_id, cursor: None, name="listRewrites"),
            Tool.from_function(lambda profile_id, metric: None, name="getAnalyticsDestinationsSeries"),
            Tool.from_function(lambda profile_id, name: None, name="updateProfile"),
        ]
        from nextdns_mcp.tool_search_rank import _scope_words

        scope = _scope_words(tools)
        assert "profile" in scope
        assert "metric" not in scope

    def test_a_word_unique_to_one_tool_name_is_not_cancelled_by_the_vocabulary(self):
        """`get` is an accepted value of four tools; `settings` belongs to one name."""
        from typing import Literal

        from fastmcp.tools.base import Tool

        def make(name: str) -> Tool:
            def run(operation: Literal["get", "update"] = "get") -> dict:
                return {}

            return Tool.from_function(run, name=name)

        tools = [make("updateSettings"), make("getDenylist"), make("getLogs"), make("updateProfile")]
        ranked = [tool.name for tool in ts.rank_by_name_overlap(tools, "read the current settings")]
        assert ranked[0] == "updateSettings"

    @pytest.mark.parametrize(
        ("query", "first"),
        [
            ("remove zip from security_tlds for profile 87c444", "removeSecurityTLD"),
            ("add entry to denylist profile 87c444", "addToDenylist"),
            ("clear query logs for profile 81b222", "clearLogs"),
            ("add a rewrite for router.home in profile 87c444", "addRewrite"),
            ("list profiles", "listProfiles"),
            ("doh example.com for profile 87c444", "dohLookup"),
            ("analytics plot profile aa11aa ipVersions", "plotAnalytics"),
            ("time series destinations profile 81b222", "getAnalyticsDestinationsSeries"),
            ("replace privacy_natives with alexa profile 87c444", "replacePrivacyNatives"),
            ("update performance settings for profile 51c8a4", "updatePerformanceSettings"),
            ("delete profile TEST_PROFILE_20261029", "deleteProfile"),
            ("delete profile", "deleteProfile"),
            ("get profile", "getProfile"),
        ],
    )
    async def test_a_query_in_the_shape_the_actor_writes_answers_the_right_tool(self, monkeypatch, query, first):
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": query}, raise_on_error=False)
        assert next(tool["name"] for tool in found.data) == first

    async def test_a_bare_verb_query_ranks_on_its_object_word_not_the_verb(self, monkeypatch):
        """'get rewrites' answers listRewrites, not a get* tool reached through `get`.

        The verb bonus used to be unconditional, and `get` (thirty-odd names)
        dragged every ``get*`` tool in: getPrivacySettings scored above
        listRewrites on "get" alone while "rewrites" - the word the query
        actually contributed - went to the tool the caller meant (gemini
        ARCH-2). listRewrites must rank above every tool reached only through
        the generic verb.
        """
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": "get rewrites"}, raise_on_error=False)
        names = [tool["name"] for tool in found.data]
        assert "listRewrites" in names
        if "getPrivacySettings" in names:
            assert names.index("listRewrites") < names.index("getPrivacySettings")


class TestATypedNameSaysWhichNamesThereAre:
    """A caller that types a name has already decided it knows the tool.

    Full run 6, verbatim, one step: `call_tool({name: "plot"})`, then
    "generate", "analytics", "profile", "profile aa11aa", "generate analytics
    plot for profile aa11aa for metric protocols over the last day". 23 such
    names in the run, every one a dead end, because the answer pointed back at
    search_tools and the caller had already passed the point of searching.
    """

    @pytest.fixture(autouse=True)
    def _server_env(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        # These tests compare against the real catalog; bm25 would list only
        # the synthetic discovery pair.
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")

    def _catalog(self) -> list:
        """The real tools, which is what the shape middleware compares against."""
        import asyncio

        from nextdns_mcp.server import build_mcp_server

        async def listed():
            return list(await build_mcp_server().list_tools())

        return asyncio.run(listed())

    def test_a_name_from_another_api_ranks_on_this_catalogs_words(self):
        """`analytics.plot` is not a tool; its words are plotAnalytics'."""
        closest = [tool.name for tool in search_shape._closest_tools("analytics.plot", self._catalog())]
        assert closest[0] == "plotAnalytics"

    def test_a_name_that_carries_no_catalog_word_matches_nothing(self):
        assert search_shape._closest_tools("zzzqqq", self._catalog()) == []

    def test_the_required_arguments_come_from_the_tools_own_schema(self):
        """The correction names what the call cannot leave out, read from that tool."""
        by_name = {tool.name: tool for tool in self._catalog()}
        assert search_shape._required_arguments(by_name["addToDenylist"]) == "profile_id, id"
        assert search_shape._required_arguments(by_name["deleteRewrite"]) == "profile_id, entry_id"

    async def test_a_typed_name_is_answered_with_the_names_and_arguments_to_use(self, monkeypatch):
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            with pytest.raises(Exception, match="Its words match") as raised:
                await client.call_tool("call_tool", {"name": "generate analytics plot", "arguments": {}})
        message = str(raised.value)
        assert "plotAnalytics takes" in message, message
        assert "search_tools" not in message, message

    async def test_a_name_with_nothing_in_common_still_points_at_search(self, monkeypatch):
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        async with Client(build_mcp_server()) as client:
            with pytest.raises(Exception, match="is not a tool of this server") as raised:
                await client.call_tool("call_tool", {"name": "zzzqqqTool", "arguments": {}})
        assert "search_tools(query)" in str(raised.value)


class TestExactPublishedCallsSkipTheCatalog:
    """PERF-9: an exact published name needs no catalog read to be resolved."""

    _context = staticmethod(_call_tool_context)

    @pytest.mark.parametrize(
        "name",
        [
            "listProfiles",
            "plotAnalytics",
            "dohLookup",
            "overviewDashboard",
            "generate_prefab_ui",
            "search_prefab_components",
        ],
    )
    async def test_an_exact_published_name_does_not_read_the_catalog(self, name):
        class CountingTransform:
            def __init__(self):
                self.calls = 0

            async def get_tool_catalog(self, context):
                self.calls += 1
                return []

        transform = CountingTransform()
        middleware = ts.CallToolShapeMiddleware(
            transform=transform,
            endpoints={"listProfiles": ("GET", "/profiles")},
            tool_names=[
                "plotAnalytics",
                "dohLookup",
                "overviewDashboard",
                "generate_prefab_ui",
                "search_prefab_components",
            ],
        )

        async def call_next(context):
            return "ran"

        assert await middleware.on_call_tool(self._context(name), call_next) == "ran"
        assert transform.calls == 0

    async def test_a_non_exact_name_still_uses_the_resolution_path(self):
        from fastmcp.tools.base import Tool

        class CountingTransform:
            def __init__(self):
                self.calls = 0

            async def get_tool_catalog(self, context):
                self.calls += 1
                return [Tool.from_function(lambda: None, name="getProfile")]

        transform = CountingTransform()
        middleware = ts.CallToolShapeMiddleware(transform=transform, endpoints={}, tool_names=["getProfile"])
        context = self._context("get profile")

        async def call_next(context):
            return "ran"

        assert await middleware.on_call_tool(context, call_next) == "ran"
        assert transform.calls == 1
        assert context.message.arguments["name"] == "get profile"


class TestReshapedCallsGoDownstreamOnACopy:
    """PRIN-2: shaping a call must not rewrite the request the chain received.

    ``StripExtraFieldsMiddleware`` already passes its prepared arguments on a copy
    of the context, so the call log, an earlier link, and a retry all see the call
    as it arrived. The shape middleware resolves an alias and lifts flat
    arguments, and used to assign ``context.message.arguments`` in place: every
    link after it saw a call the client never sent.
    """

    @staticmethod
    def _middleware(name: str):
        from fastmcp.tools.base import Tool

        class Transform:
            async def get_tool_catalog(self, context):
                return [Tool.from_function(lambda: None, name=name)]

        return ts.CallToolShapeMiddleware(transform=Transform(), endpoints={name: ("GET", "/p")})

    async def test_the_reshaped_arguments_reach_the_downstream_call(self):
        middleware = self._middleware("getProfile")
        context = _call_tool_context("get profile")
        seen: list[dict] = []

        async def call_next(ctx):
            seen.append(dict(ctx.message.arguments or {}))
            return "ran"

        assert await middleware.on_call_tool(context, call_next) == "ran"
        assert seen == [{"name": "getProfile", "arguments": {}}]

    async def test_the_incoming_call_is_left_exactly_as_the_client_sent_it(self):
        middleware = self._middleware("getProfile")
        context = _call_tool_context("get profile")
        sent = dict(context.message.arguments)

        async def call_next(ctx):
            return "ran"

        assert await middleware.on_call_tool(context, call_next) == "ran"
        assert context.message.arguments == sent
        assert context.message.arguments["name"] == "get profile"

    async def test_a_lifting_repair_also_leaves_the_incoming_call_untouched(self):
        """The flat-argument repair writes into ``arguments``; it lands on the copy."""
        from fastmcp.tools.base import Tool

        def get_profile(profile_id: str) -> None:
            return None

        class Transform:
            async def get_tool_catalog(self, context):
                return [Tool.from_function(get_profile, name="getProfile")]

        middleware = ts.CallToolShapeMiddleware(transform=Transform(), endpoints={"getProfile": ("GET", "/p")})
        from fastmcp.server.middleware import MiddlewareContext
        from mcp.types import CallToolRequestParams

        sent = {"name": "get profile", "arguments": {}, "profile_id": "abc123"}
        context = MiddlewareContext(
            message=CallToolRequestParams(name="call_tool", arguments=dict(sent)),
            fastmcp_context=object(),
        )
        seen: list[dict] = []

        async def call_next(ctx):
            seen.append(dict(ctx.message.arguments or {}))
            return "ran"

        assert await middleware.on_call_tool(context, call_next) == "ran"
        assert seen == [{"name": "getProfile", "arguments": {"profile_id": "abc123"}}]
        assert context.message.arguments == sent


class TestOuterStrippedArgumentHints:
    """Outer keys stripped beside name/arguments get an accurate hint from target's schema."""

    @staticmethod
    def _context(arguments: dict):
        from typing import Any, cast

        from fastmcp.server.middleware import MiddlewareContext
        from mcp.types import CallToolRequestParams

        return MiddlewareContext(
            message=CallToolRequestParams(name="call_tool", arguments=dict(arguments)),
            fastmcp_context=cast(Any, object()),
        )

    @staticmethod
    def _middleware(tool) -> search_shape.CallToolShapeMiddleware:
        class Transform:
            async def get_tool_catalog(self, context):
                return [tool]

        return search_shape.CallToolShapeMiddleware(
            transform=Transform(), endpoints={tool.name: ("GET", "/p")}, tool_names=[tool.name]
        )

    @staticmethod
    async def _call_next(ctx):
        from fastmcp.tools.base import ToolResult

        return ToolResult(structured_content={"data": [{"id": "abc123"}]})

    async def test_redundant_outer_parameter_copy_names_the_parameter_not_unknown(self):
        from fastmcp.tools.base import Tool

        def get_denylist(profile_id: str) -> None:
            return None

        target = Tool.from_function(get_denylist, name="getDenylist")
        middleware = self._middleware(target)
        sent = {"name": "getDenylist", "arguments": {"profile_id": "abc123"}, "profile_id": "zzz999"}
        result = await middleware.on_call_tool(self._context(sent), self._call_next)

        assert result.structured_content["ignored_arguments"] == ["profile_id"]
        hint = result.structured_content["ignored_arguments_hint"]
        assert "profile_id" in hint and "`arguments` object" in hint
        assert "are not parameters of this tool" not in hint
        assert result.structured_content["data"] == [{"id": "abc123"}]

    async def test_outer_window_aliases_on_target_with_window_time_params(self):
        from fastmcp.tools.base import Tool

        def window_tool(from_time: str = "-1d", to_time: str = "now") -> None:
            return None

        target = Tool.from_function(window_tool, name="windowTool")
        middleware = self._middleware(target)
        sent = {"name": "windowTool", "arguments": {"from_time": "-7d"}, "from": "-3d", "to": "now"}
        result = await middleware.on_call_tool(self._context(sent), self._call_next)

        assert result.structured_content["ignored_arguments"] == ["from", "to"]
        hint = result.structured_content["ignored_arguments_hint"]
        assert "`from_time`" in hint and "`to_time`" in hint
        assert "are not parameters of this tool" not in hint

    async def test_mixed_outer_parameter_alias_and_unknown_key_keeps_both_explanations(self):
        from fastmcp.tools.base import Tool

        def window_tool(profile_id: str, from_time: str = "-1d") -> None:
            return None

        target = Tool.from_function(window_tool, name="windowTool")
        middleware = self._middleware(target)
        sent = {
            "name": "windowTool",
            "arguments": {"profile_id": "abc123"},
            "profile_id": "zzz999",
            "from": "-2d",
            "bogus_key": 1,
        }
        result = await middleware.on_call_tool(self._context(sent), self._call_next)

        hint = result.structured_content["ignored_arguments_hint"]
        assert result.structured_content["ignored_arguments"] == ["bogus_key", "from", "profile_id"]
        assert "are not parameters of this tool" in hint
        assert "check the tool's parameter list" in hint
        assert "`arguments` object" in hint
        assert "`from_time`" in hint

    async def test_unknown_target_still_reports_unknown_outer_keys(self):
        middleware = search_shape.CallToolShapeMiddleware(transform=None)
        sent = {"name": "unresolvedTool", "arguments": {}, "outer_extra": 5}
        result = await middleware.on_call_tool(self._context(sent), self._call_next)

        assert result.structured_content["ignored_arguments"] == ["outer_extra"]
        hint = result.structured_content["ignored_arguments_hint"]
        assert "are not parameters of this tool" in hint


class TestUnknownNameReusesTheCatalogsWordData:
    """PERF-3: the unknown-name path must not rebuild the catalog's word data per call.

    Measured at the intake probe, every unknown ``call_tool`` name re-ran the
    flat and word normalizations over the whole catalog and rebuilt the
    name-word, vocabulary, shared-word, and generic-leading structures the
    suggestion ranking binds. With the catalog unchanged and its data built,
    a subsequent unknown request — bare name or search-answer shape — must
    perform zero catalog-side normalizations and zero ranking-data rebuilds,
    while the refusal and the ranked suggestion come out exactly as before.
    """

    @pytest.fixture
    def tools(self):
        from fastmcp.tools.base import Tool

        return [
            Tool.from_function(lambda: None, name="getDenylist"),
            Tool.from_function(lambda: None, name="plotAnalytics"),
        ]

    @pytest.fixture
    def middleware(self, tools):
        class _StaticTransform:
            async def get_tool_catalog(self, context):
                return list(tools)

        return ts.CallToolShapeMiddleware(transform=_StaticTransform(), endpoints={})

    @pytest.fixture
    def work_counts(self, monkeypatch):
        """Counters on the catalog-side rebuild entry points and normalizations.

        Each name is patched in the module whose code actually calls it: the
        memo helper and the structure builders run inside
        ``tool_search_rank``, and the normalizers run on the rank build and
        on the shape-side matching.
        """
        from collections import Counter

        import nextdns_mcp.tool_search_rank as rank
        import nextdns_mcp.tool_search_shape as shape

        counts: Counter[str] = Counter()
        for module, name in (
            (rank, "catalog_words_for"),
            (rank, "_name_words"),
            (rank, "_vocabulary_words"),
            (rank, "_shared_word_sets"),
            (rank, "_generic_leading_words"),
        ):
            original = getattr(module, name)

            def count_rebuild(*args, _original=original, _name=name, **kwargs):
                counts[_name] += 1
                return _original(*args, **kwargs)

            monkeypatch.setattr(module, name, count_rebuild)

        normalized: list[str] = []
        for module, name in (
            (rank, "flat_key"),
            (rank, "comparable_words"),
            (shape, "flat_key"),
            (shape, "comparable_words"),
        ):
            original = getattr(module, name)

            def count_normalization(text, _original=original, _normalized=normalized):
                _normalized.append(text)
                return _original(text)

            monkeypatch.setattr(module, name, count_normalization)
        return counts, normalized

    @staticmethod
    async def _resolve(middleware, name):
        from fastmcp.exceptions import ToolError

        context = _call_tool_context(name)

        async def call_next(context):
            return "ran"

        try:
            return await middleware.on_call_tool(context, call_next)
        except ToolError as raised:
            return raised

    async def test_a_repeated_unknown_name_rebuilds_nothing(self, middleware, work_counts):
        from fastmcp.exceptions import ToolError

        counts, normalized = work_counts

        first = await self._resolve(middleware, "generate analytics plot")
        assert isinstance(first, ToolError)
        assert "plotAnalytics takes" in str(first)
        assert counts["catalog_words_for"] == 1
        assert set(normalized) == {"getDenylist", "plotAnalytics", "generate analytics plot"}

        normalized.clear()
        snapshot = dict(counts)
        second = await self._resolve(middleware, "generate analytics plot")

        assert str(second) == str(first)
        assert set(normalized) == {"generate analytics plot"}
        assert dict(counts) == snapshot

    async def test_the_search_answer_shape_reuses_the_built_data(self, middleware, work_counts):
        counts, normalized = work_counts
        bare = await self._resolve(middleware, "generate analytics plot")
        normalized.clear()
        snapshot = dict(counts)

        answered = await self._resolve(middleware, [{"name": "generate analytics plot"}])

        assert str(answered) == str(bare)
        assert set(normalized) == {"generate analytics plot"}
        assert dict(counts) == snapshot

    async def test_an_exact_name_skips_the_catalog_data_entirely(self, middleware, work_counts):
        counts, normalized = work_counts

        result = await self._resolve(middleware, [{"name": "plotAnalytics"}])

        assert result == "ran"
        assert counts["catalog_words_for"] == 0
        assert normalized == []

    def test_resolved_entry_leaves_exact_names_to_the_catalog_fast_path(self, tools):
        """Exact names are answered by _resolve_against_catalog before the loose matcher runs."""
        by_name = {tool.name: tool for tool in tools}
        assert search_shape._resolved_entry("plotAnalytics", by_name) is None

    def test_the_unmemoized_fallback_normalizes_each_candidate_once(self, tools, work_counts):
        """Direct callers without a catalog keep the linear O(catalog) contract.

        The hoisted lookup must not rebuild per comprehension iteration: on
        the fallback path each candidate is flat-normalized once and
        tokenized once, whatever the catalog size.
        """
        from collections import Counter

        counts, normalized = work_counts
        names = [tool.name for tool in tools]

        assert search_shape._match_tool_name("generate analytics plot", names) == ""

        per_candidate = Counter(text for text in normalized if text in set(names))
        assert per_candidate == Counter({"getDenylist": 2, "plotAnalytics": 2})
        assert counts["catalog_words_for"] == 0
        assert counts["_name_words"] == 0
        assert counts["_vocabulary_words"] == 0

    async def test_the_real_server_builds_the_data_once_across_unknown_calls(self, monkeypatch):
        """End to end on the built server: two unknown calls, one catalog build."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")

        from fastmcp import Client

        import nextdns_mcp.tool_search_rank as rank

        builds = 0
        original = rank.catalog_words_for

        def count_build(tools):
            nonlocal builds
            builds += 1
            return original(tools)

        monkeypatch.setattr(rank, "catalog_words_for", count_build)

        async with Client(build_mcp_server()) as client:
            for _ in range(2):
                with pytest.raises(Exception, match="Its words match") as raised:
                    await client.call_tool("call_tool", {"name": "generate analytics plot", "arguments": {}})
        assert "plotAnalytics takes" in str(raised.value)
        assert builds == 1


class TestTheGenericVerbGate:
    """A verb shared by a dozen names says what to do, not which tool (gemini ARCH-2).

    The leading-verb exemption used to be unconditional: "get rewrites" scored
    getPrivacySettings on `get` alone and outranked listRewrites, and "get
    profile" ranked getPrivacySettings above getProfile. A verb that leads more
    than one name now counts - hit, bonus, and inclusion in the answer - only
    when a second query word also reaches that tool.
    """

    @staticmethod
    def _catalog(*, generic_verbs: frozenset[str] = frozenset()):
        from nextdns_mcp.tool_search_rank import CatalogWords

        return CatalogWords(
            names={},
            boosts={},
            scoring_names={},
            vocabulary={},
            leading={},
            generic_verbs=generic_verbs,
            scope=set(),
            raw_names=set(),
            name_shared=set(),
            vocab_shared=set(),
            flat_names={},
        )

    def test_a_generic_verb_alone_scores_nothing(self):
        from nextdns_mcp.tool_search_rank import _words_score

        args = (
            {"get", "rewrite"},
            {"get", "privacy", "settings"},
            {"profile", "id"},
            "get",
        )
        gated = _words_score(*args, self._catalog(generic_verbs=frozenset({"get"})))
        assert gated == 0
        # An empty generic set leaves the leading verb ungated.
        assert _words_score(*args, self._catalog()) == 3

    def test_a_second_word_the_tool_carries_restores_the_verb(self):
        from nextdns_mcp.tool_search_rank import _words_score

        score = _words_score(
            {"get", "privacy"},
            {"get", "privacy", "settings"},
            {"profile", "id"},
            "get",
            self._catalog(generic_verbs=frozenset({"get"})),
        )
        assert score == 5

    def test_a_verb_unique_to_one_name_is_that_tool_word_not_a_generic(self):
        """dohLookup leads with `doh`; no other name does - the gate never fires."""
        from nextdns_mcp.tool_search_rank import _generic_leading_words

        names = {"dohLookup": {"doh", "lookup"}, "getProfile": {"get", "profile"}, "getLogs": {"get", "log"}}
        assert _generic_leading_words(names) == {"get"}

    def test_a_tool_with_no_name_words_scores_nothing(self):
        from nextdns_mcp.tool_search_rank import _words_score

        assert _words_score({"x"}, None, None, "", self._catalog()) == 0

    def test_catalog_words_is_frozen(self):
        from dataclasses import FrozenInstanceError

        catalog = self._catalog()
        with pytest.raises(FrozenInstanceError):
            catalog.name_shared = {"other"}  # type: ignore[misc]


class TestTieBreakOnUndiscountedNameOverlap:
    """Score ties break on how many query words the NAME simply contains (qwen FUNC-3).

    The shared-word discount ties deleteProfile and deleteRewrite for "delete
    profile" - both match on the verb, "profile" is discounted - and the
    fallback to BM25/registration order answered deleteRewrite. The raw name
    overlap says the caller spelled deleteProfile itself.
    """

    def test_a_tie_breaks_for_the_tool_whose_name_holds_more_query_words(self):
        from fastmcp.tools.base import Tool

        from nextdns_mcp.tool_search_rank import rank_by_name_overlap

        tools = [
            Tool.from_function(lambda: None, name="deleteRewrite"),
            Tool.from_function(lambda: None, name="deleteProfile"),
        ]
        assert rank_by_name_overlap(tools, "delete profile")[0].name == "deleteProfile"


class TestMemoizedCatalogStructures:
    """Catalog constants are computed once per catalog identity, not per query (PERF-2/3/5, L).

    The word memo keys on the catalog's tool NAMES: the ordered-names tuple is
    the hot-path key (no sort), and the sorted-names store it falls back to
    keeps one memo shared across orderings of the same catalog. The
    compaction cache keys on the tool NAME with a metadata fingerprint (see
    TestCompactionCacheKeying). A replaced catalog is a new name-set and
    rebuilds.
    """

    def test_catalog_words_are_memoized_by_tool_names(self):
        from fastmcp.tools.base import Tool

        transform = ts.FallbackBM25SearchTransform(endpoints={})
        tools = [
            Tool.from_function(lambda: None, name="aTool"),
            Tool.from_function(lambda: None, name="bTool"),
        ]
        first = transform._catalog_words(tools)
        assert transform._catalog_words(list(reversed(tools))) is first
        assert transform._catalog_words(tools[:1]) is not first

    def test_warm_catalog_word_lookup_pays_no_sorts(self, monkeypatch):
        """A repeated lookup against an unchanged catalog never re-sorts the memo key (PERF-5)."""
        from fastmcp.tools.base import Tool

        transform = ts.FallbackBM25SearchTransform(endpoints={})
        tools = [
            Tool.from_function(lambda: None, name="aTool"),
            Tool.from_function(lambda: None, name="bTool"),
        ]
        first = transform._catalog_words(tools)
        sorts = 0
        real_sorted = sorted

        def counting_sorted(*args, **kwargs):
            nonlocal sorts
            sorts += 1
            return real_sorted(*args, **kwargs)

        monkeypatch.setattr("builtins.sorted", counting_sorted)
        for _ in range(3):
            assert transform._catalog_words(list(tools)) is first
        assert sorts == 0

    async def test_repeated_renders_copy_no_entry_out_of_the_cache(self):
        """A warm render rebuilds the answer list, never its entries.

        The identity check is what fails if a render starts copying each kept
        entry again; the encoded answer has to stay what it was, so the entry is
        compared as the caller reads it.
        """
        from fastmcp.tools.base import Tool

        transform = ts.FallbackBM25SearchTransform(endpoints={})
        tool = Tool.from_function(lambda: None, name="aTool", description="does a thing")
        first = await transform._render_results([tool])
        second = await transform._render_results([tool])
        assert second[0] is first[0]
        assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)

    async def test_the_answer_list_belongs_to_the_caller_that_received_it(self):
        """Editing or clearing one answer cannot change the next one.

        The caller owns the list; the entries are the cache's. A render that
        handed back a memoized list would let one caller's edit outlive its own
        answer, which is what the fresh list in _serialize_results prevents.
        """
        from fastmcp.tools.base import Tool

        transform = ts.FallbackBM25SearchTransform(endpoints={})
        tools = [
            Tool.from_function(lambda: None, name="aTool", description="does a thing"),
            Tool.from_function(lambda: None, name="bTool", description="does another thing"),
        ]
        answer = await transform._render_results(tools)
        answer[0] = {"name": "not-a-tool"}
        answer.append({"name": "injected"})
        del answer[1]
        answer.clear()
        assert [t["name"] for t in await transform._render_results(tools)] == ["aTool", "bTool"]
        assert answer == []

    def test_synthetic_tools_are_built_once(self):
        """FastMCP rebuilds them per listing; they are constants of the transform."""
        transform = ts.FallbackBM25SearchTransform(endpoints={})
        assert transform._make_search_tool() is transform._make_search_tool()
        assert transform._make_call_tool() is transform._make_call_tool()
        assert transform._make_search_tool() is not transform._make_call_tool()


class TestCompactionCacheKeying:
    """The compaction cache keys on tool NAME, not Tool instance (PERF-4).

    FastMCP hands the search catalog a fresh ``model_copy`` of every app tool
    on every read, so an instance key missed the cache on each search and
    leaked one entry per app tool per query for the life of the server. The
    fixed cache holds one entry per tool name: a per-read copy of an
    unchanged tool hits it, and changed metadata replaces the entry.
    """

    async def test_repeated_searches_hold_the_cache_size_steady(self, monkeypatch):
        """The reported leak: three rounds of the two UI-tool searches.

        With the instance key the cache grew 12 -> 14 -> 16 over the rounds,
        one fresh entry per app tool per round. The fixed cache is stable
        after the first round, and both tools are still returned every time.
        """
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        server = build_mcp_server()
        transform = next(t for t in server._transforms if isinstance(t, ts.FallbackBM25SearchTransform))
        queries = ("generate analytics plot", "show me a dashboard of my account")
        async with Client(server) as client:
            sizes = []
            for _ in range(3):
                for query in queries:
                    found = await client.call_tool("search_tools", {"query": query}, raise_on_error=False)
                    assert found.data, f"no results for {query!r}"
                sizes.append(len(transform._compacted_cache))
        assert sizes[0] == sizes[1] == sizes[2], f"the cache grew across identical rounds: {sizes}"
        assert "plotAnalytics" in transform._compacted_cache
        assert "overviewDashboard" in transform._compacted_cache

    def test_a_per_read_copy_of_an_app_tool_hits_the_same_entry(self):
        """The app-tool shape: a shallow model_copy that rebuilds only meta.

        FastMCP's per-read copy shares every structure with the registered
        tool and rebuilds the meta dict with the same content; that copy must
        hit the cache, not open a new entry.
        """
        from fastmcp.tools.base import Tool

        transform = ts.FallbackBM25SearchTransform(endpoints={})
        tool = Tool.from_function(
            lambda: None,
            name="aTool",
            description="does a thing",
            meta={"ui": {"resourceUri": "ui://renderer"}},
        )
        first, _ = transform._cached_compaction(tool)
        copy = tool.model_copy(update={"meta": {"ui": {"resourceUri": "ui://renderer"}}})
        second, _ = transform._cached_compaction(copy)
        assert second is first
        assert len(transform._compacted_cache) == 1

    def test_changed_metadata_replaces_the_entry_under_the_same_name(self):
        """A re-registered tool with changed metadata refreshes the payload."""
        from fastmcp.tools.base import Tool

        transform = ts.FallbackBM25SearchTransform(endpoints={})
        before = Tool.from_function(lambda: None, name="aTool", description="does a thing")
        first, _ = transform._cached_compaction(before)
        assert len(transform._compacted_cache) == 1
        after = Tool.from_function(lambda: None, name="aTool", description="does another thing")
        second, _ = transform._cached_compaction(after)
        assert second is not first
        assert second["description"] == "does another thing"
        assert len(transform._compacted_cache) == 1


class TestAnswerByteBudget:
    """The whole-answer budget counts BYTES and skips rather than breaks (PRIN-11/PERF-8)."""

    def test_the_budget_measures_bytes_not_characters(self):
        from fastmcp.tools.base import Tool

        tool = Tool.from_function(lambda: None, name="accentedTool", description="café " * 400)
        dumped, cost = ts.compact_entry(tool)
        wire = json.dumps(dumped, sort_keys=True, ensure_ascii=False)
        assert cost == len(wire.encode("utf-8"))
        assert cost > len(wire)

    def test_an_oversized_middle_result_does_not_suppress_the_smaller_ones(self, monkeypatch):
        """Skip-and-continue: breaking at the first overflow hid the small results after it."""
        from fastmcp.tools.base import Tool

        import nextdns_mcp.tool_search_answer

        small_one = Tool.from_function(lambda: None, name="smallOne", description="a")
        huge = Tool.from_function(lambda: None, name="hugeOne", description="x" * 5000)
        small_two = Tool.from_function(lambda: None, name="smallTwo", description="b")
        cost_one = ts.compact_entry(small_one)[1]
        cost_huge = ts.compact_entry(huge)[1]
        cost_two = ts.compact_entry(small_two)[1]
        assert cost_huge > cost_one and cost_huge > cost_two
        monkeypatch.setattr(nextdns_mcp.tool_search_answer, "SEARCH_ANSWER_MAX_BYTES", cost_one + len(",") + cost_two)
        names = [result["name"] for result in compact_search_results([small_one, huge, small_two])]
        assert names == ["smallOne", "smallTwo"]

    def test_the_first_result_is_kept_even_when_it_alone_overflows(self, monkeypatch):
        """An empty answer is worse than a big one: the head stays no matter its size."""
        from fastmcp.tools.base import Tool

        import nextdns_mcp.tool_search_answer

        monkeypatch.setattr(nextdns_mcp.tool_search_answer, "SEARCH_ANSWER_MAX_BYTES", 1)
        huge = Tool.from_function(lambda: None, name="hugeOne", description="x" * 5000)
        small = Tool.from_function(lambda: None, name="smallOne", description="b")
        assert [result["name"] for result in compact_search_results([huge, small])] == ["hugeOne"]

    async def test_the_cached_render_encodes_what_the_uncached_reference_encodes(self):
        """The memoized serializer must not drift from the uncached one, in either mode.

        Both budgets are exercised: the ranked answer under the 8 KB ceiling and
        the full-catalog fallback under its own. Entry sets are compared as
        encoded JSON, since the ranked path re-orders what it keeps.
        """
        from fastmcp.tools.base import Tool

        def encoded(answer: list[dict[str, object]]) -> list[str]:
            return sorted(json.dumps(entry, sort_keys=True) for entry in answer)

        transform = ts.FallbackBM25SearchTransform(endpoints={})
        tools = [
            Tool.from_function(lambda: None, name="listProfiles", description="List the profiles on the account."),
            Tool.from_function(lambda: None, name="getDenylist", description="Read the denylist entries of a profile."),
        ]
        expected = encoded(compact_search_results(tools))
        assert encoded(await transform._render_results(tools)) == expected
        assert encoded(await transform._render_results(await transform._search(tools, "profile"))) == expected
        assert encoded(await transform._render_results(await transform._search(tools, "zzz unmatchable"))) == expected


class TestMultiEntryAnswerWriteGate:
    """A multi-result answer whose head is a write is refused, not executed (SEC-6).

    Piping the whole search answer into ``name`` used to run whatever ranked
    first, including ``deleteProfile``. A single-entry answer still resolves
    (the caller had one reading); a read at the head still resolves; the write
    head is refused with the candidates named so the caller picks. Read-only
    comes from the endpoint map, and a name the map does not carry (the local
    operations) reads.
    """

    @staticmethod
    def _tool(name: str):
        from fastmcp.tools.base import Tool

        return Tool.from_function(lambda: None, name=name)

    async def test_a_multi_entry_answer_headed_by_a_write_is_refused_with_the_candidates(self):
        from fastmcp.exceptions import ToolError

        middleware = ts.CallToolShapeMiddleware(endpoints={"deleteProfile": ("DELETE", "/profiles/{profile_id}")})
        answer = [{"name": "deleteProfile"}, {"name": "listProfiles"}, {"name": "getProfile"}]
        with pytest.raises(ToolError, match="deleteProfile") as raised:
            await middleware._resolve_tool_name(answer, [])
        message = str(raised.value)
        for candidate in ("listProfiles", "getProfile"):
            assert candidate in message
        assert "write" in message

    async def test_a_multi_entry_answer_headed_by_a_read_resolves_to_the_head(self):
        middleware = ts.CallToolShapeMiddleware(
            endpoints={"deleteProfile": ("DELETE", "/p"), "listProfiles": ("GET", "/profiles")}
        )
        lister = self._tool("listProfiles")
        resolved, target = await middleware._resolve_tool_name(
            [{"name": "listProfiles"}, {"name": "deleteProfile"}], [lister, self._tool("deleteProfile")]
        )
        assert resolved == "listProfiles"
        assert target is lister

    async def test_a_single_entry_answer_resolves_even_when_the_tool_writes(self):
        """One reading is not a guess: the caller chose that entry."""
        middleware = ts.CallToolShapeMiddleware(endpoints={"deleteProfile": ("DELETE", "/p")})
        deleter = self._tool("deleteProfile")
        resolved, target = await middleware._resolve_tool_name([{"name": "deleteProfile"}], [deleter])
        assert resolved == "deleteProfile"
        assert target is deleter

    async def test_a_double_wrapped_answer_is_refused_not_run_on_its_buried_head(self):
        """Nesting does not hide a candidate from the write gate.

        Counting one level let ``[[{deleteProfile}, {getProfile}]]`` collapse
        to one candidate, which is the case the gate lets through, so the write
        ran on an answer that named two tools.
        """
        from fastmcp.exceptions import ToolError

        middleware = ts.CallToolShapeMiddleware(
            endpoints={"deleteProfile": ("DELETE", "/p"), "getProfile": ("GET", "/p")}
        )
        answer = [[{"name": "deleteProfile"}, {"name": "getProfile"}]]
        with pytest.raises(ToolError, match="deleteProfile") as raised:
            await middleware._resolve_tool_name(answer, [self._tool("deleteProfile"), self._tool("getProfile")])
        message = str(raised.value)
        assert "getProfile" in message
        assert "write" in message

    async def test_a_mixed_answer_headed_by_a_write_is_refused_and_never_dispatched(self):
        """A flat write at the head with a sibling buried one level down: refused.

        The base counted the buried sibling and refused, so resolving this to
        the one entry still visible would be a weaker gate than the code it
        replaced. The stub write records dispatch; dispatch never happens.
        """
        from types import SimpleNamespace

        from fastmcp.exceptions import ToolError
        from fastmcp.tools.base import Tool

        invoked: list[str] = []

        def _delete() -> None:
            invoked.append("deleteProfile")

        middleware = ts.CallToolShapeMiddleware(
            endpoints={"deleteProfile": ("DELETE", "/p"), "getProfile": ("GET", "/p")}
        )
        catalog = [Tool.from_function(_delete, name="deleteProfile"), self._tool("getProfile")]
        answer = [{"name": "deleteProfile"}, [{"name": "getProfile"}]]
        with pytest.raises(ToolError, match="getProfile") as raised:
            await middleware._resolve_tool_name(answer, catalog)
        assert "write" in str(raised.value)

        async def _call_next(context):
            invoked.append(str(context.message.arguments["name"]))
            return "dispatched"

        context = SimpleNamespace(
            message=SimpleNamespace(name="call_tool", arguments={"name": answer, "arguments": {}}),
            fastmcp_context=object(),
        )
        with pytest.raises(ToolError):
            await middleware.on_call_tool(context, _call_next)
        assert invoked == []

    async def test_a_deeply_nested_answer_is_a_rejection_not_a_crash(self):
        """No recursion limit on the caller's shape: a 500-deep list reads as no name."""
        nested: list = [[]]
        for _ in range(500):
            nested = [nested]
        middleware = ts.CallToolShapeMiddleware(endpoints={"deleteProfile": ("DELETE", "/p")})
        resolved, target = await middleware._resolve_tool_name(nested, [self._tool("deleteProfile")])
        assert resolved == ""
        assert target is None

    async def test_a_nested_entry_does_not_outvote_the_flat_answer(self):
        """What the caller placed at the answer's head still decides."""
        middleware = ts.CallToolShapeMiddleware(
            endpoints={"deleteProfile": ("DELETE", "/p"), "listProfiles": ("GET", "/profiles")}
        )
        lister = self._tool("listProfiles")
        answer = [[{"name": "deleteProfile"}, {"name": "getProfile"}], {"name": "listProfiles"}]
        resolved, target = await middleware._resolve_tool_name(answer, [self._tool("deleteProfile"), lister])
        assert resolved == "listProfiles"
        assert target is lister

    async def test_a_name_absent_from_the_endpoint_map_reads(self):
        """plotAnalytics/dohLookup are not spec routes; the gate must not treat them as writes."""
        middleware = ts.CallToolShapeMiddleware(endpoints={"deleteProfile": ("DELETE", "/p")})
        plot = self._tool("plotAnalytics")
        resolved, target = await middleware._resolve_tool_name(
            [{"name": "plotAnalytics"}, {"name": "getProfile"}], [plot]
        )
        assert resolved == "plotAnalytics"
        assert target is plot


class TestCallPathCatalogLookup:
    """The call path resolves names against the current request's catalog (PERF-5).

    FastMCP rebuilds the catalog's ``Tool`` shells on every read, so the
    name -> tool lookup is built per call: at the shipped catalog that build
    (~4.8 us over 81 tools) is cheaper than any key sound enough to invalidate
    a tool re-registered under the same name (~11.5 us), and an unmemoized
    lookup cannot serve a replaced tool. What is memoized on this path is the
    catalog's word data (~1.9 ms to build), shared with the search path
    through ``catalog_words_memo`` and keyed so a warm catalog pays no sort.
    """

    @staticmethod
    def _tool(name: str):
        from fastmcp.tools.base import Tool

        return Tool.from_function(lambda: None, name=name)

    async def test_a_same_name_replacement_resolves_to_the_current_tool(self):
        """A tool re-registered under the same name with a new schema is the one resolution lands on."""
        from fastmcp.tools.base import Tool

        def old_profile() -> str:
            return "old"

        def new_profile(profile_id: str) -> str:
            return profile_id

        middleware = ts.CallToolShapeMiddleware(endpoints={"getProfile": ("GET", "/p")})
        original = Tool.from_function(old_profile, name="getProfile")
        await middleware._resolve_tool_name("getProfile", [original])
        replacement = Tool.from_function(new_profile, name="getProfile")
        resolved, target = await middleware._resolve_tool_name("getProfile", [replacement])
        assert resolved == "getProfile"
        assert target is replacement

    async def test_repeated_resolution_hands_back_the_current_entry_each_time(self):
        """Two reads of an unchanged catalog hand back that read's own entry, not a cached one."""
        middleware = ts.CallToolShapeMiddleware(endpoints={"getProfile": ("GET", "/profiles/{profile_id}")})
        first_read = [self._tool("getProfile"), self._tool("listProfiles")]
        _, first_target = await middleware._resolve_tool_name("getProfile", first_read)
        second_read = [self._tool("getProfile"), self._tool("listProfiles")]
        resolved, second_target = await middleware._resolve_tool_name("getProfile", second_read)
        assert resolved == "getProfile"
        assert second_target is second_read[0]
        assert second_target is not first_target

    def test_the_middleware_word_memo_pays_no_sorts_when_warm(self, monkeypatch):
        """The call path's word memo hits on an unchanged catalog without re-sorting the key."""
        from fastmcp.tools.base import Tool

        middleware = ts.CallToolShapeMiddleware(endpoints={})
        tools = [
            Tool.from_function(lambda: None, name="aTool"),
            Tool.from_function(lambda: None, name="bTool"),
        ]
        first = middleware._catalog_words(tools)
        sorts = 0
        real_sorted = sorted

        def counting_sorted(*args, **kwargs):
            nonlocal sorts
            sorts += 1
            return real_sorted(*args, **kwargs)

        monkeypatch.setattr("builtins.sorted", counting_sorted)
        for _ in range(3):
            assert middleware._catalog_words(list(tools)) is first
        assert sorts == 0
        assert middleware._catalog_words(tools[:1]) is not first
        assert sorts == 1


class TestAWriteOffTheRouteMapIsStillAWrite:
    """A tool the endpoint map does not carry is a write when its own annotations say so.

    ``generate_prefab_ui`` is not a spec route, so it has no HTTP method to read,
    and every name the map lacked was classified as ``GET``. A loose or
    ambiguous match therefore ran sandboxed code the caller never singled out,
    even though the tool is registered with ``read_only_hint=False``. For a name
    off the map the tool's own annotation decides; an annotation that reads
    (the three composite operations) still reads.
    """

    @staticmethod
    def _generator():
        from fastmcp.tools.base import Tool, ToolAnnotations

        return Tool.from_function(
            lambda code, data="": None,
            name="generate_prefab_ui",
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False),
        )

    async def test_a_loosely_matched_name_for_it_is_refused_not_run(self):
        """Same words, other order: the loose match lands on a write and is refused."""
        from fastmcp.exceptions import ToolError

        generator = self._generator()
        middleware = ts.CallToolShapeMiddleware(endpoints={"listProfiles": ("GET", "/profiles")})
        with pytest.raises(ToolError, match="generate_prefab_ui") as raised:
            await middleware._resolve_tool_name("ui_prefab_generate", [generator])
        assert "ui_prefab_generate" in str(raised.value)
        resolved, target = await middleware._resolve_tool_name("generate_prefab_ui", [generator])
        assert resolved == "generate_prefab_ui"
        assert target is generator

    async def test_a_multi_entry_answer_headed_by_it_is_refused_not_run(self):
        """Piping the answer into `name` must not reach the sandbox on a guess."""
        from fastmcp.exceptions import ToolError

        generator = self._generator()
        middleware = ts.CallToolShapeMiddleware(endpoints={"listProfiles": ("GET", "/profiles")})
        answer = [{"name": "generate_prefab_ui"}, {"name": "listProfiles"}]
        with pytest.raises(ToolError, match="generate_prefab_ui") as raised:
            await middleware._resolve_tool_name(answer, [generator])
        assert "write" in str(raised.value)

    async def test_a_non_endpoint_tool_annotated_read_only_still_reads(self):
        """The composites are off the map and marked read-only: they keep resolving loosely."""
        from fastmcp.tools.base import Tool, ToolAnnotations

        plot = Tool.from_function(
            lambda: None,
            name="plotAnalytics",
            annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True),
        )
        middleware = ts.CallToolShapeMiddleware(endpoints={"deleteProfile": ("DELETE", "/p")})
        resolved, target = await middleware._resolve_tool_name("analytics_plot", [plot])
        assert resolved == "plotAnalytics"
        assert target is plot


class TestAGetRouteAnnotatedAsAWriteIsStillAWrite:
    """A GET route in the endpoint map whose tool declares ``read_only_hint=False`` is a write.

    ``downloadLogs`` is a GET route that writes a CSV, so ``spec_tools`` sets
    ``read_only_hint=False`` on it. Reading the endpoint map first and
    returning on a GET hid that annotation from the loose-match gate.
    """

    @staticmethod
    def _download_logs():
        from fastmcp.tools.base import Tool, ToolAnnotations

        return Tool.from_function(
            lambda profile_id: None,
            name="downloadLogs",
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True),
        )

    async def test_a_loosely_matched_name_for_it_is_refused_not_run(self):
        from fastmcp.exceptions import ToolError

        tool = self._download_logs()
        middleware = ts.CallToolShapeMiddleware(endpoints={"downloadLogs": ("GET", "/profiles/{profile_id}/logs")})
        with pytest.raises(ToolError, match="downloadLogs"):
            await middleware._resolve_tool_name("logs_download", [tool])
        resolved, target = await middleware._resolve_tool_name("downloadLogs", [tool])
        assert resolved == "downloadLogs"
        assert target is tool

    def test_a_read_annotated_get_route_stays_a_read(self):
        from fastmcp.tools.base import Tool, ToolAnnotations

        from nextdns_mcp.constants import is_write_tool

        tool = Tool.from_function(
            lambda profile_id: None,
            name="getLogs",
            annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True),
        )
        assert is_write_tool("getLogs", {"getLogs": ("GET", "/profiles/{profile_id}/logs")}, tool) is False
        assert (
            is_write_tool(
                "downloadLogs", {"downloadLogs": ("GET", "/profiles/{profile_id}/logs")}, self._download_logs()
            )
            is True
        )


def test_the_fallback_sorts_a_write_off_the_map_with_the_writes():
    """The full-catalog answer keeps a sandbox-running tool off its head.

    The fallback sorts reads first using the endpoint map, and a name the map
    does not carry used to sort as a read whatever its annotations said.
    """
    import asyncio

    from fastmcp.tools.base import Tool, ToolAnnotations

    tools = [
        Tool.from_function(
            lambda code, data="": None,
            name="generate_prefab_ui",
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False),
        ),
        Tool.from_function(lambda: None, name="listProfiles"),
    ]
    transform = ts.build_search_transform("bm25", endpoints={"listProfiles": ("GET", "/profiles")})
    assert transform is not None

    async def main():
        ranked = [t.name for t in await transform._search(tools, "qxqv zzxj no such tool words")]
        assert ranked == ["listProfiles", "generate_prefab_ui"]

    asyncio.run(main())


def test_a_piped_answer_headed_by_generate_prefab_ui_is_refused_on_a_live_server(monkeypatch):
    """The exploit end to end: a search answer piped into call_tool must not run code.

    With generative UI on, ``generate_prefab_ui`` is in the catalog and is not a
    spec route. The multi-entry answer is what a client that pipes
    ``search_tools`` output into ``name`` sends, so the refusal has to come from
    the server, not from the caller choosing its entry.
    """
    import asyncio

    from fastmcp import Client

    monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
    monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "on")

    async def main():
        async with Client(build_mcp_server()) as client:
            result = await client.call_tool(
                "call_tool",
                {
                    "name": [{"name": "generate_prefab_ui"}, {"name": "listProfiles"}],
                    "arguments": {"code": "print(1)"},
                },
                raise_on_error=False,
            )
        assert result.is_error
        text = " ".join(getattr(block, "text", "") for block in (result.content or []))
        assert "generate_prefab_ui" in text
        assert "write" in text

    asyncio.run(main())


def test_a_double_wrapped_answer_headed_by_a_write_is_refused_on_a_live_server(monkeypatch):
    """The nesting exploit end to end: the write the caller buried never runs.

    ``[[{deleteProfile}, {getProfile}]]`` is what a client that wraps the whole
    answer an extra time sends. The base read it as one candidate and
    dispatched the write; at this head the answer is refused before dispatch.
    """
    import asyncio

    from fastmcp import Client

    monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")

    async def main():
        async with Client(build_mcp_server()) as client:
            result = await client.call_tool(
                "call_tool",
                {"name": [[{"name": "deleteProfile"}, {"name": "getProfile"}]], "arguments": {"profile_id": "x"}},
                raise_on_error=False,
            )
        assert result.is_error
        text = " ".join(getattr(block, "text", "") for block in (result.content or []))
        assert "deleteProfile" in text
        assert "getProfile" in text
        assert "write" in text

    asyncio.run(main())


class TestShapeRepairAnnouncesItself:
    """A re-targeted call says so on the payload and in the log (nemotron PRIN-5, qwen ARCH-5).

    Silent repair removes the caller's ability to notice a wrong discovery on a
    server that mutates NextDNS state: the executed name differs from the name
    sent, so the structured content carries `resolved_from` (what the caller
    actually sent, short) and the correction logs at WARNING, not INFO.
    """

    @pytest.fixture(autouse=True)
    def _server_env(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")

    async def test_a_normalised_name_is_annotated_on_the_payload_and_warned(self, caplog):
        import logging

        from fastmcp import Client

        with caplog.at_level(logging.WARNING, logger="nextdns_mcp.tool_search"):
            async with Client(build_mcp_server()) as client:
                result = await client.call_tool(
                    "call_tool", {"name": "get_denylist", "arguments": {"profile_id": "abc123"}}, raise_on_error=False
                )
        content = json.dumps(getattr(result, "structured_content", None) or {})
        assert "/profiles/abc123/denylist" in content, content
        assert (getattr(result, "structured_content", None) or {}).get("resolved_from") == "get_denylist"
        assert (getattr(result, "structured_content", None) or {}).get("resolved_name") == "getDenylist"
        wire_text = json.loads(result.content[0].text)
        assert wire_text == result.structured_content
        assert wire_text["resolved_from"] == "get_denylist"
        assert wire_text["resolved_name"] == "getDenylist"
        assert any(
            r.name == "nextdns_mcp.tool_search" and r.levelno == logging.WARNING and "once normalised" in r.getMessage()
            for r in caplog.records
        )

    async def test_a_plain_name_carries_no_annotation_and_no_warning(self, caplog):
        import logging

        from fastmcp import Client

        with caplog.at_level(logging.WARNING, logger="nextdns_mcp.tool_search"):
            async with Client(build_mcp_server()) as client:
                result = await client.call_tool(
                    "call_tool", {"name": "getDenylist", "arguments": {"profile_id": "abc123"}}, raise_on_error=False
                )
        assert "resolved_from" not in (getattr(result, "structured_content", None) or {})
        assert not [
            r for r in caplog.records if r.name.startswith("nextdns_mcp.tool_search") and r.levelno >= logging.WARNING
        ]

    async def test_a_lifted_argument_repair_logs_at_warning(self, caplog):
        import logging

        from fastmcp import Client

        with caplog.at_level(logging.WARNING, logger="nextdns_mcp.tool_search"):
            async with Client(build_mcp_server()) as client:
                await client.call_tool(
                    "call_tool", {"name": "getDenylist", "profile_id": "abc123"}, raise_on_error=False
                )
        assert any(
            r.name == "nextdns_mcp.tool_search" and r.levelno == logging.WARNING and "beside name" in r.getMessage()
            for r in caplog.records
        )

    async def test_a_search_answer_name_repair_logs_at_warning(self, caplog):
        import logging

        from fastmcp import Client

        with caplog.at_level(logging.WARNING, logger="nextdns_mcp.tool_search"):
            async with Client(build_mcp_server()) as client:
                found = await client.call_tool("search_tools", {"query": "list profiles"}, raise_on_error=False)
                await client.call_tool("call_tool", {"name": found.data[0], "arguments": {}}, raise_on_error=False)
        assert any(
            r.name == "nextdns_mcp.tool_search" and r.levelno == logging.WARNING and "top-ranked" in r.getMessage()
            for r in caplog.records
        )

    def test_a_non_dict_payload_passes_the_annotation_through_unchanged(self):
        from types import SimpleNamespace

        result = SimpleNamespace(structured_content=None)
        assert search_shape._annotate_resolved_from(result, "other", "realTool") is result
        assert search_shape._annotate_resolved_from(result, "realTool", "realTool") is result
        assert search_shape._annotate_resolved_from(result, "other", None) is result
        shaped = search_shape._annotate_resolved_from(
            SimpleNamespace(structured_content={"ok": True}), ["x"], "realTool"
        )
        assert shaped.structured_content["resolved_from"] == '["x"]'

    def test_the_wire_content_carries_the_resolution_and_preserves_meta_and_errors(self):
        from fastmcp.tools import ToolResult

        result = ToolResult(
            structured_content={"data": []},
            meta={"request_id": "req-2"},
            is_error=True,
        )
        shaped = search_shape._annotate_resolved_from(result, "get_denylist", "getDenylist")

        wire = shaped.to_mcp_result()
        assert wire.is_error is True
        assert wire.meta == {"request_id": "req-2"}
        assert json.loads(wire.content[0].text) == {
            "data": [],
            "resolved_from": "get_denylist",
            "resolved_name": "getDenylist",
        }

    def test_a_prefab_payload_keeps_its_wire_shape_and_gets_a_content_note(self):
        """The re-target is still announced, but not inside the renderer's document.

        A Prefab UI payload (``$prefab``) is the renderer's wire contract, not
        this server's response shape: ``resolved_from``/``resolved_name``
        injected there would be read as document content. The annotation moves
        to the result content, beside the tool's own answer.
        """
        import mcp.types
        from fastmcp.tools import ToolResult

        payload = {"$prefab": {"version": "0.3"}, "view": {}}
        result = ToolResult(content=[mcp.types.TextContent(type="text", text="Rendered")], structured_content=payload)
        shaped = search_shape._annotate_resolved_from(result, "overview_dashboard", "overviewDashboard")
        assert shaped.structured_content == payload
        note = shaped.content[-1]
        assert note.type == "text"
        assert "overviewDashboard" in note.text and "overview_dashboard" in note.text

    async def test_the_description_says_a_write_headed_answer_is_refused_not_run(self, monkeypatch):
        from fastmcp import Client

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        async with Client(build_mcp_server()) as client:
            described = {t.name: (t.description or "") for t in await client.list_tools()}
        call = " ".join(described["call_tool"].split()).casefold()
        assert "refused rather than executed" in call


class TestCatalogReadFailure:
    """A catalog that cannot be read must not break the call it was read to shape (MAINT-5)."""

    async def test_a_failing_catalog_read_still_lets_the_call_proceed(self):
        from types import SimpleNamespace

        def exploding_catalog(context):
            raise RuntimeError("catalog unavailable")

        transform = SimpleNamespace(get_tool_catalog=exploding_catalog)
        context = SimpleNamespace(fastmcp_context=object())
        assert await ts.CallToolShapeMiddleware(transform)._catalog(context) == ()


class TestFastMCPPrivateSurface:
    def test_overridden_private_methods_still_exist(self):
        import fastmcp
        from fastmcp.server.transforms.search import BM25SearchTransform

        for name in ("_search", "_make_search_tool", "_make_call_tool", "_render_results"):
            assert hasattr(BM25SearchTransform, name), name
        version = tuple(int(part) for part in re.findall(r"\d+", fastmcp.__version__)[:3])
        assert version >= (4, 1, 8), fastmcp.__version__


def test_a_loosely_matched_write_name_is_refused_with_the_catalog(monkeypatch):
    """A write runs only under its exact name: a loose match is refused, not run.

    Executing a write the caller never singled out is kept inside the reads:
    the refusal names what the words matched so the caller re-sends the exact
    name. The module's real helpers do the resolving — only the endpoint map
    is supplied, as the server wires it.
    """
    import asyncio

    from fastmcp.tools.base import Tool

    import nextdns_mcp.tool_search as ts

    tools = [Tool.from_function(lambda: None, name="deleteProfile")]
    middleware = ts.CallToolShapeMiddleware(endpoints={"deleteProfile": ("DELETE", "/profiles/{profile_id}")})

    async def main():
        with pytest.raises(ts.ToolError) as excinfo:
            await middleware._resolve_tool_name("profiles_delete", tools)
        message = str(excinfo.value)
        assert "'profiles_delete' is not a tool of this server" in message
        assert "deleteProfile takes" in message
        resolved, target = await middleware._resolve_tool_name("deleteProfile", tools)
        assert resolved == "deleteProfile"
        assert target is tools[0]

    asyncio.run(main())


def test_the_fallback_classifies_writes_from_the_endpoint_map():
    """The no-match fallback sorts reads first using the spec's own methods.

    The name-shape heuristic it replaces read every list* tool as a write, so
    a model that found nothing got a page of mutations. build_search_transform
    wires the route parse into the transform; the fallback answers with the
    GETs ahead of the writes.
    """
    import asyncio

    from fastmcp.tools.base import Tool

    import nextdns_mcp.tool_search as ts

    tools = [
        Tool.from_function(lambda: None, name="addToDenylist"),
        Tool.from_function(lambda: None, name="deleteProfile"),
        Tool.from_function(lambda: None, name="listProfiles"),
        Tool.from_function(lambda: None, name="listRewrites"),
    ]
    endpoints = {
        "addToDenylist": ("POST", "/profiles/{profile_id}/denylist"),
        "deleteProfile": ("DELETE", "/profiles/{profile_id}"),
        "listProfiles": ("GET", "/profiles"),
        "listRewrites": ("GET", "/profiles/{profile_id}/rewrites"),
    }
    transform = ts.build_search_transform("bm25", endpoints=endpoints)
    assert transform is not None
    assert transform._endpoints == endpoints

    async def main():
        ranked = [t.name for t in await transform._search(tools, "qxqv zzxj no such tool words")]
        assert ranked.index("listProfiles") < ranked.index("addToDenylist")
        assert ranked.index("listProfiles") < ranked.index("deleteProfile")
        assert ranked.index("listRewrites") < ranked.index("addToDenylist")
        assert ranked.index("listRewrites") < ranked.index("deleteProfile")

    asyncio.run(main())


def test_the_fallback_reads_a_name_off_the_map_like_the_composites():
    """A name the map does not carry (plotAnalytics, dohLookup) sorts as a read."""
    import asyncio

    from fastmcp.tools.base import Tool

    import nextdns_mcp.tool_search as ts

    tools = [
        Tool.from_function(lambda: None, name="addToDenylist"),
        Tool.from_function(lambda: None, name="dohLookup"),
        Tool.from_function(lambda: None, name="plotAnalytics"),
    ]
    transform = ts.build_search_transform(
        "bm25", endpoints={"addToDenylist": ("POST", "/profiles/{profile_id}/denylist")}
    )
    assert transform is not None

    async def main():
        ranked = [t.name for t in await transform._search(tools, "qxqv zzxj no such tool words")]
        assert ranked.index("dohLookup") < ranked.index("addToDenylist")
        assert ranked.index("plotAnalytics") < ranked.index("addToDenylist")

    asyncio.run(main())


class TestQueryLengthCap:
    """Regression: the scope-strip regex backtracks quadratically on unbounded
    queries (measured: 8 KB ~1.4 s, 64 KB ~88 s, synchronously on every search).
    The query is capped at ``MAX_SEARCH_QUERY_CHARS`` before any scoring runs."""

    @pytest.mark.asyncio
    async def test_a_huge_query_scores_like_its_capped_prefix(self, monkeypatch):
        from fastmcp import Client

        from nextdns_mcp.server import build_mcp_server

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        server = build_mcp_server()
        huge = "profiles settings privacy " + "z" * 100_000
        async with Client(server) as client:
            big = await client.call_tool("search_tools", {"query": huge}, raise_on_error=False)
            capped = await client.call_tool(
                "search_tools", {"query": huge[: ts.MAX_SEARCH_QUERY_CHARS]}, raise_on_error=False
            )
        assert [t.get("name") for t in big.data] == [t.get("name") for t in capped.data]


class TestAnalyticsBM25RankingContract:
    """Regression test: raw analytics queries must rank getAnalytics* #1 ahead of overviewDashboard."""

    @pytest.mark.asyncio
    async def test_raw_analytics_queries_rank_endpoint_tools_first(self, monkeypatch):
        from fastmcp import Client

        from nextdns_mcp.server import build_mcp_server

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        server = build_mcp_server()

        async with Client(server) as client:
            cases = [
                ("aggregate analytics domains", "getAnalyticsDomains"),
                ("analytics reasons", "getAnalyticsReasons"),
                ("analytics devices", "getAnalyticsDevices"),
            ]
            for query, expected_first in cases:
                res = await client.call_tool("search_tools", {"query": query})
                results = (res.structured_content or {}).get("result", [])
                assert results, f"No search results for query {query!r}"
                assert results[0]["name"] == expected_first, (
                    f"For query {query!r}, expected #1 to be {expected_first}, got {results[0]['name']}"
                )

            dash_res = await client.call_tool("search_tools", {"query": "show me a dashboard of my account"})
            dash_results = (dash_res.structured_content or {}).get("result", [])
            assert dash_results[0]["name"] == "overviewDashboard"


class TestSeparatedRankingBoosts:
    """Ranking boosts fold their plurals and stay apart from pure tool name words.

    Boost words used to be injected straight into ``CatalogWords.names`` with
    unfolded plurals: the plurals never matched ``comparable_words(query)``,
    and ``profile/get`` no longer equalled ``getProfile``'s name-word set when
    the catalog memo was supplied to ``call_tool`` name resolution.
    """

    @staticmethod
    def _tools():
        from fastmcp.tools.base import Tool

        return [
            Tool.from_function(lambda: None, name="overviewDashboard"),
            Tool.from_function(lambda: None, name="getSettings"),
            Tool.from_function(lambda: None, name="getProfile"),
            Tool.from_function(lambda: None, name="listProfiles"),
            Tool.from_function(lambda: None, name="getLogs"),
        ]

    @pytest.fixture(autouse=True)
    def _server_env(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")

    def test_dashboard_boost_tokens_derive_from_the_published_sections(self):
        from nextdns_mcp import tool_search_rank as rank
        from nextdns_mcp.tools.dashboard.constants import DASHBOARD_SECTIONS

        catalog = rank.catalog_words_for(self._tools())
        dashboard_boosts = catalog.boosts["overviewDashboard"]
        for section in DASHBOARD_SECTIONS:
            if section != "all":
                assert rank.comparable_words(section) <= dashboard_boosts
        assert "all" not in dashboard_boosts
        for unfolded in ("domains", "reasons", "devices", "countries", "settings", "details"):
            assert all(unfolded not in words for words in catalog.boosts.values())

    def test_pure_name_words_stay_separate_from_ranking_boosts(self):
        from nextdns_mcp import tool_search_rank as rank

        tools = self._tools()
        catalog = rank.catalog_words_for(tools)
        assert catalog.names["getProfile"] == {"get", "profile"}
        assert catalog.names["getSettings"] == {"get", "setting"}
        assert catalog.names["overviewDashboard"] == {"overview", "dashboard"}
        assert catalog.boosts["getProfile"] == {"detail"}
        assert catalog.boosts["getSettings"] == {"general", "setting"}
        assert "detail" in catalog.scoring_names["getProfile"]
        # An explicit boost set also applies when no catalog memo is supplied.
        ranked = rank.rank_by_name_overlap(tools, "profile details")
        assert ranked[0].name == "getProfile"
        # And when a memoized catalog carries the boosts.
        ranked = rank.rank_by_name_overlap(tools, "profile details", catalog=rank.catalog_words_for(tools))
        assert ranked[0].name == "getProfile"

    def test_supplying_a_memoized_name_map_alone_keeps_the_boosts(self):
        from nextdns_mcp import tool_search_rank as rank

        tools = self._tools()
        memo = rank.catalog_words_memo(rank.CatalogWordMemos(), tools)
        # The memoized catalog carries the boosts, so ranking still sees them.
        assert rank.rank_by_name_overlap(tools, "profile details", catalog=memo)[0].name == "getProfile"

    def test_a_boost_word_also_carried_in_vocabulary_counts_once(self):
        from typing import Literal

        from fastmcp.tools.base import Tool

        from nextdns_mcp import tool_search_rank as rank

        def dashboard(section: Literal["overview", "reasons"] = "overview") -> None:
            return None

        tools = [
            Tool.from_function(dashboard, name="overviewDashboard"),
            Tool.from_function(lambda: None, name="getAnalyticsReasons"),
        ]
        ranked = rank.rank_by_name_overlap(tools, "analytics reasons")
        assert [tool.name for tool in ranked] == ["getAnalyticsReasons", "overviewDashboard"]
        # One vocabulary hit, zero boost hits: a section word never doubles up.
        catalog = rank.catalog_words_for(tools)
        assert (
            rank._words_score(
                {"reason"}, {"overview", "dashboard"}, {"reason"}, "overview", catalog, boost_words={"reason"}
            )
            == 1
        )

    def test_memoized_constants_skip_rebuilding_scoring_names(self, monkeypatch):
        from nextdns_mcp import tool_search_rank as rank

        tools = self._tools()
        catalog = rank.catalog_words_for(tools)

        def fail_build(*_args, **_kwargs):
            raise AssertionError("catalog rebuilt on warm path")

        monkeypatch.setattr(rank, "catalog_words_for", fail_build)
        # Warm path: the catalog already carries its words, so no rebuild.
        scorer = rank.word_scorer({"detail"}, catalog)
        assert scorer("getProfile") > 0

    @pytest.mark.parametrize(
        ("typed", "expected"),
        [
            ("profile/get", "getProfile"),
            ("settings/get", "getSettings"),
            ("dashboard/overview", "overviewDashboard"),
        ],
    )
    async def test_word_order_names_resolve_with_the_catalog_memo(self, typed, expected):
        from nextdns_mcp import tool_search_rank as rank

        tools = self._tools()
        names = [tool.name for tool in tools]
        memo = rank.catalog_words_memo(rank.CatalogWordMemos(), tools)
        assert search_shape._match_tool_name(typed, names, memo) == expected

        class _Transform:
            async def get_tool_catalog(self, context):
                return list(tools)

        endpoints = {
            "getProfile": ("GET", "/profiles/{profile_id}"),
            "getSettings": ("GET", "/profiles/{profile_id}/settings"),
        }
        middleware = ts.CallToolShapeMiddleware(transform=_Transform(), endpoints=endpoints)
        resolved, target = await middleware._resolve_tool_name(typed, tools)
        assert resolved == expected
        assert target is not None and target.name == expected

    async def test_profile_details_ranks_get_profile_first(self):
        from fastmcp import Client
        from fastmcp.tools.base import Tool

        from nextdns_mcp.tool_search_rank import rank_by_name_overlap

        stub_tools = [
            Tool.from_function(lambda: None, name="createProfile"),
            Tool.from_function(lambda: None, name="deleteProfile"),
            Tool.from_function(lambda: None, name="getProfile"),
        ]
        assert rank_by_name_overlap(stub_tools, "profile details")[0].name == "getProfile"

        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": "profile details"})
        assert found.data[0]["name"] == "getProfile"

    @pytest.mark.parametrize(
        "query",
        [
            "dashboard devices",
            "dashboard reasons",
            "dashboard countries",
            "blocked domains dashboard",
            "root domains dashboard",
        ],
    )
    async def test_plural_dashboard_section_queries_rank_the_dashboard_first(self, query):
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": query})
        assert found.data[0]["name"] == "overviewDashboard"

    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("list all devices", "getAnalyticsDevices"),
            ("all profiles", "listProfiles"),
        ],
    )
    async def test_the_aggregate_section_word_does_not_hijack_quantifier_queries(self, query, expected):
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": query})
        assert found.data[0]["name"] == expected

    async def test_profile_get_executes_the_resolved_profile_tool(self):
        from fastmcp import Client

        async with Client(build_mcp_server()) as client:
            result = await client.call_tool(
                "call_tool", {"name": "profile/get", "arguments": {"profile_id": "abc123"}}, raise_on_error=False
            )
        content = json.dumps(getattr(result, "structured_content", None) or {})
        assert "/profiles/abc123" in content, content
        assert (result.structured_content or {}).get("resolved_name") == "getProfile"
