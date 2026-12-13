"""What the server says about itself in the MCP ``initialize`` handshake.

``instructions`` is the one text every client puts in front of the model before the
first tool call, so it is contract, not decoration: it has to describe the catalog the
server actually publishes, stay true whichever size that catalog is, and never drift
into coaching a particular client or instructing a model how to behave. One directive
is the exception: with progressive disclosure on, the instructions tell the caller to
search for the exact tool name and schema before calling. #919 shipped that directive
together with raising ``ADVERTISE_CATALOG_MAX_TOOLS`` from 12 to 1000 so all 81 shipped
tool names are advertised, after both measured 100/100 in live-model sweeps.

SPDX-License-Identifier: MIT
"""

from nextdns_mcp.catalog import composite_tool_names
from nextdns_mcp.spec_routes import spec_tool_names
from nextdns_mcp.usage import ADVERTISE_CATALOG_MAX_TOOLS, server_instructions


class TestInstructionsDescribeThePublishedSurface:
    def test_one_tool_per_endpoint_and_no_operation_to_choose(self):
        """The first thing a caller needs is that the name is the whole decision."""
        text = server_instructions("off")
        assert "one tool per endpoint" in text
        assert "no operation to choose" in text

    def test_the_two_local_operations_are_named(self):
        """Charting and DoH resolution have no endpoint, so nothing else says they exist."""
        text = server_instructions("off")
        assert "plotAnalytics" in text
        assert "dohLookup" in text

    def test_failure_is_described_as_the_contract_it_is(self):
        text = server_instructions("off")
        assert "error `code`" in text
        assert "hint" in text

    def test_the_shape_of_a_call_is_described(self):
        """`profile_id` plus the endpoint's own fields is what a caller has to get right."""
        text = server_instructions("off")
        assert "profile_id" in text


class TestCatalogSizeDecidesWhatIsAdvertised:
    """Naming the catalog is a cost judgement, and the cost flips with its size."""

    def test_off_mode_names_no_search_hop(self):
        text = server_instructions("off", ["getProfile"])
        assert "search_tools" not in text

    def test_a_small_catalog_is_named_in_full(self):
        names = ["getProfile", "listProfiles", "addToDenylist"]
        text = server_instructions("bm25", names)
        for name in names:
            assert f"`{name}`" in text, f"{name} should be named where `call_tool` can use it"
        assert "search_tools" in text

    def test_a_large_catalog_points_at_search_instead_of_naming_tools(self):
        names = [f"tool{i}" for i in range(1001)]
        text = server_instructions("bm25", names)
        assert "does not advertise tool names" in text
        assert "tool0" not in text

    def test_an_unknown_catalog_size_does_not_guess(self):
        """No names means nothing to advertise, not an empty catalog to state."""
        text = server_instructions("bm25", [])
        assert "does not advertise tool names" in text

    def test_the_boundary_is_1000_tools_named_and_1001_not_named(self):
        """Pin the shipped threshold in literals: 1000 tools named, 1001 not named."""
        at_limit = [f"tool{i}" for i in range(1000)]
        over_limit = [*at_limit, "one_more"]
        assert "`tool0`" in server_instructions("bm25", at_limit)
        assert "tool0" not in server_instructions("bm25", over_limit)

    def test_the_limit_covers_the_shipped_81_tool_catalog(self):
        """78 OpenAPI operations plus 3 composite tools must all be named under disclosure."""
        shipped_catalog = [*spec_tool_names(), *composite_tool_names()]
        assert len(shipped_catalog) == 81
        assert ADVERTISE_CATALOG_MAX_TOOLS >= len(shipped_catalog)
        text = server_instructions("bm25", shipped_catalog)
        for name in shipped_catalog:
            assert f"`{name}`" in text, f"{name} should be named in the shipped catalog"


class TestInstructionsStayTheServersBusiness:
    def test_no_client_or_tool_names_in_the_instructions(self):
        blob = " ".join(server_instructions(mode, ["getProfile"]) for mode in ("off", "bm25", "regex")).casefold()
        for marker in ("opencode", "claude", "code mode", "getdenylist", "listprofiles"):
            assert marker not in blob, f"instructions mention {marker!r}"

    def test_no_behaviour_instructions(self):
        """Only the #919 search-first directive is present; client coaching is not.

        With progressive disclosure on, the instructions direct the caller to
        search for the exact tool name and schema before calling. Beyond that one
        directive, a particular caller's failure mode — a line like "never guess a
        name" or "do not undo your own writes" — or a client name does not belong
        in a protocol field every client receives.
        """
        off_blob = server_instructions("off").casefold()
        disclosure_blob = " ".join(server_instructions(mode) for mode in ("bm25", "regex")).casefold()
        assert "must first call" in disclosure_blob
        assert "always search first" in disclosure_blob
        assert "must first call" not in off_blob
        for blob in (off_blob, disclosure_blob):
            for marker in (
                "opencode",
                "claude",
                "code mode",
                "do not undo your own writes",
                "you should",
                "never guess",
                "do not",
                "instead of repeating",
                "must not",
            ):
                assert marker not in blob, f"instructions instruct behaviour with {marker!r}"
