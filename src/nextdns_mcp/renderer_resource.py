"""Shared bundled Prefab renderer loader and fail-closed CSP.

Both the composite tools' renderer resource and the generative UI provider
serve the same self-contained Prefab document under an empty CSP: generated
Python executes in the server-side Deno sandbox, never in the browser.

SPDX-License-Identifier: MIT
"""

from functools import cache

from fastmcp.apps.config import ResourceCSP


@cache
def bundled_renderer_html() -> str:
    """Read the packaged renderer document once per process, on first resource read.

    ``prefab_ui`` stays lazily imported so catalog-only processes never load the
    Prefab UI tree (issue #780), and memoizing keeps both UI surfaces from
    re-reading and UTF-8-decoding the multi-megabyte bundle per fetch.
    Upstream's ``get_generative_renderer_html`` delegates directly to
    ``get_renderer_html``; a unit test pins that equivalence (ADR 0008).
    """
    from prefab_ui.renderer import get_renderer_html

    return get_renderer_html(mode="bundled")


def bundled_renderer_csp() -> ResourceCSP:
    """CSP for the bundled renderer: Python runs in the server sandbox, not here.

    The bundle carries a browser-side Pyodide streaming bridge, but no external
    origin is needed to display a completed result. An empty CSP keeps that
    bridge from fetching its loader, so partial tool input cannot execute Python
    in the browser while the guarded Deno sandbox remains the only executor.
    """
    return ResourceCSP(
        resource_domains=[],
        connect_domains=[],
        frame_domains=[],
        base_uri_domains=[],
    )
