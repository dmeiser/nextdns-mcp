"""Single canonical content-hashed bundled Prefab renderer and dual-layer CSP.

Reads the packaged ``prefab_ui/renderer/app.html`` via ``importlib.util.find_spec``
so building the server and computing the canonical content-hashed URI never
imports ``prefab_ui`` into ``sys.modules`` (ADR 0004, ADR 0005).

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import hashlib
import importlib.util
from functools import cache
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.apps.config import AppConfig, ResourceCSP, app_config_to_meta_dict
from fastmcp.resources.base import Resource
from fastmcp.utilities.mime import UI_MIME_TYPE
from pydantic import AnyUrl

# Defense in depth (ADR 0005): hosts that ignore MCP ResourceCSP metadata still
# enforce the empty-origin policy from the document itself, so the latent
# browser-side Pyodide bridge cannot fetch external loaders.
BUNDLED_RENDERER_CSP_META = (
    '<meta http-equiv="Content-Security-Policy" '
    "content=\"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:;\">"
)


def _find_bundled_html_path() -> Path:
    spec = importlib.util.find_spec("prefab_ui")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("prefab_ui package could not be located")
    for location in spec.submodule_search_locations:
        candidate = Path(location) / "renderer" / "app.html"
        if candidate.is_file():
            return candidate
    raise RuntimeError("prefab_ui bundled renderer app.html not found")


@cache
def bundled_renderer_html() -> str:
    """Return the bundled renderer HTML with the CSP meta tag injected here rather
    than at call sites, so the resource body, the content-hash URI, and the rendered
    iframe all carry the same policy-carrying bytes."""
    raw = _find_bundled_html_path().read_text(encoding="utf-8")
    return raw.replace("<head>", f"<head>\n    {BUNDLED_RENDERER_CSP_META}", 1)


@cache
def canonical_renderer_uri() -> str:
    """Content-hash URI over the final CSP-injected HTML: the digest covers exactly
    the bytes a host renders, so a cached renderer entry can never outlive its policy."""
    digest = hashlib.sha256(bundled_renderer_html().encode("utf-8")).hexdigest()[:12]
    return f"ui://nextdns/renderer-{digest}.html"


def bundled_renderer_csp() -> ResourceCSP:
    """Explicit empty ResourceCSP so the renderer iframe permits no external origins."""
    return ResourceCSP(
        resource_domains=[],
        connect_domains=[],
        frame_domains=[],
        base_uri_domains=[],
    )


def build_renderer_resource(uri: str | None = None) -> Resource:
    """One canonical, content-hashed URI per renderer build, with the empty-origin
    policy published as ``_meta.ui.csp`` so spec-compliant hosts enforce it without
    relying on the in-document meta tag."""
    target_uri = uri if uri is not None else canonical_renderer_uri()
    return Resource.from_function(
        bundled_renderer_html,
        uri=AnyUrl(target_uri),
        name="NextDNS Prefab Renderer",
        mime_type=UI_MIME_TYPE,
        meta={"ui": app_config_to_meta_dict(AppConfig(csp=bundled_renderer_csp()))},
    )


def register_canonical_renderer(server: FastMCP) -> str:
    """Register the single canonical renderer resource on ``server`` and return its URI."""
    server.add_resource(build_renderer_resource())
    return canonical_renderer_uri()
