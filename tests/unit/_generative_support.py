"""Shared doubles for the four generative suites.

``test_generative.py``, ``test_generative_sandbox.py``,
``test_generative_tree_validation.py``, and
``test_generative_payload_reuse.py`` drive different halves of the
Prefab generative pipeline but share three small doubles: every tool a
provider publishes keyed by name, a stubbed sandbox worker exposing the
lifecycle surface the provider calls, and a passive ``PrefabApp``
shaped like real ``execute`` output. Keeping one copy here means a
provider-surface change lands in all four suites at once instead of
drifting between four hand-copied helpers.

SPDX-License-Identifier: MIT
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from prefab_ui.app import PrefabApp

from nextdns_mcp.generative import PrefabGenerativeUI


async def tool_map(gen_ui: PrefabGenerativeUI) -> dict[str, Any]:
    """Every tool this provider publishes, keyed by name."""
    return {tool.name: tool for tool in await gen_ui.list_tools()}


def stub_worker() -> MagicMock:
    """A worker double exposing the lifecycle surface the provider calls."""
    worker = MagicMock(name="worker")
    worker.start = AsyncMock()
    return worker


def passive_app() -> PrefabApp:
    """A passive PrefabApp shaped like real execute output (from_json of a wire dict)."""
    return PrefabApp.from_json(
        {
            "view": {
                "type": "Column",
                "children": [
                    {"type": "Text", "content": "hello"},
                    {"type": "Link", "content": "docs", "href": "https://nextdns.io"},
                ],
            },
            "state": {"count": 1},
        }
    )
