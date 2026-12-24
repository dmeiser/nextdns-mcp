"""Interactive analytics dashboard built on ``FastMCPApp("analytics")``.

SPDX-License-Identifier: MIT
"""

from typing import TYPE_CHECKING, Any

from .constants import DASHBOARD_SECTION_ENDPOINTS, DASHBOARD_SECTIONS, DashboardSection

if TYPE_CHECKING:
    from .tool import overviewDashboard

__all__ = ["DASHBOARD_SECTIONS", "DASHBOARD_SECTION_ENDPOINTS", "DashboardSection", "overviewDashboard"]


def __getattr__(name: str) -> Any:
    """Resolve ``overviewDashboard`` lazily so reading metadata never imports ``prefab_ui``."""
    if name == "overviewDashboard":
        from .tool import overviewDashboard

        return overviewDashboard
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
