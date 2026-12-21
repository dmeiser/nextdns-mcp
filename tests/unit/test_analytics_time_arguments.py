"""Analytics time and partials arguments are read as the caller means them.

Three live runs show the same loop: ``from_time=-86400`` is an absolute Unix
timestamp (1969), so the endpoint answers 200 with no rows and the model varies
the interval instead of the range - ~40 calls, no error to act on. ``now-1d``
answers 400 "`from` must be number". ``partials=false`` answers 400 enum that
names no allowed values. Each was checked against the live API.

Two paths reach those endpoints now: ``plotAnalytics``, which builds the series
query itself, and the generated ``;series`` tools, which pass the caller's
arguments through. Both are covered here, because both have to end up sending the
spellings the API reads.

SPDX-License-Identifier: MIT
"""

import math

import pytest
from fastmcp import Client

from nextdns_mcp import spec_tools
from nextdns_mcp.server import build_mcp_server
from nextdns_mcp.utils import _query_bool, normalize_partials, normalize_time_value


class TestTimeValues:
    @pytest.mark.parametrize(
        ("given", "expected"),
        [
            (-86400, "-86400s"),
            (-1, "-1s"),
            # The API accepts only whole-second offsets: a fractional offset is
            # truncated toward zero, not emitted as "-86400.5s" which it rejects.
            (-86400.5, "-86400s"),
            (-0.5, "now"),
            ("-86400", "-86400s"),
            ("now-1d", "-1d"),
            ("now - 7d", "-7d"),
            # ``NOW_OFFSET_RE`` allows any whitespace before the unit letter, so
            # the rewrite strips all of it; a tab used to survive as "-1\td" (issue #979).
            ("now - 1\td", "-1d"),
            ("now - 1\n d", "-1d"),
            ("NOW-30m", "-30m"),
            ("NOW-1d", "-1d"),
            ("NOW", "now"),
            ("now", "now"),
        ],
    )
    def test_a_shape_the_api_refuses_is_rewritten(self, given, expected):
        assert normalize_time_value(given) == expected

    @pytest.mark.parametrize(
        "given",
        ["NOW-1D", "now-1M", "now-1D", "Now-2H"],
    )
    def test_uppercase_unit_letters_are_not_rewritten(self, given):
        assert normalize_time_value(given) == given

    @pytest.mark.parametrize(
        "given",
        ["-1d", "-1y", "1761500000", 1761500000, "2024-01-01T00:00:00Z", "now", None, True, "yesterday"],
    )
    def test_a_shape_the_api_accepts_is_left_alone(self, given):
        assert normalize_time_value(given) == given

    @pytest.mark.parametrize(
        ("given", "expected"),
        [
            (float("nan"), float("nan")),
            (float("inf"), float("inf")),
            (float("-inf"), "-infs"),
        ],
    )
    def test_a_non_finite_float_is_not_handed_to_int(self, given, expected):
        """int() on NaN/Infinity raises inside the tool call, so they keep their old spelling.

        Both values survive Python's JSON decoder; the pre-existing behaviour
        (NaN unchanged, -Infinity as an offset string upstream refuses) is
        preserved exactly, and no exception escapes.
        """
        result = normalize_time_value(given)
        if isinstance(expected, float) and math.isnan(expected):
            assert math.isnan(result)
        else:
            assert result == expected


class TestPartials:
    @pytest.mark.parametrize(
        ("given", "expected"), [("false", "none"), ("true", "all"), ("none", "none"), ("ALL", "all")]
    )
    def test_a_boolean_becomes_the_value_it_means(self, given, expected):
        assert normalize_partials(given) == expected

    def test_anything_else_is_left_for_the_tool_to_name(self):
        assert normalize_partials("sometimes") == "sometimes"
        assert normalize_partials(None) is None


class TestQueryBooleans:
    """The analytics endpoints read `true`/`false`; a raw Python bool would go
    out as True/False and be refused, so the query builder renders it first."""

    @pytest.mark.parametrize(("given", "expected"), [(True, "true"), (False, "false")])
    def test_a_boolean_is_sent_in_the_spelling_the_api_reads(self, given, expected):
        assert _query_bool(given) == expected

    @pytest.mark.parametrize("given", ["all", 3600, 3600.5, None])
    def test_every_other_value_passes_through_unchanged(self, given):
        assert _query_bool(given) is given


class TestTheToolsSaySoThemselves:
    """The caller is told in the schema, and the two spellings the API misreads are fixed.

    The grouped tool used to fill in a default window for a series request that named
    none. The spec says ``from`` is required for every ``;series`` endpoint, so the
    generated tool publishes it as required and the caller names it — which is what
    these tests check on the published schema, together with what reaches the wire for
    the spellings upstream reads wrongly.
    """

    @pytest.fixture(autouse=True)
    def _server_env(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")

    @pytest.fixture
    def sent(self, monkeypatch):
        """Capture the query parameters the generated tool puts on the wire."""
        captured: dict = {}

        async def fake(method, url, params=None, json_body=None, **extra):
            captured["url"] = url
            captured["params"] = params or {}
            return {"data": []}

        monkeypatch.setattr(spec_tools, "api_request_payload", fake)
        return captured

    async def _call(self, tool: str, arguments: dict) -> dict:
        async with Client(build_mcp_server()) as client:
            result = await client.call_tool(tool, arguments, raise_on_error=False)
        return getattr(result, "structured_content", None) or {}

    def test_the_series_endpoint_demands_a_start_time_and_the_aggregate_does_not(self):
        """``from`` is required upstream for series and optional for aggregates.

        The document once published one shared ``From`` component, so it could
        state only one of these truths. Probed live 2026-11-02: an aggregate
        without ``from`` answers 200 (the window defaults to the last day),
        while ``;series`` answers 400 naming the parameter
        (``{"code":"required","source":{"parameter":"from"}}``). Publishing
        it optional for series turned a working call into a guaranteed 400,
        so the series operations now carry a required ``SeriesFrom`` and the
        aggregates keep the optional ``From``. The description still names
        the relative spelling so a caller who wants the last day writes -1d.
        """
        routes = {route.operation_id: route for route in spec_tools.spec_routes()}
        series = routes["getAnalyticsEncryptionSeries"].flat_param_schema
        aggregate = routes["getAnalyticsEncryption"].flat_param_schema
        assert "from" in (series.get("required") or [])
        assert "from" not in (aggregate.get("required") or [])
        window = series["properties"]["from"]["description"]
        assert "last day" in window

    def test_the_window_argument_names_the_relative_spelling(self):
        """ "Last day" has no absolute spelling, so the offset has to be written down.

        A caller told only about timestamps answers a request for the last day by
        asking for timestamps instead of acting.
        """
        series = next(
            route for route in spec_tools.spec_routes() if route.operation_id == "getAnalyticsEncryptionSeries"
        )
        window = series.flat_param_schema["properties"]["from"]["description"]
        assert "-1d" in window
        assert "epoch seconds" in window

    @pytest.mark.asyncio
    async def test_a_window_the_caller_named_is_left_alone(self, sent):
        await self._call(
            "getAnalyticsEncryptionSeries",
            {"profile_id": "aa11aa", "from": "-7d", "interval": 3600},
        )
        assert sent["url"].endswith("/analytics/encryption;series")
        assert sent["params"]["from"] == "-7d"

    @pytest.mark.asyncio
    async def test_a_bare_negative_window_is_not_sent_as_1969(self, sent):
        """``from=-86400`` is an offset, and upstream reads the number as 1969.

        It answers 200 with no rows, so there is no error to act on: across three
        live runs a model retried that call about 40 times.
        """
        await self._call(
            "getAnalyticsEncryptionSeries",
            {"profile_id": "aa11aa", "from": -86400, "interval": 3600},
        )
        assert sent["params"]["from"] == "-86400s"

    @pytest.mark.asyncio
    async def test_the_grafana_spelling_is_sent_in_the_spelling_the_api_uses(self, sent):
        await self._call(
            "getAnalyticsEncryptionSeries",
            {"profile_id": "aa11aa", "from": "now-1d", "interval": 3600},
        )
        assert sent["params"]["from"] == "-1d"

    @pytest.mark.asyncio
    async def test_a_boolean_partials_is_sent_as_the_value_it_means(self, sent):
        """``partials=false`` answered 400 with an enum naming no allowed values."""
        await self._call(
            "getAnalyticsEncryptionSeries",
            {"profile_id": "aa11aa", "from": "-1d", "interval": 3600, "partials": False},
        )
        assert sent["params"]["partials"] == "none"

    @pytest.mark.asyncio
    async def test_a_negative_range_is_not_read_as_1969(self):
        """The old behaviour: the budget error, or 200 with no rows, and nothing to correct."""
        payload = await self._call(
            "plotAnalytics", {"metric": "ips", "profile_id": "aa11aa", "from_time": -86400, "to_time": "now"}
        )
        error = str(payload.get("error", ""))
        assert "more than the 2000-point series budget" not in error
        assert "Requested range spans" not in error

    @pytest.mark.asyncio
    async def test_an_overflowing_negative_offset_is_a_typed_refusal_not_a_crash(self):
        """An overflowing decimal string coerces to float("-inf") in the middleware.

        int(-inf) raises OverflowError, so a naive truncation crashes the tool
        instead of refusing. The non-finite value must pass through to the
        schema/budget checks, which answer with the typed invalid_argument.
        """
        payload = await self._call(
            "getAnalyticsEncryptionSeries",
            {"profile_id": "aa11aa", "from": "-" + "9" * 310 + ".0", "interval": 3600},
        )
        assert payload.get("code") == "invalid_argument", payload

    @pytest.mark.asyncio
    async def test_an_unknown_partials_names_the_values_that_work(self):
        payload = await self._call("plotAnalytics", {"metric": "ips", "profile_id": "aa11aa", "partials": "sometimes"})
        error = str(payload.get("error", ""))
        assert "partials must be one of: none, all" in error

    @pytest.mark.asyncio
    async def test_plot_analytics_publishes_no_limit_and_a_boolean_partials(self):
        """The schema says what the code does: no dead ``limit``, and ``partials`` takes a bool."""
        async with Client(build_mcp_server()) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        properties = tools["plotAnalytics"].input_schema["properties"]
        assert "limit" not in properties
        partials_types = {branch.get("type") for branch in properties["partials"].get("anyOf", [])}
        assert {"string", "boolean"} <= partials_types

    @pytest.mark.asyncio
    async def test_from_and_to_on_the_plot_tool_name_the_time_spellings(self):
        """``from``/``to`` are stripped, and the hint says this tool spells them ``from_time``/``to_time``.

        The generated series tools own ``from``/``to``, so the cross-tool owner
        index can only give generic advice; the alias is the correction the
        caller needs (issue #787). ``interval=30`` keeps the call off the
        network: the tool refuses it before any request.
        """
        payload = await self._call(
            "plotAnalytics",
            {"metric": "status", "profile_id": "aa11aa", "interval": 30, "from": "-1d", "to": "now"},
        )
        assert payload.get("code") == "invalid_argument"
        assert payload.get("ignored_arguments") == ["from", "to"]
        hint = payload.get("ignored_arguments_hint", "")
        assert "from_time" in hint
        assert "to_time" in hint
