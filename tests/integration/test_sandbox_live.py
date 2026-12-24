"""Tier-2 live Deno/Pyodide sandbox integration tests (ADR 0002, ADR 0011).

Executes all 10 canonical recipes, negative usability checks, adversarial
security rejections, and the 10-render cross-call hermeticity canary against
the real Deno+Pyodide sandbox using the persistent local cache.
"""

from __future__ import annotations

import asyncio
import shutil
from typing import Any

import pytest

from nextdns_mcp.apps.generative import CANONICAL_RECIPES
from nextdns_mcp.apps.generative.provider import WORKER_POOL_SIZE, PrefabGenerativeUI
from nextdns_mcp.apps.generative.sandbox import MAX_WIRE_LINE_BYTES, SANDBOX_START_TIMEOUT
from nextdns_mcp.constants import MAX_RESULT_BYTES

requires_deno = pytest.mark.skipif(shutil.which("deno") is None, reason="Live sandbox tests require deno")


async def _gen_tool(provider: PrefabGenerativeUI) -> Any:
    return {tool.name: tool for tool in await provider.list_tools()}["generate_prefab_ui"]


@requires_deno
@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "code", "data"), CANONICAL_RECIPES, ids=[r[0] for r in CANONICAL_RECIPES])
async def test_live_canonical_recipe_renders_and_validates(name: str, code: str, data: dict[str, Any]) -> None:
    provider = PrefabGenerativeUI()
    tool = await _gen_tool(provider)
    result = await tool.fn(code=code, data=data)
    assert result.is_error is False, f"recipe {name} failed: {result.structured_content}"
    assert result.structured_content["$prefab"] == {"version": "0.3"}
    assert "view" in result.structured_content


@requires_deno
@pytest.mark.asyncio
async def test_live_negative_usability_and_adversarial_rejections() -> None:
    provider = PrefabGenerativeUI()
    tool = await _gen_tool(provider)

    # Negative usability checks.
    bad_search = await tool.fn(code="with PrefabApp() as app:\n    DataTable(columns=[], rows=[], searchable=True)\n")
    assert bad_search.is_error is True and "did you mean 'search'" in bad_search.structured_content["error"]

    bad_call_tool = await tool.fn(code="with PrefabApp() as app:\n    CallTool('listProfiles', result_key='r')\n")
    assert bad_call_tool.is_error is True and "result_key" in bad_call_tool.structured_content["error"]

    bad_tab = await tool.fn(code="with PrefabApp() as app:\n    with Tab('A'):\n        BarChart(data=[], series=[])\n")
    assert bad_tab.is_error is True and "cannot be placed inside" in bad_tab.structured_content["error"]

    bad_state = await tool.fn(code='with PrefabApp(state={"$admin": True}) as app:\n    Text("x")\n')
    assert bad_state.is_error is True
    assert "$" in bad_state.structured_content["error"] or "reserved" in bad_state.structured_content["error"].lower()

    # Adversarial security rejections (including aliased imports bypassing AST pre-check).
    for code in [
        "from prefab_ui.components import Embed as E\nwith PrefabApp() as app:\n    E(html='<script>1</script>')\n",
        (
            "from prefab_ui.actions import CallTool as CT\n"
            "with PrefabApp() as app:\n"
            "    Button(label='x', on_click=CT('a'))\n"
        ),
        "from prefab_ui.components import Svg as S\nwith PrefabApp() as app:\n    S(content='<svg/>')\n",
        "with PrefabApp(stylesheets=['https://evil.example/x.css']) as app:\n    Text('x')\n",
        'with PrefabApp() as app:\n    DataTable(columns=[], rows=[{"x": {"type": "Embed", "html": "1"}}])\n',
        (
            "with PrefabApp() as app:\n"
            '    PieChart(data=[{"name": "x};}body{color:red}", "value": 1}], data_key="value", name_key="name")\n'
        ),
    ]:
        res = await tool.fn(code=code)
        assert res.is_error is True, f"adversarial payload was not rejected: {code}"
        assert res.structured_content["code"] == "invalid_argument"


@requires_deno
@pytest.mark.asyncio
async def test_live_slice_chart_reactive_data_rejected() -> None:
    """G1 end-to-end: reactive slice-chart data resolves client-side *after*
    validation, so state-carried labels would bypass the delimiter-free gate
    and inject CSS. PieChart/RadialChart must demand literal ``data`` lists
    through the full sandbox path, not just in unit tests."""
    provider = PrefabGenerativeUI()
    tool = await _gen_tool(provider)

    reactive = await tool.fn(
        code=(
            'with PrefabApp(state={"slices": [{"name": "x};}body{color:red}", "value": 1}]}) as app:\n'
            '    PieChart(data=Rx("slices"), data_key="value", name_key="name")\n'
        )
    )
    assert reactive.is_error is True, f"reactive slice data slipped through: {reactive.structured_content}"
    assert reactive.structured_content["code"] == "invalid_argument"
    assert "literal" in reactive.structured_content["error"]

    # RadialChart is held to the same rule.
    radial = await tool.fn(
        code=(
            'with PrefabApp(state={"rows": [{"name": "ok", "value": 1}]}) as app:\n'
            '    RadialChart(data=Rx("rows"), data_key="value", name_key="name")\n'
        )
    )
    assert radial.is_error is True and "literal" in radial.structured_content["error"]

    # Literal slice data still renders through the sandbox untouched.
    literal = await tool.fn(
        code=(
            "with PrefabApp() as app:\n"
            '    PieChart(data=[{"name": "Allowed", "value": 80}, {"name": "Blocked", "value": 20}], '
            'data_key="value", name_key="name")\n'
        )
    )
    assert literal.is_error is False, f"literal pie chart failed: {literal.structured_content}"
    assert literal.structured_content["$prefab"] == {"version": "0.3"}


@requires_deno
@pytest.mark.asyncio
async def test_live_oversized_result_and_near_limit_bounds() -> None:
    provider = PrefabGenerativeUI()
    tool = await _gen_tool(provider)

    oversized = f'with PrefabApp() as app:\n    with Column(gap=4):\n        Text("x" * {MAX_WIRE_LINE_BYTES + 1})\n'
    res = await tool.fn(code=oversized)
    assert res.is_error is True
    assert res.structured_content["code"] == "response_too_large"

    ok_len = MAX_RESULT_BYTES - 4096
    near = f'with PrefabApp() as app:\n    with Column(gap=4):\n        Text("x" * {ok_len})\n'
    ok_res = await tool.fn(code=near)
    assert ok_res.is_error is False
    assert ok_res.structured_content["$prefab"] == {"version": "0.3"}


@requires_deno
@pytest.mark.asyncio
async def test_live_nested_unnamed_container_root_selection() -> None:
    """Root selection walks the full component tree, not just direct children.

    Regression: a component nested inside an unnamed intermediate container used
    to win ``_roots[-1]`` over the container it was attached to.
    """
    provider = PrefabGenerativeUI()
    tool = await _gen_tool(provider)
    res = await tool.fn(code='view = Column()\nbtn = Button(label="Hi")\nview.children.append(Card(children=[btn]))\n')
    assert res.is_error is False, f"nested root selection failed: {res.structured_content}"
    view = res.structured_content["view"]
    assert view["type"] == "Column"
    card = view["children"][0]
    assert card["type"] == "Card"
    assert card["children"][0]["type"] == "Button"
    assert card["children"][0]["label"] == "Hi"


@requires_deno
@pytest.mark.asyncio
async def test_live_non_ascii_text_is_measured_as_raw_utf8() -> None:
    """The worker serializes with ensure_ascii=False so wire size matches real UTF-8.

    With ``\\uXXXX`` escapes the same payload inflates 2-3x and would blow the
    wire-line cap; compact raw UTF-8 measures identically against
    ``MAX_WIRE_LINE_BYTES`` and ``wire_size_bytes()``.
    """
    provider = PrefabGenerativeUI()
    tool = await _gen_tool(provider)

    # Non-ASCII content round-trips verbatim through the worker's JSON line.
    res = await tool.fn(code="with PrefabApp() as app:\n    Text('やほ 🎉')\n")
    assert res.is_error is False
    assert res.structured_content["view"]["children"][0]["content"] == "やほ 🎉"

    # 84k CJK chars fit the 256 KiB result cap as raw UTF-8 (3 bytes/char) but
    # would exceed the 260 KiB wire-line cap as \uXXXX escapes (6 bytes/char).
    big = await tool.fn(code="with PrefabApp() as app:\n    Text(msg + msg + msg + msg)\n", data={"msg": "あ" * 21000})
    assert big.is_error is False, f"raw UTF-8 wire mis-measured: {big.structured_content}"
    assert big.structured_content["view"]["children"][0]["content"] == "あ" * 84000


@requires_deno
@pytest.mark.asyncio
async def test_live_ten_render_hermeticity_canary() -> None:
    """Interleave Card.EVIL and builtins.PWNED mutations with clean probes across 10 pooled renders."""
    poison = (
        "import builtins\nCard.EVIL = 'poisoned'\nbuiltins.PWNED = True\nwith PrefabApp() as app:\n    Text('poison')\n"
    )
    probe = (
        "import builtins\n"
        "ev = getattr(Card, 'EVIL', 'clean')\n"
        "pw = getattr(builtins, 'PWNED', False)\n"
        "with PrefabApp() as app:\n"
        "    Text(f'{ev}:{pw}')\n"
    )
    provider = PrefabGenerativeUI()
    tool = await _gen_tool(provider)
    async with provider.lifespan():
        async with asyncio.timeout(SANDBOX_START_TIMEOUT + 5):
            while len(provider._ready_workers) < WORKER_POOL_SIZE:
                await asyncio.sleep(0.05)
        for idx in range(10):
            if idx % 2 == 0:
                res = await tool.fn(code=poison)
                assert res.is_error is False
            else:
                res = await tool.fn(code=probe)
                assert res.is_error is False
                content = res.structured_content["view"]["children"][0]["content"]
                assert content == "clean:False", f"cross-call state leak on render {idx}: {content!r}"
