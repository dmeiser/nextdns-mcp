"""Unit tests for the security-toggle phase in ``scripts/container_e2e_phases.py``.

Covers ``_restore_security_key`` and the ``_verify_one_toggle`` round-trip when
the settings document omits a toggle key (issue #983).
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, patch

import pytest
from mcp.types import Tool, ToolAnnotations

from scripts import container_e2e_phases as phases
from scripts.run_container_e2e import ContainerE2ERunner


@pytest.mark.asyncio
async def test_restore_security_key_restores_an_absent_key_to_false(runner: ContainerE2ERunner):
    """A key the settings document never carried still goes back to False.

    The True-patch itself creates the key, so skipping the restore for an
    originally absent key leaves the toggle switched on in the operator's
    profile: the docstring promises False, and the read-back that follows the
    restore is graded against that promise.
    """
    with patch.object(phases, "_patch_security_key", new=AsyncMock(return_value=(True, ""))) as patch_key:
        await phases._restore_security_key(
            runner, AsyncMock(), "prof", "dnssec", key_was_present=False, original_value=None
        )

    patch_key.assert_awaited_once_with(ANY, ANY, "prof", "dnssec", False)


@pytest.mark.asyncio
async def test_restore_security_key_keeps_an_original_true_value(runner: ContainerE2ERunner):
    """A key that was already on is restored to on, not to False."""
    with patch.object(phases, "_patch_security_key", new=AsyncMock(return_value=(True, ""))) as patch_key:
        await phases._restore_security_key(runner, AsyncMock(), "prof", "threat_intel", True, True)

    patch_key.assert_awaited_once_with(ANY, ANY, "prof", "threat_intel", True)


@pytest.mark.asyncio
async def test_restore_security_key_restores_a_present_null_value_to_false(runner: ContainerE2ERunner):
    """A key carried as null is treated as off, the same as an absent one."""
    with patch.object(phases, "_patch_security_key", new=AsyncMock(return_value=(True, ""))) as patch_key:
        await phases._restore_security_key(runner, AsyncMock(), "prof", "safe_search", True, None)

    patch_key.assert_awaited_once_with(ANY, ANY, "prof", "safe_search", False)


@pytest.mark.asyncio
async def test_verify_one_toggle_restores_a_key_the_settings_omitted(runner: ContainerE2ERunner):
    """The toggle round-trip leaves an omitted key off, through the real read path.

    The first GET answers without the key at all, the True-patch is accepted,
    the re-GET sees it, and the finally-block restore has to clear it again.
    """
    with (
        patch.object(phases, "_get_security_settings", new=AsyncMock(side_effect=[{}, {"dnssec": True}])),
        patch.object(phases, "_patch_security_key", new=AsyncMock(return_value=(True, ""))) as patch_key,
    ):
        verdict = await phases._verify_one_toggle(runner, AsyncMock(), "prof", "dnssec")

    assert verdict == "ACCEPTED"
    assert [c.args[2:] for c in patch_key.await_args_list] == [("prof", "dnssec", True), ("prof", "dnssec", False)]


def _wire_tool(
    name: str,
    meta: dict[str, Any] | None = None,
    annotations: ToolAnnotations | None = None,
) -> Tool:
    return Tool(name=name, description="", input_schema={}, _meta=meta, annotations=annotations)


def _app_tool(
    name: str, visibility: list[str] | None = None, read_only: bool | None = True, *, with_visibility: bool = True
) -> Tool:
    vis = visibility if visibility is not None else ["app"]
    meta = {"ui": {"visibility": vis}} if with_visibility else None
    annotations = ToolAnnotations(read_only_hint=read_only) if read_only is not None else None
    return _wire_tool(name, meta=meta, annotations=annotations)


def _session_listing(tools: list[Tool]) -> AsyncMock:
    session = AsyncMock()
    session.list_tools.return_value = SimpleNamespace(tools=tools)
    return session


@pytest.mark.asyncio
async def test_preflight_accepts_model_tools_plus_annotated_app_only(runner: ContainerE2ERunner) -> None:
    from nextdns_mcp.catalog import analytics_app_only_tool_names

    runner.expected_tools = ["getLogs"]
    app_names = analytics_app_only_tool_names()
    tools = [_wire_tool("getLogs"), *[_app_tool(name) for name in app_names]]
    session = _session_listing(tools)

    assert await phases.preflight(runner, session) is True
    assert set(runner.tool_schemas) == {"getLogs", *app_names}


@pytest.mark.asyncio
async def test_preflight_rejects_missing_app_only_callbacks(runner: ContainerE2ERunner) -> None:
    runner.expected_tools = ["getLogs"]
    assert await phases.preflight(runner, _session_listing([_wire_tool("getLogs")])) is False


@pytest.mark.asyncio
async def test_preflight_rejects_extra_tools(runner: ContainerE2ERunner) -> None:
    from nextdns_mcp.catalog import analytics_app_only_tool_names

    runner.expected_tools = ["getLogs"]
    tools = [
        _wire_tool("getLogs"),
        *[_app_tool(name) for name in analytics_app_only_tool_names()],
        _wire_tool("unexpectedTool"),
    ]
    assert await phases.preflight(runner, _session_listing(tools)) is False


@pytest.mark.asyncio
async def test_preflight_rejects_app_only_tools_with_bad_metadata(runner: ContainerE2ERunner) -> None:
    runner.expected_tools = ["getLogs"]
    tools = [
        _wire_tool("getLogs"),
        _app_tool("refreshDashboardSection", with_visibility=False, read_only=None),
        _app_tool("domainLookup", visibility=["model"], read_only=False),
    ]
    assert await phases.preflight(runner, _session_listing(tools)) is False

    mixed_tools = [
        _wire_tool("getLogs"),
        _wire_tool("refreshDashboardSection", meta={"ui": None}, annotations=ToolAnnotations(read_only_hint=True)),
        _app_tool("domainLookup", visibility=["app"], read_only=True),
    ]
    assert await phases.preflight(runner, _session_listing(mixed_tools)) is False
