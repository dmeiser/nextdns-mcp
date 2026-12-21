"""Shared config builder for the ``test_run_container_e2e*`` suites.

The runner, health, and generative-UI suites each carried a verbatim copy of
``_make_config`` and the ``runner`` fixture. The builder lives here once; the
``runner`` fixture itself is registered in ``tests/unit/conftest.py`` so every
suite (including ``test_container_e2e_phases.py``) gets the same instance
shape without redefining it.

SPDX-License-Identifier: MIT
"""

from pathlib import Path

from scripts.run_container_e2e import ContainerTarget, PacingConfig, RunMode, RunnerConfig


def make_runner_config(
    tmp_path: Path,
    *,
    mode: RunMode = RunMode.SUITE,
    allow_live_writes: bool = False,
    plot_profile: str = "",
    pacing: PacingConfig | None = None,
) -> RunnerConfig:
    """Build a grouped RunnerConfig with pacing off for deterministic tests."""
    return RunnerConfig(
        target=ContainerTarget(endpoint="http://127.0.0.1:8000/mcp", variant="slim", artifacts_dir=tmp_path),
        mode=mode,
        allow_live_writes=allow_live_writes,
        plot_profile=plot_profile,
        pacing=pacing or PacingConfig(rate_limit_backoff=(0.0,), read_delay=0.0, write_delay=0.0, phase_cooldown=0.0),
    )
