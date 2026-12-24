"""Unit tests for the server-side call log (nextdns_mcp.call_log).

The log is the server's own account of which tools it executed, so a harness
can tell "the model read it" from "the model did nothing and the state was
already right" — something a REST read-back cannot distinguish.

Every published tool is generated from the OpenAPI document and bound to one
endpoint, so a record carries ``endpoint`` ("METHOD /path/template") and its
``write`` flag comes from the HTTP method: ``POST /profiles/{profile_id}/denylist``
changed state whatever the tool was called.

SPDX-License-Identifier: MIT
"""

import contextlib
import json
import os
import stat
from typing import ClassVar

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from nextdns_mcp import call_log
from nextdns_mcp.call_log import (
    CALL_LOG_ENV,
    CallLogMiddleware,
    call_log_path,
    get_call_log,
    result_error,
)
from nextdns_mcp.call_log.store import append_row
from nextdns_mcp.constants import is_write_operation
from nextdns_mcp.server import build_mcp_server


def _rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class TestCallLogConfig:
    def test_unset_env_means_no_log(self, monkeypatch):
        monkeypatch.delenv(CALL_LOG_ENV, raising=False)
        assert call_log_path() == ""
        assert get_call_log() == []

    def test_get_call_log_tolerates_missing_and_malformed(self, monkeypatch, tmp_path):
        path = tmp_path / "calls.jsonl"
        monkeypatch.setenv(CALL_LOG_ENV, str(path))
        assert get_call_log() == []
        path.write_text('{"tool": "x"}\nnot json\n\n[]\n', encoding="utf-8")
        assert get_call_log() == [{"tool": "x"}]

    def test_get_call_log_skips_non_utf8_lines(self, monkeypatch, tmp_path):
        """A corrupt byte sequence skips its line instead of raising ``UnicodeDecodeError``.

        ``errors="replace"`` would turn corrupt bytes inside a JSON string into
        U+FFFD and keep the row; a log reader must drop a non-UTF-8 line whole.
        """
        path = tmp_path / "calls.jsonl"
        monkeypatch.setenv(CALL_LOG_ENV, str(path))
        path.write_bytes(b'{"tool": "before"}\n\xff\xfe\n{"tool": "br\xffoken"}\n{"tool": "after"}\n')
        assert get_call_log() == [{"tool": "before"}, {"tool": "after"}]


class TestResultError:
    class _R:
        def __init__(self, is_error=False, structured=None):
            self.is_error = is_error
            self.structured_content = structured

    def test_error_payload_counts_as_failure(self):
        assert result_error(self._R(structured={"code": "notFound", "error": "notFound"})) == "notFound"

    @pytest.mark.parametrize(
        "structured",
        [
            pytest.param({"error": "an answer about a domain named error"}, id="no-code-error-key-is-data"),
            pytest.param({"code": "partial", "error": "truncated", "data": []}, id="data-wins-over-a-code"),
        ],
    )
    def test_non_failure_error_fields_are_not_logged_as_errors(self, structured):
        assert result_error(self._R(structured=structured)) == ""

    def test_non_failure_error_field_with_raised_error_still_reports_failure(self):
        res = self._R(is_error=True, structured={"error": "an answer about a domain named error"})
        assert result_error(res) == "tool reported an error"

    def test_raised_error_counts_as_failure(self):
        assert result_error(self._R(is_error=True)) == "tool reported an error"

    def test_success_has_no_error(self):
        assert result_error(self._R(structured={"data": []})) == ""

    def test_keyword_caller_passes_the_public_parameter_name(self):
        assert result_error(res=self._R(is_error=True)) == "tool reported an error"


class TestEndpointRecord:
    """A generated tool has no ``operation`` argument, so the endpoint is the record.

    The tool body decides the request itself, so the tool name alone cannot say
    what the server sent upstream — and a harness scores a read on this record.
    The binding registered at startup (``call_log.register_endpoint``) is what
    makes the record verifiable, and the HTTP method is what makes it a write.
    """

    @pytest.mark.asyncio
    async def test_a_generated_record_names_the_endpoint_it_executed(self, monkeypatch, tmp_path):
        """The endpoint line is the record: a read leaves no trace in the API.

        No readable profile is configured, so the ACL layer answers locally
        without raising, and the log has to record that as a failure — a record
        that called it a success would let a harness believe a read happened
        that never left the process.
        """
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        path = tmp_path / "calls.jsonl"
        monkeypatch.setenv(CALL_LOG_ENV, str(path))

        async with Client(build_mcp_server()) as client:
            await client.call_tool("getDenylist", {"profile_id": "abc123"}, raise_on_error=False)

        rows = _rows(path)
        assert rows[0]["tool"] == "getDenylist"
        assert rows[0]["endpoint"] == "GET /profiles/{profile_id}/denylist"
        assert rows[0]["profile_id"] == "abc123"
        assert "profile_id" in rows[0]["args"]
        assert rows[0]["ok"] is False
        assert rows[0]["error"]
        assert rows[0]["error"] in rows[0]["result"]

    @pytest.mark.asyncio
    async def test_a_write_is_derived_from_the_method_not_the_name(self, monkeypatch, tmp_path):
        """`addToDenylist` reads like a name, `POST` is the fact: state changed.

        A harness rejects later writes after a mutation it can see; on this
        surface the only way it can see one is the method of the endpoint that
        ran, so the POST has to be the write and the GET beside it not.
        """
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        path = tmp_path / "calls.jsonl"
        monkeypatch.setenv(CALL_LOG_ENV, str(path))

        async with Client(build_mcp_server()) as client:
            await client.call_tool("addToDenylist", {"profile_id": "abc123", "id": "example.com"}, raise_on_error=False)
            await client.call_tool("getDenylist", {"profile_id": "abc123"}, raise_on_error=False)

        rows = _rows(path)
        assert [r["write"] for r in rows] == [True, False]
        assert rows[0]["endpoint"] == "POST /profiles/{profile_id}/denylist"
        assert is_write_operation("POST") and not is_write_operation("GET")


class TestProfileIdColumn:
    """The profile column says which profile the call ran against, or nothing.

    A composite tool (plotAnalytics, the dashboard tools, dohLookup) passes
    ``profile_id: None`` when the call needs no profile. ``str()`` of that is
    the four-character string ``"None"``, which reads back as a real profile
    id, so an absent profile keeps the empty string an omitted key already gives.
    """

    class _R:
        is_error = False
        structured_content = None

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ({"profile_id": None}, ""),
            ({}, ""),
            ({"profile_id": "abc123"}, "abc123"),
            ({"profile_id": 7}, "7"),
        ],
    )
    def test_an_absent_profile_never_reads_as_the_id_None(self, arguments, expected):
        row = CallLogMiddleware(path="")._record_row("dohLookup", arguments, True, "", self._R())
        assert row["profile_id"] == expected


class TestLoggingIsOffUnlessConfigured:
    """No path means no record, and no record means no file.

    The middleware is installed either way, so the switch has to be in the writer:
    a server run without NEXTDNS_CALL_LOG must not create anything, and must not
    change what a call returns.
    """

    @pytest.mark.asyncio
    async def test_a_call_without_a_log_path_writes_nothing(self, monkeypatch, tmp_path):
        monkeypatch.delenv(CALL_LOG_ENV, raising=False)
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")

        async with Client(build_mcp_server()) as client:
            result = await client.call_tool("getDenylist", {"profile_id": "abc123"}, raise_on_error=False)

        assert list(tmp_path.iterdir()) == []
        assert (result.structured_content or {})["code"]

    async def test_a_middleware_built_without_a_path_writes_nothing(self, tmp_path):
        """The install site checks the path, and the writer does not take its word for it.

        A middleware constructed with an empty path must not try to open "" — that
        would log an OSError that reads like a failed call when nothing failed. The
        call still returns whatever the tool returned.
        """
        from types import SimpleNamespace

        middleware = CallLogMiddleware("")
        sentinel = object()

        async def call_next(context):
            return sentinel

        context = SimpleNamespace(message=SimpleNamespace(name="getDenylist", arguments={"profile_id": "abc123"}))
        assert await middleware.on_call_tool(context, call_next) is sentinel
        assert list(tmp_path.iterdir()) == []


class TestALocalOperationHasNoEndpoint:
    """``plotAnalytics`` renders a chart, so there is no endpoint to record.

    Every generated tool is bound to one, and the record's ``write`` flag comes from
    that binding. A local operation has none, so it must record as a read: the
    harness's pass rule rejects a state-changing call after the expected one, and a
    chart changes nothing in the account.
    """

    @pytest.mark.asyncio
    async def test_a_chart_records_no_endpoint_and_is_not_a_write(self, monkeypatch, tmp_path):
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        path = tmp_path / "calls.jsonl"
        monkeypatch.setenv(CALL_LOG_ENV, str(path))

        async def empty_series(method, url, params=None, json_body=None, max_response_bytes=None):
            return {"meta": {"series": {"times": []}}, "data": []}

        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", empty_series)

        async with Client(build_mcp_server()) as client:
            await client.call_tool("plotAnalytics", {"metric": "status", "profile_id": "abc123"}, raise_on_error=False)

        rows = _rows(path)
        assert rows[0]["tool"] == "plotAnalytics"
        assert "endpoint" not in rows[0]
        assert rows[0]["write"] is False


class TestCallLogMiddleware:
    @pytest.mark.asyncio
    async def test_records_the_real_tool_behind_the_disclosure_proxy(self, monkeypatch, tmp_path):
        """search_tools/call_tool are not logged; the tool they dispatch to is.

        Logging the synthetic pair would double-count discovery and, worse, hide
        which endpoint the call actually executed — the generated tool's record
        is the one that carries it.
        """
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        path = tmp_path / "calls.jsonl"
        monkeypatch.setenv(CALL_LOG_ENV, str(path))

        async with Client(build_mcp_server()) as client:
            await client.call_tool("search_tools", {"query": "list profiles"}, raise_on_error=False)
            await client.call_tool("call_tool", {"name": "listProfiles", "arguments": {}}, raise_on_error=False)

        rows = _rows(path)
        assert [r["tool"] for r in rows] == ["listProfiles"]
        assert rows[0]["endpoint"] == "GET /profiles"
        assert rows[0]["write"] is False
        assert rows[0]["ok"] is False
        assert rows[0]["error"]

    @pytest.mark.asyncio
    async def test_a_raised_failure_is_recorded_and_still_raises(self, monkeypatch, tmp_path):
        """A tool that crashes rather than reporting a payload still leaves a record.

        The server's contract is an error payload, but a tool that raises (a bug,
        a transport fault below the error handling) must not vanish from the log:
        a harness that sees no record would conclude the model never tried, when
        in fact the call blew up. The raise itself must reach the caller too.
        """
        from nextdns_mcp.spec import tools as spec_tools

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        path = tmp_path / "calls.jsonl"
        monkeypatch.setenv(CALL_LOG_ENV, str(path))

        async def crash(method: str, url: str, params=None, json_body=None):
            raise RuntimeError("transport blew up")

        monkeypatch.setattr(spec_tools, "api_request_payload", crash)
        async with Client(build_mcp_server()) as client:
            with pytest.raises(ToolError):
                await client.call_tool("getDenylist", {"profile_id": "abc123"})

        rows = _rows(path)
        assert rows and rows[0]["tool"] == "getDenylist" and rows[0]["ok"] is False
        assert rows[0]["error"].startswith("ToolError:")
        assert "transport blew up" in rows[0]["error"]

    @pytest.mark.asyncio
    async def test_server_logs_only_when_the_env_var_is_set(self, monkeypatch, tmp_path):
        from nextdns_mcp.server_factory import create_mcp_server

        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv(CALL_LOG_ENV, raising=False)
        path = tmp_path / "calls.jsonl"
        create_mcp_server()
        assert not path.exists()

        monkeypatch.setenv(CALL_LOG_ENV, str(path))
        server = build_mcp_server()
        async with Client(server) as client:
            await client.call_tool("listProfiles", {}, raise_on_error=False)
        assert _rows(path)

    def test_middleware_without_path_is_inert(self, tmp_path):
        """An explicitly empty path must not attempt to write."""
        mw = CallLogMiddleware(path="")
        assert mw._path == ""

    @pytest.mark.asyncio
    async def test_an_unknown_tool_is_not_cached_and_late_registration_resolves(self, tmp_path):
        """A catalog miss must not pin ``write=False`` for the process lifetime."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        path = tmp_path / "calls.jsonl"
        mw = CallLogMiddleware(path=str(path), endpoints={})
        fastmcp = SimpleNamespace(get_tool=AsyncMock(return_value=None))
        context = SimpleNamespace(
            message=SimpleNamespace(name="lateWrite", arguments={}),
            fastmcp_context=SimpleNamespace(fastmcp=fastmcp),
        )

        async def call_next(ctx):
            return SimpleNamespace(is_error=False, structured_content=None)

        await mw.on_call_tool(context, call_next)
        await mw.on_call_tool(context, call_next)
        assert mw._writes == {}
        assert fastmcp.get_tool.await_count == 2

        late_tool = SimpleNamespace(annotations=SimpleNamespace(read_only_hint=False))
        fastmcp.get_tool.return_value = late_tool
        await mw.on_call_tool(context, call_next)
        assert mw._writes == {"lateWrite": True}
        assert [row["write"] for row in _rows(path)] == [False, False, True]

    @pytest.mark.asyncio
    async def test_a_get_route_annotated_as_a_write_is_not_cached_as_a_read(self, tmp_path):
        """A GET route whose tool declares readOnlyHint=False is a write on the log too.

        ``downloadLogs`` is a GET that writes a CSV, so spec_tools sets
        readOnlyHint=False on it. The middleware used to cache a GET as a
        read and skip the annotation lookup, so the persisted row said
        write:false. The shared classifier must win for the persisted row.
        """
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        path = tmp_path / "calls.jsonl"
        mw = CallLogMiddleware(path=str(path), endpoints={"downloadLogs": ("GET", "/profiles/{profile_id}/logs")})
        write_tool = SimpleNamespace(annotations=SimpleNamespace(read_only_hint=False))
        read_tool = SimpleNamespace(annotations=SimpleNamespace(read_only_hint=True))
        fastmcp = SimpleNamespace(get_tool=AsyncMock(side_effect=[write_tool, read_tool]))
        context = SimpleNamespace(
            message=SimpleNamespace(name="downloadLogs", arguments={"profile_id": "abc123"}),
            fastmcp_context=SimpleNamespace(fastmcp=fastmcp),
        )

        async def call_next(ctx):
            return SimpleNamespace(is_error=False, structured_content=None)

        await mw.on_call_tool(context, call_next)
        assert mw._writes == {"downloadLogs": True}
        assert _rows(path)[0]["write"] is True

        path2 = tmp_path / "calls2.jsonl"
        mw2 = CallLogMiddleware(path=str(path2), endpoints={"getLogs": ("GET", "/profiles/{profile_id}/logs")})
        fastmcp2 = SimpleNamespace(get_tool=AsyncMock(return_value=read_tool))
        context2 = SimpleNamespace(
            message=SimpleNamespace(name="getLogs", arguments={"profile_id": "abc123"}),
            fastmcp_context=SimpleNamespace(fastmcp=fastmcp2),
        )
        await mw2.on_call_tool(context2, call_next)
        assert mw2._writes == {"getLogs": False}
        assert _rows(path2)[0]["write"] is False


class TestFileIsSensitiveByDefault:
    """The rows carry account data, so the file is private from creation.

    ``open(..., "a")`` applies the process umask at creation - often ``0022``,
    which makes a brand-new log group-readable. The rows carry profile ids,
    entry names and a bounded projection of results, so the log is created
    ``0600`` explicitly and the mode is a contract, not a side effect.
    """

    @pytest.mark.asyncio
    async def test_a_new_log_is_created_owner_only(self, tmp_path):
        from nextdns_mcp.call_log import CallLogMiddleware

        path = tmp_path / "calls.jsonl"
        middleware = CallLogMiddleware(path=str(path), endpoints={})
        await middleware._record("getProfile", {"profile_id": "abc123"}, ok=True, error="")
        assert path.stat().st_mode & 0o777 == 0o600


class TestBoundedProjection:
    """Rows are bounded *before* serialization, and the bound is observable.

    A 10,000-entry list never reaches ``json.dumps`` whole: the projection
    keeps a few leading entries and names the omission, so the row stays
    small enough for a harness to read and the serializer never pays for the
    payload the log cannot carry.
    """

    def test_a_large_list_keeps_leading_entries_and_names_the_omission(self):
        from nextdns_mcp.call_log.projection import PROJECT_MAX_ITEMS, _project_value

        projected = _project_value([f"entry-{i}" for i in range(10_000)])
        assert len(projected) == PROJECT_MAX_ITEMS + 1
        assert projected[0] == "entry-0"
        assert projected[-1] == {"_omitted_items": 10_000 - PROJECT_MAX_ITEMS}

    def test_a_small_list_is_kept_whole_without_an_omission_marker(self):
        """The bound names omissions; inside the bound nothing is touched.

        The omission marker exists so a reader knows rows were dropped; adding
        it to a list that fit whole would make every small result lie.
        """
        from nextdns_mcp.call_log.projection import PROJECT_MAX_ITEMS, _project_value

        small = [f"entry-{i}" for i in range(PROJECT_MAX_ITEMS)]
        assert _project_value(small) == small

        from nextdns_mcp.call_log.projection import PROJECT_MAX_STRING_CHARS, _project_value

        assert len(_project_value("x" * 5000)) == PROJECT_MAX_STRING_CHARS

    @pytest.mark.asyncio
    async def test_the_written_row_stays_inside_the_result_budget(self, tmp_path):
        from nextdns_mcp.call_log import CallLogMiddleware
        from nextdns_mcp.call_log.projection import RESULT_CHARS

        class _BigResult:
            is_error = False
            structured_content: ClassVar[dict[str, object]] = {
                "domains": [{"domain": f"d{i}.example.com", "count": i} for i in range(20_000)]
            }

        path = tmp_path / "calls.jsonl"
        middleware = CallLogMiddleware(path=str(path), endpoints={})
        await middleware._record(
            "getAnalyticsDomains", {"profile_id": "abc123"}, ok=True, error="", result=_BigResult()
        )
        row = json.loads(path.read_text(encoding="utf-8"))
        assert len(row["result"]) <= RESULT_CHARS
        assert "_omitted_items" in row["result"]
        # The bound must never cut mid-document: verifying readers parse this
        # column, so the truncation itself has to be a valid JSON object.
        parsed = json.loads(row["result"])
        assert isinstance(parsed, dict)

    def test_deeply_nested_lists_are_capped_without_recursion(self):
        """List nesting deeper than ``PROJECT_MAX_DEPTH`` is dropped, not recursed into."""
        from nextdns_mcp.call_log.projection import PROJECT_MAX_DEPTH, _project_value

        value: list = []
        for _ in range(PROJECT_MAX_DEPTH + 5):
            value = [value]
        projected = _project_value({"data": value})
        assert isinstance(projected, dict)

        node = projected["data"]
        for _ in range(PROJECT_MAX_DEPTH - 1):
            assert isinstance(node, list) and len(node) == 1
            node = node[0]
        assert node == [None]

    def test_a_large_dict_consumes_only_the_key_cap(self):
        """The key cap slices lazily: it reads ``PROJECT_MAX_KEYS`` items,
        never a materialized list of the whole mapping's items."""
        from nextdns_mcp.call_log.projection import PROJECT_MAX_KEYS, _project_value

        consumed: list[tuple[str, int]] = []

        class CountingDict(dict):
            def items(self):
                for item in dict.items(self):
                    consumed.append(item)
                    yield item

        source = CountingDict({f"key-{i:03d}": i for i in range(PROJECT_MAX_KEYS + 100)})
        projected = _project_value(source)
        assert len(projected) == PROJECT_MAX_KEYS
        assert projected == {f"key-{i:03d}": i for i in range(PROJECT_MAX_KEYS)}
        assert len(consumed) == PROJECT_MAX_KEYS

    def test_non_finite_floats_serialize_as_strict_json_in_a_single_walk(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from nextdns_mcp.call_log.projection import result_text
        from nextdns_mcp.json_bounds import bound_json

        structured = {
            "pos": float("inf"),
            "neg": float("-inf"),
            "nan": float("nan"),
            "key": {float("inf"): 1},
            "nested": [1.5, {"deep": float("nan")}],
        }
        with patch("nextdns_mcp.call_log.projection.bound_json", wraps=bound_json) as walk:
            raw = result_text(SimpleNamespace(structured_content=structured))
        assert walk.call_count == 1
        assert json.dumps(json.loads(raw), allow_nan=False)
        assert json.loads(raw) == {
            "pos": "inf",
            "neg": "-inf",
            "nan": "nan",
            "key": {"inf": 1},
            "nested": [1.5, {"deep": "nan"}],
        }

    def test_a_wide_deep_tree_is_capped_by_the_global_node_budget(self):
        from nextdns_mcp.call_log.projection import (
            PROJECT_MAX_ITEMS,
            PROJECT_MAX_KEYS,
            PROJECT_MAX_NODES,
            _project_value,
        )

        # Each level has 50 keys, each holding a 5-item list: the width/depth
        # caps alone would visit 50 * 5 = 250 children per container across 64
        # levels, far past the global node budget.
        def branch(level: int) -> object:
            if level == 0:
                return "leaf"
            return {f"k{i}": [branch(level - 1) for _ in range(PROJECT_MAX_ITEMS)] for i in range(PROJECT_MAX_KEYS)}

        class CountingDict(dict):
            def __init__(self) -> None:
                super().__init__(
                    {f"k{i}": [branch(2) for _ in range(PROJECT_MAX_ITEMS)] for i in range(PROJECT_MAX_KEYS)}
                )
                self.visited = 0

            def items(self):
                for item in dict.items(self):
                    self.visited += 1
                    yield item

        root = CountingDict()
        projected = _project_value(root)
        # Without a global node budget every one of the 50 root keys would be visited.
        assert 0 < root.visited < PROJECT_MAX_KEYS

        def count_nodes(node: object) -> int:
            if isinstance(node, dict):
                return 1 + sum(count_nodes(v) + 1 for v in node.values())
            if isinstance(node, list):
                return 1 + sum(count_nodes(item) for item in node)
            return 1

        # Each open list may append a synthesized 3-node ``{"_omitted_items": n}``
        # marker beyond the visited-node budget.
        assert count_nodes(projected) <= PROJECT_MAX_NODES + 16


class TestOffsetReader:
    """``read_call_log_rows`` reads from an offset, the shared row contract.

    A harness that captured the file's end before a step reads only what the
    step appended; the offset reader is the one place that decides what a row
    is, so a partial trailing line is skipped identically everywhere.
    """

    def test_rows_after_the_offset_are_the_only_ones_returned(self, tmp_path):
        from nextdns_mcp.call_log import read_call_log_rows

        path = tmp_path / "calls.jsonl"
        first = json.dumps({"tool": "first"}) + "\n"
        path.write_text(first + json.dumps({"tool": "second"}) + "\n", encoding="utf-8")
        rows = read_call_log_rows(str(path), offset=len(first.encode("utf-8")))
        assert rows == [{"tool": "second"}]

    def test_a_partial_trailing_line_is_skipped_not_raised(self, tmp_path):
        from nextdns_mcp.call_log import read_call_log_rows

        path = tmp_path / "calls.jsonl"
        path.write_text('{"tool": "ok"}\n{"tool": "cut', encoding="utf-8")
        assert read_call_log_rows(str(path)) == [{"tool": "ok"}]

    def test_non_utf8_lines_are_skipped_before_and_after_a_byte_offset(self, tmp_path):
        """Binary line splitting keeps byte offsets exact and never splits a UTF-8 sequence."""
        from nextdns_mcp.call_log import read_call_log_rows

        path = tmp_path / "calls.jsonl"
        first = b'{"tool": "first"}\n'
        corrupt = b'{"tool": "cut\xff"}\n\x80\n'
        second = '{"tool": "s\u00e9cond"}\n'.encode()
        path.write_bytes(first + corrupt + second)
        expected = [{"tool": "s\u00e9cond"}]
        assert read_call_log_rows(str(path)) == [{"tool": "first"}, *expected]
        assert read_call_log_rows(str(path), offset=len(first)) == expected
        assert read_call_log_rows(str(path), offset=len(first + corrupt)) == expected

    def test_universal_newlines_are_preserved_around_non_utf8_lines(self, tmp_path):
        """Bare ``\r`` and mixed ``\r\n``/``\n`` boundaries still split rows at byte offsets."""
        from nextdns_mcp.call_log import read_call_log_rows

        path = tmp_path / "calls.jsonl"
        first = b'{"tool": "first"}\r'
        corrupt = b"\xff\r\n"
        rest = b'{"tool": "second"}\n' + '{"tool": "s\u00e9cond"}\r{"tool": "third"}\r'.encode()
        path.write_bytes(first + corrupt + rest)
        expected = [{"tool": "second"}, {"tool": "s\u00e9cond"}, {"tool": "third"}]
        assert read_call_log_rows(str(path)) == [{"tool": "first"}, *expected]
        assert read_call_log_rows(str(path), offset=len(first + corrupt)) == expected
        assert get_call_log(str(path)) == [{"tool": "first"}, *expected]

    def test_the_reader_uses_the_shared_private_reader(self, tmp_path, monkeypatch):
        from nextdns_mcp.call_log import read_call_log_rows, store

        path = tmp_path / "calls.jsonl"
        path.write_text('{"tool": "ok"}\n', encoding="utf-8")
        opened: list[str] = []
        real_reader = store.open_private_reader

        def spy(target: str, **kwargs: str):
            opened.append(target)
            return real_reader(target, **kwargs)

        monkeypatch.setattr(store, "open_private_reader", spy)
        assert read_call_log_rows(str(path)) == [{"tool": "ok"}]
        assert opened == [str(path)]


class TestLoggingCannotBreakACall:
    """A log that cannot be written must not fail the call it records.

    Both directions of the failure - the file cannot be opened for append, and
    the file cannot be read back - are operator-visible (a warning), never
    caller-visible. The exclusions these tests replace hid real failure
    behavior behind coverage pragmas.
    """

    @pytest.mark.asyncio
    async def test_a_failed_log_write_warns_and_the_call_proceeds(self, tmp_path, monkeypatch, caplog):
        from nextdns_mcp.call_log import CallLogMiddleware

        middleware = CallLogMiddleware(path=str(tmp_path / "calls.jsonl"), endpoints={})
        monkeypatch.setattr(
            "nextdns_mcp.call_log.store._open_log_file",
            lambda path: (_ for _ in ()).throw(PermissionError("read-only filesystem")),
        )
        with caplog.at_level("WARNING", logger="nextdns_mcp.call_log"):
            await middleware._record("getProfile", {}, ok=True, error="")
        assert any("call log write failed" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_a_failed_row_build_warns_and_the_call_still_returns(self, tmp_path, monkeypatch, caplog):
        """The awaited ``_record`` is the last place logging could fail a successful call.

        A defect in row construction surfaces as a warning, never as a raised
        error: the caller receives the tool's result untouched.
        """
        from types import SimpleNamespace

        middleware = CallLogMiddleware(path=str(tmp_path / "calls.jsonl"), endpoints={})
        monkeypatch.setattr(
            "nextdns_mcp.call_log.CallLogMiddleware._record_row_into",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("row build defect")),
        )
        result = SimpleNamespace(is_error=False, structured_content={"ok": True})

        async def call_next(context):
            return result

        context = SimpleNamespace(message=SimpleNamespace(name="getProfile", arguments={"profile_id": "p1"}))
        with caplog.at_level("WARNING", logger="nextdns_mcp.call_log"):
            assert await middleware.on_call_tool(context, call_next) is result
        assert any("call log recording failed" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_a_recording_failure_on_the_exception_path_preserves_the_original_error(
        self, tmp_path, monkeypatch, caplog
    ):
        """The exception path is recorded too, and a recording fault must not mask the call's error.

        The normal-return path already swallows recording faults with a warning;
        the ``call_next`` exception path did not, so a row-build defect raised
        while recording a failed call replaced the tool's own exception. The
        caller must always see the original error, never the log's.
        """
        from types import SimpleNamespace

        middleware = CallLogMiddleware(path=str(tmp_path / "calls.jsonl"), endpoints={})
        monkeypatch.setattr(
            "nextdns_mcp.call_log.CallLogMiddleware._record_row_into",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("row build defect")),
        )

        async def call_next(context):
            raise ValueError("original tool failure")

        context = SimpleNamespace(message=SimpleNamespace(name="getProfile", arguments={"profile_id": "p1"}))
        with (
            caplog.at_level("WARNING", logger="nextdns_mcp.call_log"),
            pytest.raises(ValueError, match="original tool failure"),
        ):
            await middleware.on_call_tool(context, call_next)
        assert any("call log recording failed" in record.getMessage() for record in caplog.records)

    def test_an_unreadable_log_reads_as_empty_not_raised(self, tmp_path, monkeypatch, caplog):
        from nextdns_mcp.call_log import CALL_LOG_ENV, get_call_log

        monkeypatch.setenv(CALL_LOG_ENV, str(tmp_path))
        with caplog.at_level("WARNING", logger="nextdns_mcp.call_log"):
            assert get_call_log() == []
        assert any("call log read failed" in record.getMessage() for record in caplog.records)


class TestExistingLogPermissions:
    """The 0600 contract covers the file's whole life, not only its creation.

    ``os.open(..., 0o600)`` only modes a brand-new file; a log left behind by
    an older run (or made under a permissive umask) keeps its old mode unless
    the writer tightens it.
    """

    def test_an_existing_permissive_log_is_tightened(self, tmp_path):
        path = tmp_path / "calls.jsonl"
        path.write_text("")
        os.chmod(path, 0o644)
        append_row(str(path), {"tool": "x", "ok": True})
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_a_new_log_is_created_private(self, tmp_path):
        path = tmp_path / "calls.jsonl"
        append_row(str(path), {"tool": "x", "ok": True})
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_fchmod_failure_drops_the_row_rather_than_writing_permissively(tmp_path, monkeypatch, caplog):
    """Fail closed: without an established 0600, account data is not appended.

    The alternative - the previous behavior - wrote the row anyway and left
    it readable by whoever owns the file. Dropping one log row and warning
    is the honest cost of a log that cannot be made private.
    """

    def boom(fd: int, mode: int) -> None:
        raise PermissionError("not ours")

    monkeypatch.setattr(os, "fchmod", boom)
    path = tmp_path / "calls.jsonl"
    with caplog.at_level("WARNING", logger="nextdns_mcp.call_log"):
        append_row(str(path), {"tool": "x", "ok": True})
    # os.open creates the (empty, 0600-mode) file before chmod runs; the
    # contract is that no account data reaches a file it cannot protect.
    assert not path.exists() or path.stat().st_size == 0, "a row reached a file whose mode is not established"
    assert any("call log write failed" in r.getMessage() for r in caplog.records)


class TestLogPathIsNotFollowed:
    """A pre-planted symlink or non-regular file at the log path is refused.

    The path comes from the environment; whoever controls the directory it
    names must not be able to redirect account data (or an ``fchmod``) onto a
    file the log path merely points at. Writer and reader both fail closed:
    ``O_NOFOLLOW`` at open, ``S_ISREG`` on the descriptor.
    """

    def test_the_writer_refuses_a_preplanted_symlink(self, tmp_path, caplog):
        target = tmp_path / "elsewhere.jsonl"
        target.write_text("not the log\n", encoding="utf-8")
        os.chmod(target, 0o644)
        link = tmp_path / "calls.jsonl"
        link.symlink_to(target)
        with caplog.at_level("WARNING", logger="nextdns_mcp.call_log"):
            append_row(str(link), {"tool": "x", "ok": True})
        assert target.read_text(encoding="utf-8") == "not the log\n"
        assert stat.S_IMODE(target.stat().st_mode) == 0o644
        assert any("call log write failed" in r.getMessage() for r in caplog.records)

    def test_the_writer_refuses_a_non_regular_file(self, caplog):
        if not os.path.exists("/dev/null"):
            pytest.skip("no character device to stand in for a non-regular file")
        before = stat.S_IMODE(os.stat("/dev/null").st_mode)
        with caplog.at_level("WARNING", logger="nextdns_mcp.call_log"):
            append_row("/dev/null", {"tool": "x", "ok": True})
        # The descriptor opens fine; the S_ISREG check is what refuses it,
        # before any fchmod could change the device's mode.
        assert stat.S_IMODE(os.stat("/dev/null").st_mode) == before
        assert any("call log write failed" in r.getMessage() for r in caplog.records)

    def test_the_reader_refuses_a_symlink(self, tmp_path):
        from nextdns_mcp.call_log import read_call_log_rows

        target = tmp_path / "elsewhere.jsonl"
        target.write_text('{"tool": "x"}\n', encoding="utf-8")
        link = tmp_path / "calls.jsonl"
        link.symlink_to(target)
        with pytest.raises(OSError):
            read_call_log_rows(str(link))

    def test_the_reader_refuses_a_non_regular_file(self, tmp_path):
        from nextdns_mcp.call_log import read_call_log_rows

        with pytest.raises(OSError):
            read_call_log_rows(str(tmp_path))

    def test_a_fifo_is_refused_promptly_by_writer_and_reader(self, tmp_path, caplog):
        """A FIFO without a reader used to block in os.open before S_ISREG ran.

        Each call runs on a daemon thread joined with a 3s timeout, so a
        regression fails in seconds instead of hanging the suite while holding
        the module-wide append lock. Prompt rejection keeps tool responses
        awaited on recording (``middleware.py``) from stalling.
        """
        import threading

        from nextdns_mcp.call_log import read_call_log_rows

        fifo = tmp_path / "calls.jsonl"
        os.mkfifo(fifo)
        finished: list[str] = []

        def write() -> None:
            append_row(str(fifo), {"tool": "x", "ok": True})
            finished.append("write")

        def read() -> None:
            with contextlib.suppress(OSError):
                read_call_log_rows(str(fifo))
            finished.append("read")

        with caplog.at_level("WARNING", logger="nextdns_mcp.call_log"):
            for fn in (write, read):
                worker = threading.Thread(target=fn, daemon=True)
                worker.start()
                worker.join(timeout=3.0)
                assert not worker.is_alive(), "the FIFO blocked the open instead of failing promptly"
        assert finished == ["write", "read"]
        assert any("call log write failed" in r.getMessage() for r in caplog.records)

    def test_get_call_log_degrades_a_symlink_to_empty(self, monkeypatch, tmp_path):
        target = tmp_path / "elsewhere.jsonl"
        target.write_text('{"tool": "x"}\n', encoding="utf-8")
        link = tmp_path / "calls.jsonl"
        link.symlink_to(target)
        monkeypatch.setenv(CALL_LOG_ENV, str(link))
        assert get_call_log() == []


class TestProfileIdIsBounded:
    """``profile_id`` is account data like every other id the row carries: capped."""

    class _R:
        is_error = False
        structured_content = None

    def test_an_over_long_profile_id_is_cut_at_the_evidence_cap(self):
        from nextdns_mcp.call_log.evidence import EVIDENCE_MAX_ID_CHARS

        mw = CallLogMiddleware(path="")
        row = mw._record_row("getDenylist", {"profile_id": "p" * 500}, True, "", self._R())
        assert row["profile_id"] == "p" * EVIDENCE_MAX_ID_CHARS


def test_an_over_cap_result_is_a_valid_truncation_envelope():
    """The bound must never cut mid-document (the harness json.loads-es this)."""
    from nextdns_mcp.call_log.projection import RESULT_CHARS, result_text

    class _Wide:
        structured_content: ClassVar[dict[str, str]] = {f"key{i}": "x" * 200 for i in range(50)}

    text = result_text(_Wide())
    assert len(text) <= RESULT_CHARS
    parsed = json.loads(text)
    assert parsed["truncated"] is True
    assert parsed["head"]


def test_a_content_only_result_keeps_its_block_kinds():
    """Under cap, the content-only fallback still records every block type."""
    from types import SimpleNamespace

    from nextdns_mcp.call_log.projection import result_text

    result = SimpleNamespace(
        structured_content=None, content=[SimpleNamespace(type="text"), SimpleNamespace(type="image")]
    )
    assert json.loads(result_text(result)) == {"content": ["text", "image"]}


def test_an_over_cap_content_only_result_is_a_valid_truncation_envelope():
    """The fallback is bounded through the envelope, not by slicing the column.

    Three hundred ``text`` blocks dump to far more than the cap; slicing that
    dump cut inside a string and left the row column unparseable, which is
    what the harness ``json.loads`` trips over.
    """
    from types import SimpleNamespace

    from nextdns_mcp.call_log.projection import RESULT_CHARS, result_text

    result = SimpleNamespace(structured_content=None, content=[SimpleNamespace(type="text") for _ in range(300)])
    text = result_text(result)
    assert len(text) <= RESULT_CHARS
    parsed = json.loads(text)
    assert parsed["truncated"] is True
    assert parsed["head"].startswith('{"content": ["text"')
    assert not text.endswith(",")


def test_a_cap_below_the_envelope_overhead_keeps_no_head():
    """A tiny cap must not slice from the end and keep almost the whole dump."""
    from nextdns_mcp.call_log.projection import result_text

    class _Wide:
        structured_content: ClassVar[dict[str, str]] = {f"key{i}": "x" * 200 for i in range(50)}

    text = result_text(_Wide(), cap=50)
    assert len(text) <= 50
    parsed = json.loads(text)
    assert parsed["truncated"] is True
    assert parsed["head"] == ""


class TestEvidenceColumn:
    """Identity facts survive result truncation in a dedicated bounded field."""

    class _R:
        def __init__(self, structured):
            self.is_error = False
            self.structured_content = structured

    def _row(self, tool, endpoints, ok, structured):
        mw = CallLogMiddleware(path="", endpoints=endpoints)
        return mw._record_row(tool, {"profile_id": "p1"}, ok, "", self._R(structured))

    def test_a_create_row_carries_a_created_id_receipt(self):
        row = self._row(
            "createProfile",
            {"createProfile": ("POST", "/profiles")},
            True,
            {"data": {"id": "pid-9f3a", "name": "TEST_PROFILE_x"}},
        )
        assert row["write"] is True
        assert row["evidence"]["created_id"] == "pid-9f3a"

    def test_a_read_answer_is_never_mislabelled_as_a_create(self):
        row = self._row(
            "getProfile",
            {"getProfile": ("GET", "/profiles/{profile_id}")},
            True,
            {"data": {"id": "pid-9f3a"}},
        )
        assert row.get("evidence", {}).get("created_id") is None

    def test_identities_survive_a_truncated_result_column(self):
        """The projection keeps five list items; evidence keeps fifty pairs."""
        from nextdns_mcp.call_log.projection import RESULT_CHARS, result_text

        entries = {"data": [{"id": f"id-{i:04d}-padpadpad", "name": f"entry-{i:04d}"} for i in range(80)]}
        row = self._row("getDenylist", {"getDenylist": ("GET", "/profiles/{profile_id}/denylist")}, True, entries)
        assert len(row["evidence"]["ids"]) == 50
        assert {"id": "id-0007-padpadpad", "name": "entry-0007"} in row["evidence"]["ids"]
        # The result column, by contrast, is lossy for this payload: the
        # projection keeps five list items, so a reader matching identity #7
        # through it alone would be reading a truth the row never recorded.
        projected = json.loads(result_text(self._R(entries)))["data"]
        assert len(projected) == 6
        assert all("entry-0007" not in json.dumps(item) for item in projected)
        assert len(json.dumps(row["evidence"])) < RESULT_CHARS * 3

    def test_evidence_absent_for_error_and_payloadless_rows(self):
        row = self._row("createProfile", {"createProfile": ("POST", "/profiles")}, False, {"error": "boom"})
        assert "evidence" not in row

    def test_a_write_answer_without_a_data_id_records_no_receipt(self):
        row = self._row("createProfile", {"createProfile": ("POST", "/profiles")}, True, {"data": None})
        assert "evidence" not in row

    def test_an_identity_without_a_name_still_records_its_id(self):
        row = self._row(
            "getRewrites",
            {"getRewrites": ("GET", "/profiles/{profile_id}/rewrites")},
            True,
            {"data": [{"id": "rewrite-1", "action": "blocklist"}]},
        )
        assert row["evidence"]["ids"] == [{"id": "rewrite-1"}]

    def test_identities_are_found_through_nested_objects(self):
        """The walk descends id-less wrapper objects to reach the entries."""
        row = self._row(
            "getRewrites",
            {"getRewrites": ("GET", "/profiles/{profile_id}/rewrites")},
            True,
            {"data": {"results": [{"id": "nest-1", "name": "nested-entry"}]}},
        )
        assert row["evidence"]["ids"] == [{"id": "nest-1", "name": "nested-entry"}]

    def test_prefab_evidence_extracts_component_types(self):
        prefab_app = {
            "$prefab": {"version": "0.3"},
            "view": {
                "type": "Div",
                "children": [
                    {"type": "Heading", "content": "Dashboard"},
                    {"type": "AreaChart", "data": []},
                    {"children": [{"type": "Metric", "label": "Q", "value": "1"}]},
                ],
            },
        }
        row = self._row("plotAnalytics", {}, True, prefab_app)
        assert "components" in row["evidence"]
        assert row["evidence"]["components"] == ["AreaChart", "Div", "Heading", "Metric"]

    def test_prefab_evidence_empty_when_no_components(self):
        prefab_app = {"$prefab": {"version": "0.3"}, "view": {}}
        row = self._row("plotAnalytics", {}, True, prefab_app)
        assert "components" not in row.get("evidence", {})

    def test_the_walk_breaks_container_loops_once_the_bound_is_reached(self):
        """Sibling iteration stops at ``EVIDENCE_MAX_ITEMS``, not at the container's end.

        Without the break, a container of thousands of id-less siblings keeps
        the walk visiting each one long after the bound was hit - the recursive
        guard rejects every append, but the pointless iteration is the cost.
        """
        from nextdns_mcp.call_log.evidence import EVIDENCE_MAX_ITEMS, result_evidence

        consumed: list[object] = []

        class CountingDict(dict):
            def values(self):
                for value in dict.values(self):
                    consumed.append(value)
                    yield value

        container = CountingDict({f"key-{i}": {"id": f"id-{i}", "name": f"entry-{i}"} for i in range(200)})
        evidence = result_evidence(self._R({"data": [container]}), write=False)
        assert len(evidence["ids"]) == EVIDENCE_MAX_ITEMS
        # The loop stopped at the bound (one item past it, the value pulled
        # before the body's break check) instead of draining all 200 siblings.
        assert EVIDENCE_MAX_ITEMS <= len(consumed) <= EVIDENCE_MAX_ITEMS + 1
        assert len(consumed) < len(container)

    def test_the_walk_refuses_to_start_past_the_bound(self):
        """The entry guard holds for a direct caller too, not only the container loops."""
        from nextdns_mcp.call_log.evidence import EVIDENCE_MAX_ITEMS, _walk_identities

        out = [{"id": f"id-{i}"} for i in range(EVIDENCE_MAX_ITEMS)]
        _walk_identities({"id": "too-late", "name": "late-entry"}, out, set())
        assert len(out) == EVIDENCE_MAX_ITEMS

    def test_the_walk_is_iterative_and_capped_at_the_component_depth(self):
        """A 5,000-deep payload cannot exhaust the stack, and nothing past
        ``COMPONENT_MAX_DEPTH`` is collected.

        The pre-fix walk recursed two frames per level (``_walk_identities`` <->
        ``_walk_children``) with no depth cap, so a hostile payload raised
        RecursionError long before its depth mattered.
        """
        from nextdns_mcp.call_log.evidence import COMPONENT_MAX_DEPTH, _walk_identities

        bottomless: dict = {}
        cur = bottomless
        for _ in range(5000):
            nxt: dict = {}
            cur["wrap"] = nxt
            cur = nxt
        cur["id"] = "too-deep"
        out: list[dict[str, str]] = []
        _walk_identities(bottomless, out, set())
        assert out == []

        # Sparse ids so the depth cap, not the item bound, decides: one id
        # just inside the cap, one just past it.
        chain: dict = {}
        cur = chain
        for i in range(COMPONENT_MAX_DEPTH + 6):
            nxt = {}
            if i == COMPONENT_MAX_DEPTH - 5:
                nxt["id"] = "within-cap"
            if i == COMPONENT_MAX_DEPTH + 5:
                nxt["id"] = "past-cap"
            cur["wrap"] = nxt
            cur = nxt
        out = []
        _walk_identities(chain, out, set())
        assert out == [{"id": "within-cap"}]

    async def test_prefab_deep_nesting_completes_through_on_call_tool(self, tmp_path):
        """The reporter's oracle: a ~1,200-level Prefab document through the awaited path.

        Optional logging must never turn this successful call into a failure,
        and the component walk (iterative, depth-capped) must still record the
        root. Scalars sitting in ``children`` are skipped, not errors.
        """
        from types import SimpleNamespace

        view: dict = {"type": "Root"}
        cur = view
        for i in range(1200):
            nxt = {"view": {"type": f"Level{i}"}}
            cur["children"] = [nxt, "text-leaf", 42]
            cur = nxt["view"]
        result = SimpleNamespace(
            is_error=False,
            structured_content={"$prefab": {"version": "0.3"}, "view": view},
        )
        path = tmp_path / "calls.jsonl"
        middleware = CallLogMiddleware(path=str(path), endpoints={})

        async def call_next(context):
            return result

        context = SimpleNamespace(message=SimpleNamespace(name="plotAnalytics", arguments={"profile_id": "p1"}))
        assert await middleware.on_call_tool(context, call_next) is result
        rows = _rows(path)
        assert len(rows) == 1
        assert "Root" in rows[0]["evidence"]["components"]

    def test_prefab_component_walk_excludes_data_rows(self):
        # Chart data rows carry a "type" field; they must not be collected as UI components.
        DATA_ROW_TYPE = "DATA_ROW_TYPE"
        ROW_TYPE_FIELD = "ROW_TYPE_FIELD"
        prefab_app = {
            "$prefab": {"version": "0.3"},
            "view": {
                "type": "AreaChart",
                "children": [],
                "data": [{"type": DATA_ROW_TYPE} for _ in range(2000)],
                "rows": [{"type": ROW_TYPE_FIELD} for _ in range(2000)],
            },
        }
        row = self._row("plotAnalytics", {}, True, prefab_app)
        comps = row["evidence"].get("components", [])
        assert "AreaChart" in comps
        assert DATA_ROW_TYPE not in comps
        assert ROW_TYPE_FIELD not in comps

    async def test_evidence_extraction_failure_marks_degraded_without_failing_the_call(self, tmp_path, monkeypatch):
        """A raising extractor degrades the evidence; the awaited call still returns its result."""
        from types import SimpleNamespace

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr("nextdns_mcp.call_log.record.result_evidence", boom)
        result = SimpleNamespace(is_error=False, structured_content={"$prefab": {"version": "0.3"}, "view": {}})
        path = tmp_path / "calls.jsonl"
        middleware = CallLogMiddleware(path=str(path), endpoints={})

        async def call_next(context):
            return result

        context = SimpleNamespace(message=SimpleNamespace(name="plotAnalytics", arguments={}))
        assert await middleware.on_call_tool(context, call_next) is result
        rows = _rows(path)
        assert rows[0]["evidence"].get("degraded") is True


class TestIntermediateSerialization:
    """Intermediate fields serialize once, not twice with ``sort_keys``."""

    class _R:
        def __init__(self, structured=None):
            self.is_error = False
            self.structured_content = structured

    def test_args_column_is_a_bounded_json_string_with_sorted_final_keys(self, tmp_path):
        mw = CallLogMiddleware(path="")
        row = mw._record_row("addToDenylist", {"z_key": "1", "a_key": "2"}, True, "", self._R())
        # The harness matches the column as text (e.g. '"active": false'), so
        # it must stay a bounded JSON string.
        assert isinstance(row["args"], str)
        assert len(row["args"]) <= 600
        assert json.loads(row["args"]) == {"z_key": "1", "a_key": "2"}
        # Only the final row serialization sorts keys; the intermediate dump
        # preserves caller key order.
        assert list(json.loads(row["args"])) == ["z_key", "a_key"]
        log_file = tmp_path / "calls.jsonl"
        append_row(str(log_file), row)
        raw = log_file.read_text(encoding="utf-8").strip()
        assert json.loads(raw)["args"] == row["args"]
        assert '"args"' in raw and raw.index('"args"') < raw.index('"error"')

    def test_result_column_is_a_bounded_json_string(self):
        mw = CallLogMiddleware(path="")
        row = mw._record_row("getDenylist", {"profile_id": "p1"}, True, "", self._R({"data": [{"b": 1, "a": 2}]}))
        assert isinstance(row["result"], str)
        assert json.loads(row["result"]) == {"data": [{"b": 1, "a": 2}]}
        # Same single-sort contract as ``args``: the intermediate dump keeps
        # caller key order.
        assert row["result"].index('"b"') < row["result"].index('"a"')


class TestArch3CallLogFixes:
    """Tests for default-profile fallback, scoped code hashing, and Prefab evidence traversal."""

    class _R:
        def __init__(self, structured=None):
            self.is_error = False
            self.structured_content = structured

    @pytest.mark.parametrize("tool", ["overviewDashboard", "plotAnalytics", "dohLookup"])
    @pytest.mark.parametrize("arguments", [{}, {"profile_id": None}, {"profile_id": ""}, {"profile_id": "   "}])
    def test_composite_tools_fall_back_to_default_profile(self, tool, arguments):
        mw = CallLogMiddleware(path="", default_profile="abc123")
        row = mw._record_row(tool, arguments, True, "", self._R())
        assert row["profile_id"] == "abc123"

    def test_explicit_profile_id_and_zero_override_default_profile(self):
        mw = CallLogMiddleware(path="", default_profile="abc123")
        assert mw._record_row("overviewDashboard", {"profile_id": "xyz789"}, True, "", self._R())["profile_id"] == (
            "xyz789"
        )
        assert mw._record_row("overviewDashboard", {"profile_id": 0}, True, "", self._R())["profile_id"] == "0"

    def test_non_composite_tool_and_unset_default_profile_stay_empty(self):
        mw_with_default = CallLogMiddleware(path="", default_profile="abc123")
        assert mw_with_default._record_row("getDenylist", {}, True, "", self._R())["profile_id"] == ""
        mw_without_default = CallLogMiddleware(path="")
        assert mw_without_default._record_row("overviewDashboard", {}, True, "", self._R())["profile_id"] == ""

    def test_server_factory_wires_default_profile_into_call_log_middleware(self, monkeypatch, tmp_path):
        from nextdns_mcp.config import ServerConfig
        from nextdns_mcp.server_factory import create_mcp_server

        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "def123")
        monkeypatch.setenv("NEXTDNS_CALL_LOG", str(tmp_path / "calls.jsonl"))
        mcp = create_mcp_server(config=ServerConfig.from_env())
        mw = next(m for m in mcp.middleware if isinstance(m, CallLogMiddleware))
        assert mw._default_profile == "def123"

    def test_code_hashing_is_scoped_to_generative_ui_content_tools(self):
        mw = CallLogMiddleware(path="")
        non_ui = mw._record_row("getDenylist", {"code": "print(1)", "profile_id": "p1"}, True, "", self._R())
        assert "code_sha256" not in non_ui
        assert json.loads(non_ui["args"]) == {"code": "print(1)", "profile_id": "p1"}

        ui = mw._record_row("generate_prefab_ui", {"code": "print(1)"}, True, "", self._R())
        assert "code_sha256" in ui
        ui_args = json.loads(ui["args"])
        assert "code" not in ui_args
        assert ui_args["code_sha256"] == ui["code_sha256"]

    def test_prefab_evidence_walks_condition_cases_else_defs_key_bindings_and_datatable(self):
        prefab_app = {
            "$prefab": {"version": "0.3"},
            "defs": {
                "cardTpl": {
                    "type": "Card",
                    "children": [{"type": "Icon", "onClick": {"action": "defAction"}}],
                }
            },
            "keyBindings": {
                "Shift+?": {"action": "showHelp"},
                "ctrl+r": [
                    {
                        "action": "refresh",
                        "onComplete": {"action": "notifyDone"},
                    }
                ],
            },
            "view": {
                "type": "Column",
                "children": [
                    {
                        "type": "Condition",
                        "cases": [
                            {
                                "when": {"type": "WHEN_DATA_TYPE", "onClick": {"action": "whenIgnored"}},
                                "children": [{"type": "Badge", "onClick": {"action": "caseAction"}}],
                            }
                        ],
                        "else": [{"type": "Text", "onClick": {"action": "elseAction"}}],
                    },
                    {
                        "type": "DataTable",
                        "rows": [
                            {
                                "name": "example.com",
                                "type": "A",
                                "meta": {"count": 5},
                                "status": {"type": "Alert", "onClick": {"action": "cellAction"}},
                                "_detail": {
                                    "type": "Div",
                                    "children": [{"type": "Button", "onClick": {"action": "detailAction"}}],
                                },
                            }
                        ],
                    },
                ],
            },
        }
        mw = CallLogMiddleware(path="")
        row = mw._record_row("generate_prefab_ui", {}, True, "", self._R(prefab_app))
        ev = row["evidence"]
        assert ev["components"] == [
            "Alert",
            "Badge",
            "Button",
            "Card",
            "Column",
            "Condition",
            "DataTable",
            "Div",
            "Icon",
            "Text",
        ]
        assert ev["actions"] == [
            "caseAction",
            "cellAction",
            "defAction",
            "detailAction",
            "elseAction",
            "notifyDone",
            "refresh",
            "showHelp",
        ]
        assert "WHEN_DATA_TYPE" not in ev["components"]
        assert "whenIgnored" not in ev["actions"]
        assert "A" not in ev["components"]

    def test_prefab_evidence_tolerates_malformed_cases_and_datatable_rows(self):
        prefab_app = {
            "$prefab": {"version": "0.3"},
            "view": {
                "type": "Column",
                "children": [
                    {
                        "type": "Condition",
                        "cases": [
                            "bogus-case",
                            {"when": {}},
                            {"children": "not-components"},
                            {"children": [{"type": "Badge", "onClick": {"action": "caseAction"}}]},
                        ],
                    },
                    {
                        "type": "DataTable",
                        "rows": [
                            "not-a-row",
                            {"status": {"type": "Alert", "onClick": {"action": "cellAction"}}},
                        ],
                    },
                    {"type": "DataTable", "rows": {"not": "a-list"}},
                ],
            },
        }
        mw = CallLogMiddleware(path="")
        row = mw._record_row("generate_prefab_ui", {}, True, "", self._R(prefab_app))
        ev = row["evidence"]
        assert ev["components"] == ["Alert", "Badge", "Column", "Condition", "DataTable"]
        assert ev["actions"] == ["caseAction", "cellAction"]

    def test_whitespace_default_profile_is_missing_in_middleware_and_record(self):
        from nextdns_mcp.call_log.record import build_row

        mw = CallLogMiddleware(path="", default_profile="   ")
        assert mw._default_profile == ""
        assert mw._record_row("overviewDashboard", {}, True, "", self._R())["profile_id"] == ""
        row = build_row("overviewDashboard", {}, True, "", self._R(), {}, default_profile="   ")
        assert row["profile_id"] == ""

    def test_custom_code_tool_name_hashes_code_when_wired(self):
        mw = CallLogMiddleware(path="", code_tool_names=("custom_generate",))
        custom = mw._record_row("custom_generate", {"code": "print(1)"}, True, "", self._R())
        assert "code_sha256" in custom
        assert "code" not in json.loads(custom["args"])
        canonical = mw._record_row("generate_prefab_ui", {"code": "print(1)"}, True, "", self._R())
        assert "code_sha256" not in canonical
        assert json.loads(canonical["args"])["code"] == "print(1)"

    def test_prefab_evidence_descends_list_and_wrapper_cell_values(self):
        prefab_app = {
            "$prefab": {"version": "0.3"},
            "defs": [
                {
                    "type": "Card",
                    "children": [{"type": "Icon", "onClick": {"action": "defAction"}}],
                }
            ],
            "view": {
                "type": "Column",
                "children": [
                    {
                        "type": "DataTable",
                        "rows": [
                            {
                                "domain": "x",
                                "_detail": [
                                    {
                                        "type": "Div",
                                        "children": [{"type": "Button", "onClick": {"action": "detailAction"}}],
                                    },
                                    "note",
                                ],
                                "detail": [
                                    {"type": "Image", "onClick": {"action": "imgAction"}},
                                ],
                                "cells": [
                                    "note",
                                    {"type": "Alert", "onClick": {"action": "cellAction"}},
                                ],
                                "empty_list": [],
                                "meta": {
                                    "badge": {
                                        "type": "Badge",
                                        "onClick": {"action": "badgeAction"},
                                    },
                                    "score": 3,
                                    "empty": {},
                                    "typed_scalar": {"type": 7},
                                },
                            },
                            {
                                "detail": {"type": "MX", "value": "mail"},
                                "meta": {"record": {"type": "MX", "value": "mail"}},
                            },
                        ],
                    }
                ],
            },
        }
        mw = CallLogMiddleware(path="")
        row = mw._record_row("generate_prefab_ui", {}, True, "", self._R(prefab_app))
        ev = row["evidence"]
        assert ev["components"] == ["Alert", "Badge", "Button", "Card", "Column", "DataTable", "Div", "Icon", "Image"]
        assert ev["actions"] == ["badgeAction", "cellAction", "defAction", "detailAction", "imgAction"]
        # Plain DNS-record data nested in a cell is data, not a wire component.
        assert "MX" not in ev["components"]

    def test_prefab_evidence_ignores_non_container_defs_and_too_deep_cells(self):
        deep_cell = {"type": "Badge"}
        for _ in range(70):
            deep_cell = {"wrap": deep_cell}
        prefab_app = {
            "$prefab": {"version": "0.3"},
            "defs": "not-templates",
            "view": {
                "type": "DataTable",
                "rows": [{"meta": deep_cell}],
            },
        }
        mw = CallLogMiddleware(path="")
        row = mw._record_row("generate_prefab_ui", {}, True, "", self._R(prefab_app))
        assert row["evidence"]["components"] == ["DataTable"]


class TestCallLogWriter:
    """The persistent ``0600`` append handle stays open across calls and closes cleanly."""

    def test_reuses_one_open_handle_and_reopens_after_close(self, tmp_path, monkeypatch):
        from nextdns_mcp.call_log import store

        path = tmp_path / "calls.jsonl"
        real_open = store._open_log_file
        opens = 0

        def counting_open(target: str):
            nonlocal opens
            opens += 1
            return real_open(target)

        monkeypatch.setattr(store, "_open_log_file", counting_open)
        writer = store.CallLogWriter(str(path))
        writer.write_row({"tool": "a", "ok": True})
        writer.write_row({"tool": "b", "ok": True})
        writer.write_row({"tool": "c", "ok": True})
        assert opens == 1
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

        writer.close()
        writer.close()
        writer.write_row({"tool": "d", "ok": True})
        assert opens == 2
        writer.close()
        assert [row["tool"] for row in _rows(path)] == ["a", "b", "c", "d"]

    def test_write_oserror_closes_and_resets_handle(self, tmp_path, monkeypatch, caplog):
        from nextdns_mcp.call_log import store

        path = tmp_path / "calls.jsonl"
        real_open = store._open_log_file
        closed_flags: list[bool] = []

        class FailingWriter:
            def __init__(self) -> None:
                self.closed = False

            def write(self, _data: str) -> int:
                raise OSError("disk full")

            def flush(self) -> None:
                return None

            def close(self) -> None:
                self.closed = True
                closed_flags.append(True)

        attempts = 0

        def fake_open(target: str):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return FailingWriter()
            return real_open(target)

        monkeypatch.setattr(store, "_open_log_file", fake_open)
        writer = store.CallLogWriter(str(path))
        with caplog.at_level("WARNING", logger="nextdns_mcp.call_log"):
            writer.write_row({"tool": "fail", "ok": False})
        assert closed_flags == [True]
        assert any("call log write failed" in r.getMessage() for r in caplog.records)

        writer.write_row({"tool": "ok", "ok": True})
        writer.close()
        assert [row["tool"] for row in _rows(path)] == ["ok"]

    @pytest.mark.asyncio
    async def test_server_lifespan_closes_call_log_middleware(self, monkeypatch, tmp_path):
        from nextdns_mcp.resources import server_resources

        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        path = tmp_path / "calls.jsonl"
        monkeypatch.setenv(CALL_LOG_ENV, str(path))

        server = build_mcp_server()
        resources = server_resources(server)
        mw = resources.call_log_middleware
        assert isinstance(mw, CallLogMiddleware)
        async with Client(server) as client:
            await client.call_tool("listProfiles", {}, raise_on_error=False)
            assert mw._writer._fh is not None
            assert not mw._writer._fh.closed
        assert mw._writer._fh is None


@pytest.mark.asyncio
async def test_cancelled_record_holds_lock_until_write_finishes_and_aclose_closes_once(tmp_path, monkeypatch):
    """Cancelling ``_record`` mid-write must not let ``aclose`` close under the live thread."""
    import asyncio
    import threading

    from nextdns_mcp.call_log import store

    path = tmp_path / "calls.jsonl"
    middleware = CallLogMiddleware(path=str(path), endpoints={})
    entered = threading.Event()
    release = threading.Event()
    opens = 0
    real_open = store._open_log_file
    real_record = middleware._record_row_into

    def counting_open(p):
        nonlocal opens
        opens += 1
        return real_open(p)

    def blocking_record(p, tool, args, ok, error, result):
        entered.set()
        assert release.wait(timeout=5)
        real_record(p, tool, args, ok, error, result)

    monkeypatch.setattr(store, "_open_log_file", counting_open)
    monkeypatch.setattr(middleware, "_record_row_into", blocking_record)

    record_task = asyncio.create_task(middleware._record("getProfile", {"profile_id": "abc123"}, ok=True, error=""))
    assert await asyncio.to_thread(entered.wait, 5)
    record_task.cancel()
    close_task = asyncio.create_task(middleware.aclose())
    try:
        await asyncio.sleep(0.05)
        assert not close_task.done()
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError):
        await record_task
    await close_task

    assert opens == 1
    assert middleware._writer._fh is None
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [row["tool"] for row in rows] == ["getProfile"]


def test_evidence_action_walk_handles_non_str_keys_depth_cap_and_scalars() -> None:
    from nextdns_mcp.call_log.evidence import COMPONENT_MAX_DEPTH, _action_names, _is_action_key

    assert _is_action_key(123) is False
    assert _action_names("scalar") == set()
    deep: dict[str, object] = {"action": "showToast"}
    for _ in range(COMPONENT_MAX_DEPTH + 2):
        deep = {"onSuccess": deep}
    assert _action_names(deep) == set()
    assert _action_names({"onSuccess": "scalar"}) == set()
    assert _action_names({"onSuccess": [{"action": "showToast"}]}) == {"showToast"}


@pytest.mark.asyncio
async def test_middleware_canonical_lookup_swallows_catalog_error(tmp_path) -> None:
    from unittest.mock import AsyncMock, MagicMock

    mw = CallLogMiddleware(path=tmp_path / "calls.jsonl", endpoints={})
    fastmcp = MagicMock()
    fastmcp.get_tool = AsyncMock(side_effect=RuntimeError("catalog boom"))
    ctx = MagicMock()
    ctx.fastmcp_context = MagicMock(fastmcp=fastmcp)
    assert await mw._resolve_canonical_tool(ctx, "listProfiles") == "listProfiles"


PUBLIC_SURFACE = (
    ("middleware", "CallLogMiddleware"),
    ("store", "CALL_LOG_ENV"),
    ("store", "call_log_path"),
    ("store", "get_call_log"),
    ("store", "read_call_log_rows"),
    ("record", "result_error"),
)


@pytest.mark.parametrize(("module", "name"), PUBLIC_SURFACE)
def test_public_name_resolves_from_the_package_root(module: str, name: str) -> None:
    """The import path callers use did not move, and each published name has one home.

    ``server_factory.py`` imports ``CallLogMiddleware`` from the package root
    and the e2e harness reads rows through the same surface; an import that
    reaches past the package into a submodule would bypass it.
    """
    bound = getattr(call_log, name)
    origin = getattr(bound, "__module__", None)
    if origin is not None:
        assert origin == f"nextdns_mcp.call_log.{module}", f"{name} resolves from {origin}, not its owning module"
    assert name in call_log.__all__, f"{name} is not in the package's public surface"


def test_package_root_reports_an_absent_name_as_absent() -> None:
    """The lazy resolver honours the module ``AttributeError`` contract.

    ``hasattr`` and ``getattr(..., default)`` stay usable on the package root,
    so a typo is an absent attribute rather than an import attempt.
    """
    with pytest.raises(AttributeError, match="has no attribute 'CallLogMiddlewar'"):
        _ = call_log.CallLogMiddlewar
    assert not hasattr(call_log, "CallLogMiddlewar")
    assert getattr(call_log, "CallLogMiddlewar", None) is None
