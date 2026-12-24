"""Host-level smoke test for generated Prefab trees (issue #422).

Unlike ``test_generative.py`` — which mocks ``execute`` and the sandbox —
this module runs generated code for real through the Deno/Pyodide sandbox
and asserts the host-contract surface the client must honor:

- the sandbox executes generated Prefab code and returns a rendered app
  (Pyodide compat),
- the renderer resource advertises the CSP domains the client must enforce
  (``resourceDomains``/``connectDomains``),
- the chart-sizing guard still rejects charts nested in tabs,
- oversized generated views are rejected during the bounded stdout read
  (nextdns-mcp#538), before full JSON decode and host validation.

Requires the Deno binary (the Prefab sandbox backend); skipped without it.
"""

import asyncio
import shutil
from typing import Any
from unittest.mock import patch

import pytest

from nextdns_mcp import generative as generative_module
from nextdns_mcp import generative_sandbox as sandbox_module
from nextdns_mcp.chart_placement import validate_chart_placement
from nextdns_mcp.constants import MAX_RESULT_BYTES
from nextdns_mcp.generative import (
    WORKER_POOL_SIZE,
    PrefabGenerativeUI,
    _build_renderer_resource,
)
from nextdns_mcp.generative_sandbox import MAX_WIRE_LINE_BYTES, SANDBOX_START_TIMEOUT
from nextdns_mcp.renderer_resource import bundled_renderer_csp

requires_deno = pytest.mark.skipif(
    shutil.which("deno") is None,
    reason="Prefab sandbox requires the Deno binary",
)

SMOKE_CODE = """with PrefabApp() as app:
    with Column(gap=4):
        Heading("Smoke Dashboard")
        BarChart(
            data=[{"month": "Jan", "q": 100}, {"month": "Feb", "q": 200}],
            series=[ChartSeries(data_key="q", label="Queries")],
            x_axis="month",
        )
"""


async def _generate_tool(gen_ui: PrefabGenerativeUI):
    """The published generate_prefab_ui tool, as a client would call it."""
    return {tool.name: tool for tool in await gen_ui.list_tools()}["generate_prefab_ui"]


@requires_deno
@pytest.mark.asyncio
async def test_host_smoke_executes_generated_tree() -> None:
    """Generated Prefab code executes in the real sandbox and renders a chart."""
    gen_ui = PrefabGenerativeUI()
    app = await (await _generate_tool(gen_ui)).fn(code=SMOKE_CODE)
    tree = app.model_dump(by_alias=True)
    assert tree["title"] == "Prefab"
    column = tree["view"]["children"][0]
    assert column["type"] == "Column"
    charts = [c for c in column["children"] if c["type"] == "BarChart"]
    assert len(charts) == 1
    assert charts[0]["data"] == [
        {"month": "Jan", "q": 100},
        {"month": "Feb", "q": 200},
    ]


@pytest.mark.asyncio
async def test_host_smoke_renderer_resource_advertises_csp() -> None:
    """The renderer resource needs no external origin: Python executes server-side."""
    resource = _build_renderer_resource(bundled_renderer_csp())
    assert resource.mime_type == "text/html;profile=mcp-app"
    assert resource.meta is not None
    csp = resource.meta["ui"]["csp"]
    assert csp == {
        "resourceDomains": [],
        "connectDomains": [],
        "frameDomains": [],
        "baseUriDomains": [],
    }


def test_host_smoke_chart_sizing_guard_rejects_charts_in_tabs() -> None:
    """Charts nested in tabs are rejected so they never render at 0px width."""
    with pytest.raises(ValueError, match="cannot be placed"):
        validate_chart_placement("with Tabs():\n    with Tab('Charts'):\n        BarChart(data=[], series=[])")


@requires_deno
@pytest.mark.asyncio
async def test_host_smoke_rejects_active_generated_trees() -> None:
    """SEC-3 (nextdns-mcp#749): active content is rejected at the server boundary.

    The sandbox executes model code with full Python, so the code imports the
    blocked names itself — the prelude allowlist is ergonomics, and this
    server-side tree validation is the actual boundary.
    """
    gen_ui = PrefabGenerativeUI()
    gen_tool = await _generate_tool(gen_ui)

    embed_code = (
        "from prefab_ui.components import Embed\n"
        "with PrefabApp() as app:\n"
        '    Embed(html="<script>alert(1)</script>")\n'
    )
    embed_result = await gen_tool.fn(code=embed_code)
    assert embed_result.is_error is True
    assert embed_result.structured_content["code"] == "invalid_argument"
    assert "Generated UI rejected" in embed_result.structured_content["error"]

    bridge_code = (
        "from prefab_ui.actions import CallTool\n"
        "with PrefabApp() as app:\n"
        "    Button(label='go', on_click=CallTool('list_profiles'))\n"
    )
    bridge_result = await gen_tool.fn(code=bridge_code)
    assert bridge_result.is_error is True
    assert bridge_result.structured_content["code"] == "invalid_argument"
    assert "Generated UI rejected" in bridge_result.structured_content["error"]

    stylesheet_code = "with PrefabApp(stylesheets=['https://evil.example/x.css']) as app:\n    Text('x')\n"
    stylesheet_result = await gen_tool.fn(code=stylesheet_code)
    assert stylesheet_result.is_error is True
    assert stylesheet_result.structured_content["code"] == "invalid_argument"
    assert "Generated UI rejected" in stylesheet_result.structured_content["error"]

    app = await gen_tool.fn(code=SMOKE_CODE)
    assert app.model_dump(by_alias=True)["title"] == "Prefab"


@requires_deno
@pytest.mark.asyncio
async def test_host_smoke_rejects_oversized_result_during_read(monkeypatch) -> None:
    """Regression (nextdns-mcp#538): a runaway view is rejected during the bounded stdout read.

    The generated Text alone exceeds MAX_WIRE_LINE_BYTES, so rejection must happen
    before the host buffers the whole line, JSON-decodes it, and validates the app.
    The decode/validation instrumentation is the discriminating assertion: with the
    unbounded ``stdout.readline()`` this ticket fixes, the oversized line IS decoded
    and handed to ``PrefabApp.from_json`` before the host-level size check fires, so
    the size assertions below fail on pre-fix code even though the error message matches.
    """
    import json as real_json

    import prefab_ui.app as prefab_app

    decoded_line_sizes: list[int] = []
    validated_wire_sizes: list[int] = []

    class _RecordingJson:
        """Stand-in for the json module in the sandbox's answer-decoding namespace."""

        JSONDecodeError = real_json.JSONDecodeError

        @staticmethod
        def dumps(*args: Any, **kwargs: Any) -> str:
            return real_json.dumps(*args, **kwargs)

        @staticmethod
        def loads(data: bytes, *args: Any, **kwargs: Any) -> Any:
            decoded_line_sizes.append(len(data))
            return real_json.loads(data, *args, **kwargs)

    real_from_json = prefab_app.PrefabApp.from_json

    def _recording_from_json(wire: Any) -> Any:
        validated_wire_sizes.append(len(real_json.dumps(wire)))
        return real_from_json(wire)

    monkeypatch.setattr(sandbox_module, "json", _RecordingJson)
    monkeypatch.setattr(prefab_app.PrefabApp, "from_json", _recording_from_json)

    gen_ui = PrefabGenerativeUI()
    gen_tool = await _generate_tool(gen_ui)
    # The string is built at runtime in the worker so the submitted code stays
    # tiny; only the serialized result exceeds the wire cap.
    oversized = f'with PrefabApp() as app:\n    with Column(gap=4):\n        Text("x" * {MAX_WIRE_LINE_BYTES + 1})\n'
    result = await gen_tool.fn(code=oversized)
    assert result.is_error is True
    assert result.structured_content["code"] == "response_too_large"
    assert "result exceeds maximum size" in result.structured_content["error"]

    assert all(size <= MAX_WIRE_LINE_BYTES for size in decoded_line_sizes)
    assert all(size <= MAX_WIRE_LINE_BYTES for size in validated_wire_sizes)

    app = await gen_tool.fn(code=SMOKE_CODE)
    assert app.model_dump(by_alias=True)["title"] == "Prefab"


@requires_deno
@pytest.mark.asyncio
async def test_host_smoke_result_just_under_limit_succeeds() -> None:
    """A view whose wire stays within MAX_RESULT_BYTES is not falsely rejected."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = await _generate_tool(gen_ui)
    # Build the near-limit string at runtime so the code stays under MAX_CODE_BYTES;
    # the serialized wire stays just inside MAX_RESULT_BYTES.
    text_len = MAX_RESULT_BYTES - 4096
    code = f'with PrefabApp() as app:\n    with Column(gap=4):\n        Text("x" * {text_len})\n'
    app = await gen_tool.fn(code=code)
    assert app.model_dump(by_alias=True)["title"] == "Prefab"


@requires_deno
@pytest.mark.asyncio
async def test_host_smoke_state_does_not_leak_between_calls() -> None:
    """Mutating shared interpreter state in one call cannot poison the next (issue #541)."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = await _generate_tool(gen_ui)

    poison = """import builtins
builtins._nextdns_poison = "injected"
with PrefabApp() as app:
    Heading("poison")
"""
    probe = """import builtins
with PrefabApp() as app:
    Text(str(getattr(builtins, "_nextdns_poison", "clean")))
"""
    await gen_tool.fn(code=poison)
    app = await gen_tool.fn(code=probe)
    tree = app.model_dump(by_alias=True)
    text = tree["view"]["children"][0]
    assert text["type"] == "Text"
    assert text["content"] == "clean"


@requires_deno
@pytest.mark.asyncio
async def test_host_smoke_pooled_workers_serve_renders_without_state_leak() -> None:
    """Pre-started pool workers render without request-path cold start and stay single-use (issue #996).

    Entering the provider lifespan pre-starts the idle pool; both renders are
    served from that pool, and the second render cannot see state injected by
    the first.
    """
    gen_ui = PrefabGenerativeUI()
    gen_tool = await _generate_tool(gen_ui)

    poison = """import builtins
builtins._nextdns_poison = "injected"
with PrefabApp() as app:
    Heading("poison")
"""
    probe = """import builtins
with PrefabApp() as app:
    Text(str(getattr(builtins, "_nextdns_poison", "clean")))
"""
    async with gen_ui.lifespan():
        async with asyncio.timeout(SANDBOX_START_TIMEOUT + 5):
            while len(gen_ui._ready_workers) < WORKER_POOL_SIZE:
                await asyncio.sleep(0.05)
        pooled_order = list(gen_ui._ready_workers)
        pooled = set(pooled_order)

        with patch.object(
            generative_module, "_execute_within_budget", wraps=generative_module._execute_within_budget
        ) as exec_spy:
            await gen_tool.fn(code=poison)
            app = await gen_tool.fn(code=probe)

        # The renders are served by the pooled workers, not a freshly cold-started one.
        assert [call.args[2] for call in exec_spy.call_args_list] == pooled_order

        text = app.model_dump(by_alias=True)["view"]["children"][0]
        assert text["content"] == "clean"
        assert pooled.isdisjoint(gen_ui._ready_workers)
