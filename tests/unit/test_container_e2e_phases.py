"""Unit tests for the security-toggle phase in ``scripts/container_e2e_phases.py``.

Covers ``_restore_security_key`` and the ``_verify_one_toggle`` round-trip when
the settings document omits a toggle key (issue #983).
"""

from pathlib import Path
from unittest.mock import ANY, AsyncMock, patch

import pytest

from scripts import container_e2e_phases as phases
from scripts.run_container_e2e import ContainerE2ERunner, ContainerTarget, PacingConfig, RunnerConfig


@pytest.fixture
def runner(tmp_path: Path) -> ContainerE2ERunner:
    return ContainerE2ERunner(
        RunnerConfig(
            target=ContainerTarget(endpoint="http://127.0.0.1:8000/mcp", variant="slim", artifacts_dir=tmp_path),
            pacing=PacingConfig(rate_limit_backoff=(0.0,), read_delay=0.0, write_delay=0.0, phase_cooldown=0.0),
        )
    )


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
async def test_verify_one_toggle_restores_an_absent_key_after_a_failed_patch(runner: ContainerE2ERunner):
    """A failed PATCH call still cleans up: the write may have landed anyway.

    The transport reports failure when it never got a response back, and the
    service can have applied the write in that window. Skipping the restore
    here could leave the toggle switched on in the operator's profile, so the
    cleanup contract keeps the attempt.
    """
    with (
        patch.object(phases, "_get_security_settings", new=AsyncMock(return_value={})),
        patch.object(
            phases, "_patch_security_key", new=AsyncMock(return_value=(False, "HTTP 400: rejected"))
        ) as patch_key,
    ):
        verdict = await phases._verify_one_toggle(runner, AsyncMock(), "prof", "dnssec")

    assert verdict.startswith("REJECTED (HTTP 400")
    assert [c.args[2:] for c in patch_key.await_args_list] == [("prof", "dnssec", True), ("prof", "dnssec", False)]


@pytest.mark.asyncio
async def test_verify_one_toggle_skips_restore_after_a_silent_reject_for_an_absent_key(runner: ContainerE2ERunner):
    """A silently rejected True-patch on an omitted key must not create the key.

    The patch came back 200 but the re-GET still omits the key, so nothing
    landed: restoring anyway writes ``key: False`` into a profile that never
    carried the key.
    """
    with (
        patch.object(phases, "_get_security_settings", new=AsyncMock(side_effect=[{}, {}])),
        patch.object(phases, "_patch_security_key", new=AsyncMock(return_value=(True, ""))) as patch_key,
    ):
        verdict = await phases._verify_one_toggle(runner, AsyncMock(), "prof", "dnssec")

    assert verdict.startswith("REJECTED-SILENT")
    assert [c.args[2:] for c in patch_key.await_args_list] == [("prof", "dnssec", True)]


@pytest.mark.asyncio
async def test_verify_one_toggle_restores_an_absent_key_when_the_re_read_fails(runner: ContainerE2ERunner):
    """An indeterminate verdict still restores: the patch may have landed.

    The True-patch returned 200 and the post-patch re-GET failed, so nothing
    proves the key is off. Skipping the restore here would leave the toggle on
    in the operator's profile — the outcome the restore exists to prevent.
    """
    with (
        patch.object(phases, "_get_security_settings", new=AsyncMock(side_effect=[{}, None])),
        patch.object(phases, "_patch_security_key", new=AsyncMock(return_value=(True, ""))) as patch_key,
    ):
        verdict = await phases._verify_one_toggle(runner, AsyncMock(), "prof", "dnssec")

    assert verdict == "ERROR-RE-READ"
    assert [c.args[2:] for c in patch_key.await_args_list] == [("prof", "dnssec", True), ("prof", "dnssec", False)]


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
