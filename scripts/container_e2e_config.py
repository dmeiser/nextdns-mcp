"""Configuration, run mode, and pacing policy for the container E2E runner.

SPDX-License-Identifier: MIT

Grouped value objects and logging helpers shared by the container E2E
validation, transport, phase, and orchestration modules.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))  # pragma: no cover  # repo root is on sys.path under pytest
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))  # pragma: no cover  # src/ is on sys.path under pytest

RATE_LIMIT_BACKOFF: tuple[float, ...] = (30.0, 60.0, 120.0, 300.0, 600.0)
DEFAULT_MAX_RETRIES: int = len(RATE_LIMIT_BACKOFF) + 1
# A single advertised Retry-After is a stall, not a hint: the suite holds a
# queued run in the ``nextdns-live-api`` concurrency group while it sleeps,
# so an extreme value would delay every ref queued behind it.
MAX_ADVERTISED_RETRY_AFTER_SECONDS: float = 600.0
# Suite-wide ceiling on time spent sleeping inside 429 retries. The ladder
# above is per tool call; without a suite ceiling, five throttled tools
# could each burn the whole ladder and exhaust the job's timeout budget.
RATE_LIMIT_WAIT_BUDGET_SECONDS: float = 1200.0
READ_PACE_SECONDS: float = 0.15
WRITE_PACE_SECONDS: float = 0.35
PHASE_COOLDOWN_SECONDS: float = 3.0
ADAPTIVE_PACE_MULTIPLIER: float = 2.0
ADAPTIVE_PACE_CAP_SECONDS: float = 2.0

RATE_LIMIT_STATUS = 429
RATE_LIMIT_UPSTREAM_CODE = "rateLimit"

RED = "\033[0;31m"
GREEN = "\033[0;32m"
YELLOW = "\033[1;33m"
BLUE = "\033[0;34m"
NC = "\033[0m"


def log_info(msg: str) -> None:
    print(f"{BLUE}[INFO]{NC} {msg}", file=sys.stderr)


def log_success(msg: str) -> None:
    print(f"{GREEN}[SUCCESS]{NC} {msg}", file=sys.stderr)


def log_warn(msg: str) -> None:
    print(f"{YELLOW}[WARN]{NC} {msg}", file=sys.stderr)


def log_error(msg: str) -> None:
    print(f"{RED}[ERROR]{NC} {msg}", file=sys.stderr)


class RunMode(StrEnum):
    """Which container E2E check the run executes."""

    SUITE = "suite"
    HEALTH_ONLY = "health-only"
    GENERATIVE_UI_ONLY = "generative-ui-only"


@dataclass(frozen=True)
class PacingConfig:
    """Inter-call pacing and upstream 429 backoff settings."""

    rate_limit_backoff: tuple[float, ...] = RATE_LIMIT_BACKOFF
    rate_limit_wait_budget_seconds: float = RATE_LIMIT_WAIT_BUDGET_SECONDS
    read_delay: float = READ_PACE_SECONDS
    write_delay: float = WRITE_PACE_SECONDS
    phase_cooldown: float = PHASE_COOLDOWN_SECONDS


@dataclass(frozen=True)
class ContainerTarget:
    """The served container and the HTTP probes aimed at it."""

    endpoint: str
    variant: str
    artifacts_dir: Path
    health_url: str = ""
    api_key: str = ""
    expect_health_ok: bool = True

    @property
    def resolved_health_url(self) -> str:
        """Explicit health URL, or /health beside the /mcp endpoint."""
        return self.health_url or f"{self.endpoint.rsplit('/', 1)[0]}/health"


@dataclass(frozen=True)
class RunnerConfig:
    """Everything a ContainerE2ERunner needs for one mode of execution."""

    target: ContainerTarget
    mode: RunMode = RunMode.SUITE
    allow_live_writes: bool = False
    plot_profile: str = ""
    pacing: PacingConfig = field(default_factory=PacingConfig)
