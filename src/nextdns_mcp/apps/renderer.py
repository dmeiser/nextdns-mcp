"""Single canonical content-hashed bundled Prefab renderer and dual-layer CSP.

Reads the packaged ``prefab_ui/renderer/app.html`` via ``importlib.util.find_spec``
so building the server and computing the canonical content-hashed URI never
imports ``prefab_ui`` into ``sys.modules`` (ADR 0004, ADR 0005).

The upstream document is ~6.7 MB, over the 5 MB record ceiling MCP Apps hosts
enforce (Open WebUI refuses UI resources at or above 5 MB), so ``bundled_renderer_html``
repacks its inline JS and CSS bodies as a deterministic self-extracting
gzip+base64 document (~2.46 MB) that unpacks client-side through
``DecompressionStream("gzip")`` under the same empty-origin, no-``'unsafe-eval'``
CSP: no ``Blob``, ``fetch``, or ``eval`` is needed to run the bundle.
"""

from __future__ import annotations

import base64
import gzip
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

# The decimal 5 MB record ceiling MCP Apps hosts enforce on UI resources
# (Open WebUI refuses records at or above it). The packed document stays
# strictly below it; the unit tests pin that bound against every upstream
# bundle growth.
MAX_RENDERER_HTML_BYTES = 5_000_000

# Level 6 is where deflate's ratio saturates on the minified bundle, and
# ``mtime=0`` pins the gzip header so packing is byte-identical across runs,
# processes, and machines - the content-hash URI must never drift or hosts'
# URI-keyed resource caches would outlive the document they certified.
_RENDERER_GZIP_LEVEL = 6

# The self-extracting document: the upstream bundle's two inline bodies travel
# as inert ``text/plain`` payload slots (base64 can never contain ``</script>``,
# so the slots cannot be cut short, and no JS parser ever touches a 2.4 MB
# literal), and one bootstrap unpacks them under the document's own CSP.
_RENDERER_DOCUMENT = """<!doctype html>
<html lang="en">
  <head>
    __CSP_META__
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>Prefab</title>
  </head>
  <body>
    <div id="root"></div>
    <script type="text/plain" id="prefab-css">__CSS_PAYLOAD__</script>
    <script type="text/plain" id="prefab-js">__JS_PAYLOAD__</script>
    <script>
      (async () => {
        const cssSlot = document.getElementById("prefab-css");
        const jsSlot = document.getElementById("prefab-js");
        if (!cssSlot || !jsSlot) {
          return;
        }
        const cssB64 = cssSlot.textContent;
        const jsB64 = jsSlot.textContent;
        // Free the megabytes of base64 DOM text before decoding anything.
        cssSlot.remove();
        jsSlot.remove();
        const decode = (b64) => {
          if (typeof Uint8Array.fromBase64 === "function") {
            return Uint8Array.fromBase64(b64);
          }
          const bin = atob(b64);
          const out = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i += 1) {
            out[i] = bin.charCodeAt(i);
          }
          return out;
        };
        const inflate = async (bytes) => {
          const ds = new DecompressionStream("gzip");
          const writer = ds.writable.getWriter();
          // Start the write before draining: awaiting close() before the
          // first read() would let the ~6.7 MB decompressed stream fill the
          // writer's buffer and deadlock the bootstrap.
          const writeDone = writer.write(bytes).then(() => writer.close());
          const reader = ds.readable.getReader();
          const decoder = new TextDecoder();
          let text = "";
          for (;;) {
            const chunk = await reader.read();
            if (chunk.done) {
              break;
            }
            text += decoder.decode(chunk.value, { stream: true });
          }
          text += decoder.decode();
          await writeDone;
          return text;
        };
        // Gunzip CSS and JS concurrently; the stylesheet lands in head first
        // so the app never paints a flash of unstyled content.
        const [css, js] = await Promise.all([inflate(decode(cssB64)), inflate(decode(jsB64))]);
        const style = document.createElement("style");
        style.textContent = css;
        document.head.appendChild(style);
        const script = document.createElement("script");
        script.type = "module";
        script.textContent = js;
        document.head.appendChild(script);
      })();
    </script>
  </body>
</html>
"""


def _find_bundled_html_path() -> Path:
    spec = importlib.util.find_spec("prefab_ui")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("prefab_ui package could not be located")
    for location in spec.submodule_search_locations:
        candidate = Path(location) / "renderer" / "app.html"
        if candidate.is_file():
            return candidate
    raise RuntimeError("prefab_ui bundled renderer app.html not found")


def _extract_bundled_assets(raw: str) -> tuple[str, str]:
    """Split the upstream bundle into its inline module-script and stylesheet bodies.

    Vite escapes ``</script>`` inside JS as ``<\\/script>``, so the first
    literal ``</script>`` after the opening tag is the real close, and the
    stylesheet always follows the script. A document missing any of the four
    markers is not the pinned upstream bundle, so extraction fails closed
    rather than serving a renderer with half its code missing.
    """
    try:
        js_open = '<script type="module" crossorigin>'
        js_start = raw.index(js_open) + len(js_open)
        js_end = raw.index("</script>", js_start)
        css_open = '<style rel="stylesheet" crossorigin>'
        css_start = raw.index(css_open, js_end) + len(css_open)
        css_end = raw.index("</style>", css_start)
    except ValueError:
        raise RuntimeError("prefab_ui bundled renderer app.html has unexpected structure") from None
    return raw[js_start:js_end], raw[css_start:css_end]


def _gzip_base64(text: str) -> str:
    """Deterministic gzip+base64 of one asset body (see ``_RENDERER_GZIP_LEVEL``)."""
    packed = gzip.compress(text.encode("utf-8"), compresslevel=_RENDERER_GZIP_LEVEL, mtime=0)
    return base64.b64encode(packed).decode("ascii")


@cache
def bundled_renderer_html() -> str:
    """Return the self-extracting renderer document for the canonical resource.

    The CSP meta tag is injected here rather than at call sites, so the
    resource body, the content-hash URI, and the rendered iframe all carry
    the same policy-carrying bytes.
    """
    raw = _find_bundled_html_path().read_text(encoding="utf-8")
    js_source, css_source = _extract_bundled_assets(raw)
    return (
        _RENDERER_DOCUMENT.replace("__CSP_META__", BUNDLED_RENDERER_CSP_META)
        .replace("__CSS_PAYLOAD__", _gzip_base64(css_source))
        .replace("__JS_PAYLOAD__", _gzip_base64(js_source))
    )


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
