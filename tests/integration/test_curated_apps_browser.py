"""Tier-2 live behavioral contract: curated Rx apps in real headless Chrome.

ADR 0005 §2-§3 / ADR 0011 §4 require that curated ``Rx`` view toggles and
``DataTable`` filtering complete synchronous client-side state/event
dispatch at warm median ``< 1 ms`` and commit rendered DOM/SVG updates
locally at warm median ``<= 100 ms`` (accounting for the React commit plus
the Recharts ``ResizeObserver`` frame layout) with ``0`` MCP ``tools/call``
or upstream HTTP requests, and that the bundled ``prefab-ui==0.21.1``
renderer record ``0`` external or resource CSP violations and ``0`` new
CSP violations after render under the mandatory no-``'unsafe-eval'``
``<meta>`` CSP. This module enforces the behavioral half against the
real rendered apps:

* serves the EXACT ``bundled_renderer_html()`` bytes at ``/renderer.html``
  and an MCP Apps host page (iframe + inline bridge) at ``/`` from a
  loopback ``ThreadingHTTPServer``;
* boots the packed renderer inside an Open WebUI-style
  ``<iframe sandbox="allow-scripts" srcdoc=...>`` - an opaque ``null`` origin
  with no ``allow-same-origin`` - and verifies the guest completes the real
  ``ui/initialize`` -> ``ui/notifications/tool-result`` handshake with
  ``0`` uncaught exceptions, ``0`` console errors, and ``0`` external
  network requests;
* delivers the real ``structured_content`` wires produced by
  ``build_mcp_server(...)`` through a fixture transport whose upstream call
  count is snapshotted at delivery and re-checked after every interaction;
* launches ``google-chrome --headless=new`` with CDP and drives the
  rendered DOM with real clicks and real typing;
* asserts the contract: warm-median synchronous client-side dispatch
  ``< 1 ms`` and warm-median rendered DOM/SVG update ``<= 100 ms``
  (measured in-page with ``performance.now()`` on the iframe document's
  clock; the update budget covers the React commit plus Recharts
  ``ResizeObserver`` frame layout), ``0`` bridge ``tools/call``, ``0``
  upstream HTTP after delivery, ``0`` external network requests, ``0``
  console errors, ``0`` uncaught exceptions, ``0`` Log error entries, a
  post-render CSP ledger byte-identical to the snapshot taken right after
  render, and non-zero SVG chart dimensions before and after every toggle.

CSP accounting: the renderer fires exactly one caught violation per load,
inherent to the upstream prefab-ui 0.21.1 bundle under ADR 0005's CSP
(``script-src 'unsafe-inline'`` without ``'unsafe-eval'``): zod 4.6's
``$ZodObjectJIT`` lazy schema compilation calls ``new Function`` during
bundle module init (before ``ui/initialize``), Chrome blocks it
(``blockedURI`` ``"eval"``), the bundle catches the ``EvalError`` and falls
back to its non-JIT path, and the app renders fine. The tests snapshot
this ledger right after ``await_render`` (before any interaction), require
it to hold at most that single known, caught startup artifact (pinned by
``blockedURI`` ``"eval"`` plus the source file - ``""`` for the module
script the self-extracting bootstrap injects dynamically, because Chrome
reports no source file for dynamically injected inline scripts, or the
``/renderer.html`` path for the served document), and require the final
audit ledger to be byte-identical to the snapshot: ``0`` new post-render
CSP violations of any kind across every view toggle, table filter, and
plot toggle, and ``0`` external/resource CSP violations.

These tests run LIVE and must pass whenever a Chrome binary is on PATH;
they skip only when ``google-chrome``/``chromium``/``chromium-browser``
are all missing.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import re
import select
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BufferedReader
from types import TracebackType
from typing import Any, Self, cast
from unittest.mock import AsyncMock, patch

import pytest
import websockets

from nextdns_mcp.apps.renderer import bundled_renderer_html
from nextdns_mcp.config import ServerConfig
from nextdns_mcp.server import build_mcp_server

_CHROME_TIMEOUT_S = 30.0
_RENDER_TIMEOUT_S = 30.0
_CDP_TIMEOUT_S = 30.0
# A local React render settles in tens of ms; a server-mediated update would
# take seconds (LLM turn + upstream fetch), so this bounds "no round-trip".
_UPDATE_BOUND_MS = 500.0
# Warm-median rendered DOM/SVG update budget (ADR 0005 / ADR 0011 §4): the
# React commit plus the Recharts ResizeObserver frame layout settle in tens
# of ms, so a warm median above this bound means the update stopped being
# purely local.
_UPDATE_MEDIAN_BOUND_MS = 100.0


def _find_chrome() -> str | None:
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found is not None:
            return found
    return None


_CHROME = _find_chrome()
requires_chrome = pytest.mark.skipif(
    _CHROME is None,
    reason="Tier-2 curated-apps contract requires google-chrome/chromium on PATH",
)

API_KEY = "test-key-12345"
PROFILE = "abc123"


def _config() -> ServerConfig:
    return ServerConfig(
        {
            "NEXTDNS_API_KEY": API_KEY,
            "NEXTDNS_READABLE_PROFILES": "ALL",
            "NEXTDNS_WRITABLE_PROFILES": "ALL",
            "NEXTDNS_PROTECTED_PROFILES": "",
            "NEXTDNS_READ_ONLY": "false",
            "NEXTDNS_DEFAULT_PROFILE": PROFILE,
            "NEXTDNS_GENERATIVE_UI": "off",
            "NEXTDNS_TOOL_SEARCH": "off",
        }
    )


def _fixture_dispatch(method: str, path: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
    """Upstream fixture in the API's real shape (``meta.series.times`` nested)."""
    if "status;series" in path:
        return {
            "meta": {
                "series": {"times": ["2026-12-01T00:00:00Z", "2026-12-01T01:00:00Z", "2026-12-01T02:00:00Z"]},
                "pagination": {"cursor": None},
            },
            "data": [
                {"status": "default", "queries": [10, 20, 30]},
                {"status": "blocked", "queries": [1, 2, 3]},
            ],
        }
    if path.endswith("/analytics/status"):
        return {"data": [{"status": "default", "queries": 900}, {"status": "blocked", "queries": 100}]}
    if path.endswith("/analytics/domains"):
        return {
            "data": [
                {"domain": "alpha.example", "queries": 500},
                {"domain": "beta.test", "queries": 300},
                {"domain": "gamma.example", "queries": 200},
            ]
        }
    return {"data": []}


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    return ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _assert_latency_contract(
    dispatch_samples: list[float], update_samples: list[float], label: str
) -> tuple[float, float]:
    """Enforce the two-tier client-side budget for one measured interaction.

    Synchronous client-side state/event dispatch must stay under ``1 ms`` at
    the warm median, and the rendered DOM/SVG update (React commit plus
    Recharts ``ResizeObserver`` frame layout) must commit under
    ``_UPDATE_MEDIAN_BOUND_MS`` at the warm median. Failure messages carry
    BOTH medians and every sample so a regression or flake is diagnosable
    from the assertion text alone. Returns ``(dispatch_median, update_median)``.
    """
    assert dispatch_samples and update_samples, f"{label}: measured samples are missing"
    dispatch_median = _median(dispatch_samples)
    update_median = _median(update_samples)
    assert dispatch_median < 1.0, (
        f"{label}: warm synchronous dispatch median {dispatch_median} ms violates < 1 ms "
        f"(dispatch samples {dispatch_samples} ms; update samples {update_samples} ms)"
    )
    assert update_median <= _UPDATE_MEDIAN_BOUND_MS, (
        f"{label}: warm rendered DOM/SVG update median {update_median} ms exceeds "
        f"{_UPDATE_MEDIAN_BOUND_MS} ms (dispatch samples {dispatch_samples} ms; "
        f"update samples {update_samples} ms)"
    )
    return dispatch_median, update_median


def _is_known_csp_artifact(violation: dict[str, Any]) -> bool:
    """The one caught zod-JIT ``new Function`` violation (see module docstring).

    Chrome 159 headless reports ``SecurityPolicyViolationEvent.directive`` as
    ``undefined`` for this violation (the event's only own key is
    ``isTrusted``), so the artifact is pinned instead by ``blockedURI`` - only
    eval/new-Function blocking ever reports ``"eval"`` - plus the source file.
    The self-extracting bootstrap injects the module script dynamically, and
    Chrome reports ``sourceFile`` as ``""`` for dynamically injected inline
    scripts, so the empty source is expected alongside the served document's
    ``/renderer.html`` path. Resource-blocking violations (connect/img/style/
    frame) always carry the blocked URL, never ``"eval"``, so they fail this
    check.
    """
    source_file = str(violation.get("sourceFile", ""))
    return violation.get("blockedURI") == "eval" and (source_file == "" or source_file.endswith("/renderer.html"))


_BRIDGE_JS = r"""
window.__bridgeCalls = [];
const iframe = document.getElementById("app");
window.addEventListener("message", (event) => {
  if (event.source !== iframe.contentWindow) return;
  const msg = event.data;
  if (typeof msg !== "object" || msg === null) return;
  if (msg.method === "tools/call") {
    // Record every tool the curated app tries to reach through the bridge.
    window.__bridgeCalls.push({ name: (msg.params || {}).name, id: msg.id });
    iframe.contentWindow.postMessage(
      { jsonrpc: "2.0", id: msg.id, result: { content: [{ type: "text", text: "blocked" }], isError: true } },
      "*"
    );
  } else if (msg.method === "ui/initialize") {
    iframe.contentWindow.postMessage(
      {
        jsonrpc: "2.0",
        id: msg.id,
        result: {
          protocolVersion: "2026-01-26",
          hostInfo: { name: "nextdns-tier2-harness", version: "1.0.0" },
          hostCapabilities: {},
          hostContext: {},
        },
      },
      "*"
    );
  } else if (msg.method === "ui/notifications/initialized") {
    // Deliver the wire exactly once the app finished its handshake.
    iframe.contentWindow.postMessage(
      {
        jsonrpc: "2.0",
        method: "ui/notifications/tool-result",
        params: { content: [{ type: "text", text: "curated view" }], structuredContent: window.__structuredContent },
      },
      "*"
    );
  }
});
"""

_HOST_PAGE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<link rel="icon" href="data:,">
</head>
<body>
<iframe id="app" src="/renderer.html" style="width:1280px;height:900px;border:0"></iframe>
<script>
window.__structuredContent = __WIRE__;
__BRIDGE_JS__
__HELPERS_JS__
</script>
</body>
</html>
"""


def _host_page(wire: dict[str, Any]) -> str:
    # ``<\\/`` keeps any "</script>" inside the wire JSON from ending the tag.
    payload = json.dumps(wire).replace("</", "<\\/")
    return (
        _HOST_PAGE.replace("__WIRE__", payload)
        .replace("__BRIDGE_JS__", _BRIDGE_JS)
        .replace("__HELPERS_JS__", _HELPERS_JS)
    )


_HELPERS_JS = r"""
function frameDoc() {
  return document.getElementById("app").contentDocument;
}
function frameWin() {
  return document.getElementById("app").contentWindow;
}
function cardOf(title) {
  const doc = frameDoc();
  const heads = [...doc.querySelectorAll('h1,h2,h3,h4,h5,h6,[data-slot="card-title"]')];
  const head = heads.find((el) => el.textContent.trim() === title);
  if (!head) return null;
  let node = head;
  while (node && node !== doc.body) {
    const anchored =
      node.querySelector('[data-slot="select-trigger"]') ||
      node.querySelector("table") ||
      node.querySelector("svg");
    if (anchored) return node;
    node = node.parentElement;
  }
  return null;
}
function rowTexts(card) {
  const table = card.querySelector("table");
  if (!table) return null;
  return [...table.querySelectorAll("tbody tr")]
    .map((tr) => (tr.textContent || "").trim())
    .filter((t) => t !== "");
}
window.__cardRows = (title) => {
  const card = cardOf(title);
  return card ? rowTexts(card) : null;
};
window.__pageSvgs = () => {
  const doc = frameDoc();
  return [...doc.querySelectorAll("svg.recharts-surface")].map((s) => {
    const r = s.getBoundingClientRect();
    return { w: Math.round(r.width), h: Math.round(r.height) };
  });
};
window.__toggleOnce = (title, label) =>
  new Promise((resolve) => {
    const doc = frameDoc();
    const win = frameWin();
    const card = cardOf(title);
    if (!card) {
      resolve({ error: "card not found" });
      return;
    }
    const trigger = card.querySelector('[data-slot="select-trigger"]');
    if (!trigger) {
      resolve({ error: "select trigger not found" });
      return;
    }
    const tOpen = win.performance.now();
    trigger.click();
    const waitOption = () => {
      const opts = [...doc.querySelectorAll('[role="option"]')];
      const opt = opts.find((o) => (o.textContent || "").trim() === label);
      if (opt) {
        const t0 = win.performance.now();
        opt.click();
        const dispatchMs = win.performance.now() - t0;
        const poll = () => {
          const bars = card.querySelectorAll(".recharts-bar").length;
          const sectors = card.querySelectorAll(".recharts-sector").length;
          const rows = card.querySelectorAll("tbody tr").length;
          const ok =
            (label === "Bar" && bars > 0) ||
            (label === "Pie" && sectors > 0) ||
            (label === "Table" && rows > 0 && bars === 0 && sectors === 0);
          const now = win.performance.now();
          if (ok) {
            const svgs = [...card.querySelectorAll("svg.recharts-surface")].map((s) => {
              const r = s.getBoundingClientRect();
              return { w: Math.round(r.width), h: Math.round(r.height) };
            });
            resolve({ dispatchMs: +dispatchMs.toFixed(3), updateMs: +(now - t0).toFixed(3), svgs });
          } else if (now - t0 > 3000) {
            resolve({ dispatchMs: +dispatchMs.toFixed(3), updateMs: -1, timedOut: true });
          } else {
            setTimeout(poll, 5);
          }
        };
        poll();
      } else if (win.performance.now() - tOpen > 3000) {
        resolve({ error: "options never opened" });
      } else {
        setTimeout(waitOption, 10);
      }
    };
    waitOption();
  });
window.__searchOnce = (title, query) =>
  new Promise((resolve) => {
    const doc = frameDoc();
    const win = frameWin();
    const card = cardOf(title);
    if (!card) {
      resolve({ error: "card not found" });
      return;
    }
    const inp = card.querySelector('input[placeholder="Filter..."]');
    const table = card.querySelector("table");
    if (!inp || !table) {
      resolve({ error: "filter input or table not found" });
      return;
    }
    const before = rowTexts(card) || [];
    const setter = Object.getOwnPropertyDescriptor(win.HTMLInputElement.prototype, "value").set;
    const t0 = win.performance.now();
    setter.call(inp, query);
    inp.dispatchEvent(new win.Event("input", { bubbles: true }));
    const dispatchMs = win.performance.now() - t0;
    const poll = () => {
      const after = rowTexts(card) || [];
      const now = win.performance.now();
      if (JSON.stringify(after) !== JSON.stringify(before)) {
        resolve({
          dispatchMs: +dispatchMs.toFixed(3),
          updateMs: +(now - t0).toFixed(3),
          before: before.length,
          after: after.length,
        });
      } else if (now - t0 > 2000) {
        resolve({ dispatchMs: +dispatchMs.toFixed(3), updateMs: -1, timedOut: true });
      } else {
        setTimeout(poll, 5);
      }
    };
    poll();
  });
window.__plotInfo = () => {
  const doc = frameDoc();
  const heading = doc.querySelector("h2");
  const button = [...doc.querySelectorAll("button")].find((b) => (b.textContent || "").trim() === "Toggle Stacked");
  return {
    heading: heading ? heading.textContent.trim() : null,
    button: !!button,
    svgs: window.__pageSvgs(),
    areaPaths: [...doc.querySelectorAll(".recharts-area path")].map((p) => p.getAttribute("d")),
  };
};
window.__plotToggleOnce = () =>
  new Promise((resolve) => {
    const doc = frameDoc();
    const win = frameWin();
    const button = [...doc.querySelectorAll("button")].find((b) => (b.textContent || "").trim() === "Toggle Stacked");
    if (!button) {
      resolve({ error: "toggle button not found" });
      return;
    }
    const before = [...doc.querySelectorAll(".recharts-area path")].map((p) => p.getAttribute("d"));
    const t0 = win.performance.now();
    button.click();
    const dispatchMs = win.performance.now() - t0;
    const poll = () => {
      const after = [...doc.querySelectorAll(".recharts-area path")].map((p) => p.getAttribute("d"));
      const now = win.performance.now();
      const changed = after.length === before.length && after.some((d, i) => d !== before[i]);
      if (changed) {
        resolve({
          dispatchMs: +dispatchMs.toFixed(3),
          updateMs: +(now - t0).toFixed(3),
          svgs: window.__pageSvgs(),
          paths: after.length,
        });
      } else if (now - t0 > 2500) {
        resolve({ dispatchMs: +dispatchMs.toFixed(3), updateMs: -1, timedOut: true });
      } else {
        setTimeout(poll, 5);
      }
    };
    poll();
  });
"""

# The sandboxed-srcdoc bridge: the opaque guest exposes no DOM to the host, so
# the MCP Apps handshake itself is the boot oracle. Every guest message is
# recorded, ``ui/initialize`` is answered, the wire is delivered exactly once
# the app finished initializing, and any ``tools/call`` is recorded and
# blocked - the curated app must never need one.
_SANDBOX_BRIDGE_JS = r"""
window.__receivedMethods = [];
window.__bridgeCalls = [];
const iframe = document.getElementById("app");
window.addEventListener("message", (event) => {
  if (event.source !== iframe.contentWindow) return;
  const msg = event.data;
  if (typeof msg !== "object" || msg === null) return;
  window.__receivedMethods.push(msg.method);
  if (msg.method === "ui/initialize") {
    iframe.contentWindow.postMessage(
      {
        jsonrpc: "2.0",
        id: msg.id,
        result: {
          protocolVersion: "2026-01-26",
          hostInfo: { name: "nextdns-tier2-harness", version: "1.0.0" },
          hostCapabilities: {},
          hostContext: {},
        },
      },
      "*"
    );
  } else if (msg.method === "ui/notifications/initialized") {
    // Deliver the wire exactly once the app finished its handshake.
    iframe.contentWindow.postMessage(
      {
        jsonrpc: "2.0",
        method: "ui/notifications/tool-result",
        params: { content: [{ type: "text", text: "curated view" }], structuredContent: window.__structuredContent },
      },
      "*"
    );
  } else if (msg.method === "tools/call") {
    // Record every tool the curated app tries to reach through the bridge.
    window.__bridgeCalls.push({ name: (msg.params || {}).name, id: msg.id });
    iframe.contentWindow.postMessage(
      { jsonrpc: "2.0", id: msg.id, result: { content: [{ type: "text", text: "blocked" }], isError: true } },
      "*"
    );
  }
});
"""

_SANDBOX_HOST_PAGE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<link rel="icon" href="data:,">
</head>
<body>
<iframe id="app" sandbox="allow-scripts" srcdoc="__SRCDOC__" style="width:1280px;height:900px;border:0"></iframe>
<script>
window.__structuredContent = __WIRE__;
__BRIDGE_JS__
</script>
</body>
</html>
"""


def _sandbox_host_page(wire: dict[str, Any]) -> str:
    """An Open WebUI-style opaque-origin host: the renderer arrives as a srcdoc attribute.

    ``sandbox="allow-scripts"`` without ``allow-same-origin`` gives the guest a
    ``null`` origin - exactly how MCP Apps hosts embed untrusted UI records -
    so the host page can neither read the guest DOM nor reach into its window
    beyond ``postMessage``, and the renderer document is never fetched over
    the network at all.
    """
    return (
        _SANDBOX_HOST_PAGE.replace("__WIRE__", json.dumps(wire).replace("</", "<\\/"))
        .replace("__BRIDGE_JS__", _SANDBOX_BRIDGE_JS)
        .replace("__SRCDOC__", html.escape(bundled_renderer_html(), quote=True))
    )


# Runs in EVERY new document (host page and iframe) before any page script,
# so the iframe's CSP violations are recorded from the first byte of the bundle.
_CSP_INJECT = r"""
window.__cspViolations = [];
window.__injT = performance.now();
function __recordCsp(event) {
  if (event.__recorded) return;
  event.__recorded = true;
  window.__cspViolations.push({
    t: performance.now(),
    directive: event.directive,
    blockedURI: event.blockedURI || "",
    sourceFile: event.sourceFile || "",
    line: event.lineNumber || 0,
  });
}
window.addEventListener("securitypolicyviolation", __recordCsp);
document.addEventListener("securitypolicyviolation", __recordCsp);
"""


class _Harness:
    """Loopback origin: the exact renderer bytes plus the MCP Apps host page."""

    def __init__(self, host_page: str) -> None:
        self._renderer = bundled_renderer_html().encode("utf-8")
        self._page = host_page.encode("utf-8")
        self._served_renderer: bytes | None = None
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def served_renderer(self) -> bytes | None:
        return self._served_renderer

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        harness = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return  # per-request stderr noise would drown the DevTools line

            def do_GET(self) -> None:
                if self.path == "/renderer.html":
                    body = harness._renderer
                    harness._served_renderer = body
                elif self.path == "/":
                    body = harness._page
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class _CDP:
    """Minimal Chrome DevTools Protocol client: id-correlated calls + event pump."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self.events: list[dict[str, Any]] = []
        self._pump_task: asyncio.Task[None] | None = None

    async def _pump(self) -> None:
        async for raw in self._ws:
            message = json.loads(raw)
            if "id" in message:
                future = self._pending.pop(int(message["id"]), None)
                if future is not None and not future.done():
                    future.set_result(message)
            else:
                self.events.append(message)

    async def start(self) -> None:
        self._pump_task = asyncio.create_task(self._pump())

    async def call(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = _CDP_TIMEOUT_S
    ) -> dict[str, Any]:
        self._next_id += 1
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[self._next_id] = future
        await self._ws.send(json.dumps({"id": self._next_id, "method": method, "params": params or {}}))
        response = await asyncio.wait_for(future, timeout)
        if "error" in response:
            raise RuntimeError(f"CDP {method} failed: {response['error']}")
        return response.get("result") or {}

    async def evaluate(self, expression: str, *, await_promise: bool = False, timeout: float = _CDP_TIMEOUT_S) -> Any:
        result = await self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": await_promise},
            timeout,
        )
        if "exceptionDetails" in result:
            raise RuntimeError(f"page evaluation failed: {result['exceptionDetails']}")
        return result["result"].get("value")


class _LiveSession:
    """One Chrome + loopback origin + CDP connection for a single curated app."""

    def __init__(self, wire: dict[str, Any], *, page: str | None = None) -> None:
        # ``page`` overrides the default same-origin host page; the sandboxed
        # srcdoc test builds its own opaque-origin variant.
        self._page = page if page is not None else _host_page(wire)
        self._harness: _Harness | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._profile_dir: str | None = None
        self._ws: Any = None
        self._cdp: _CDP | None = None
        self._drain: threading.Thread | None = None

    async def __aenter__(self) -> Self:
        assert _CHROME is not None, "the requires_chrome skipif must have skipped"
        try:
            self._harness = _Harness(self._page)
            self._harness.start()
            self._profile_dir = tempfile.mkdtemp(prefix="nextdns-tier2-")
            port = self._launch_chrome()
            targets = await asyncio.to_thread(self._fetch_page_targets, port)
            page = next(target for target in targets if target["type"] == "page")
            self._ws = await websockets.connect(page["webSocketDebuggerUrl"], max_size=None)
            self._cdp = _CDP(self._ws)
            await self._cdp.start()
            await self._cdp.call("Page.enable")
            await self._cdp.call("Runtime.enable")
            await self._cdp.call("Log.enable")
            await self._cdp.call("Network.enable")
            await self._cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _CSP_INJECT})
            await self._cdp.call("Page.navigate", {"url": f"{self._harness.origin}/"})
            return self
        except BaseException:
            await self._teardown()
            raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self._teardown()

    def _launch_chrome(self) -> int:
        assert _CHROME is not None
        assert self._profile_dir is not None
        proc = subprocess.Popen(
            [
                _CHROME,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--remote-debugging-port=0",
                f"--user-data-dir={self._profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-size=1400,1000",
                "about:blank",
            ],
            stderr=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
        )
        self._proc = proc
        assert proc.stderr is not None
        # typeshed types Popen.stderr as IO[bytes]; the pipe is a BufferedReader.
        stream = cast(BufferedReader, proc.stderr)
        buffer = b""
        deadline = time.monotonic() + _CHROME_TIMEOUT_S
        while time.monotonic() < deadline and b"DevTools listening on" not in buffer:
            ready, _, _ = select.select([stream], [], [], 0.5)
            if ready:
                chunk = stream.read1(4096)
                if not chunk:
                    raise RuntimeError("Chrome exited before exposing DevTools")
                buffer += chunk
        match = re.search(rb"DevTools listening on ws://127\.0\.0\.1:(\d+)", buffer)
        if match is None:
            raise RuntimeError(f"no DevTools port within {_CHROME_TIMEOUT_S}s; stderr={buffer!r}")
        # Keep draining stderr for the life of the session so Chrome can never
        # block on a full pipe buffer.
        self._drain = threading.Thread(target=self._drain_stderr, args=(stream,), daemon=True)
        self._drain.start()
        return int(match.group(1))

    @staticmethod
    def _fetch_page_targets(port: int) -> list[dict[str, Any]]:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list") as response:
            return json.loads(response.read())

    @staticmethod
    def _drain_stderr(stream: Any) -> None:
        while True:
            chunk = stream.read1(4096)
            if not chunk:
                return

    async def _teardown(self) -> None:
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=5)
        if self._profile_dir is not None:
            shutil.rmtree(self._profile_dir, ignore_errors=True)
        if self._harness is not None:
            self._harness.stop()

    async def evaluate(self, expression: str, *, await_promise: bool = False) -> Any:
        assert self._cdp is not None
        return await self._cdp.evaluate(expression, await_promise=await_promise)

    def served_renderer(self) -> bytes | None:
        assert self._harness is not None
        return self._harness.served_renderer()

    async def await_render(self, marker: str) -> None:
        deadline = time.monotonic() + _RENDER_TIMEOUT_S
        while time.monotonic() < deadline:
            ready = await self.evaluate(
                "(() => { const d = document.getElementById('app').contentDocument;"
                f" return !!(d && d.body && d.body.textContent.includes({json.dumps(marker)})); }})()"
            )
            if ready:
                return
            await asyncio.sleep(0.25)
        raise RuntimeError(f"app never rendered {marker!r} within {_RENDER_TIMEOUT_S}s")

    async def await_sandbox_boot(self) -> None:
        """Wait for the opaque-origin guest to complete the MCP Apps handshake.

        A ``sandbox="allow-scripts"`` srcdoc guest exposes no reachable DOM,
        so the handshake is the boot oracle: ``ui/initialize`` proves the
        self-extracting bootstrap gunzipped both payloads through
        ``DecompressionStream`` and mounted the module script, and
        ``ui/notifications/initialized`` proves the mounted app answered.
        """
        deadline = time.monotonic() + _RENDER_TIMEOUT_S
        while time.monotonic() < deadline:
            ready = await self.evaluate(
                "(() => { const seen = window.__receivedMethods || [];"
                " return seen.includes('ui/initialize') && seen.includes('ui/notifications/initialized'); })()"
            )
            if ready:
                return
            await asyncio.sleep(0.25)
        raise RuntimeError(f"sandboxed guest never completed the handshake within {_RENDER_TIMEOUT_S}s")

    async def card_rows(self, title: str) -> list[str] | None:
        return await self.evaluate(f"window.__cardRows({json.dumps(title)})")

    async def toggle(self, title: str, label: str) -> dict[str, Any]:
        return await self.evaluate(f"window.__toggleOnce({json.dumps(title)}, {json.dumps(label)})", await_promise=True)

    async def search(self, title: str, query: str) -> dict[str, Any]:
        return await self.evaluate(f"window.__searchOnce({json.dumps(title)}, {json.dumps(query)})", await_promise=True)

    async def plot_info(self) -> dict[str, Any]:
        return await self.evaluate("window.__plotInfo()")

    async def plot_toggle(self) -> dict[str, Any]:
        return await self.evaluate("window.__plotToggleOnce()", await_promise=True)

    async def csp_violations(self) -> list[dict[str, Any]]:
        """Read the iframe CSP ledger; reading never clears or disturbs audit state.

        A sandboxed ``srcdoc`` guest has an opaque origin, and Chrome throws
        ``SecurityError`` when the host reads a named property off a
        cross-origin ``Window``, so the read degrades to an empty ledger
        there; ``await_sandbox_boot``'s handshake is that test's boot oracle
        instead of the ledger.
        """
        assert self._cdp is not None
        return await self.evaluate(
            "(() => { try { return document.getElementById('app').contentWindow.__cspViolations || []; }"
            " catch (e) { return []; } })()"
        )

    def _network_urls(self) -> list[str]:
        assert self._cdp is not None
        return [
            event["params"]["request"]["url"]
            for event in self._cdp.events
            if event.get("method") == "Network.requestWillBeSent"
        ]

    async def audit(self) -> dict[str, Any]:
        assert self._cdp is not None
        events = self._cdp.events
        console = [event for event in events if event.get("method") == "Runtime.consoleAPICalled"]
        urls = set(self._network_urls())
        external = sorted(
            url for url in urls if not url.startswith("http://127.0.0.1:") and not url.startswith("data:")
        )
        return {
            "bridge_calls": await self.evaluate("window.__bridgeCalls"),
            "network_urls": sorted(urls),
            "external_urls": external,
            "console_errors": sum(1 for event in console if event["params"]["type"] in ("error", "assert")),
            "console_warnings": sum(1 for event in console if event["params"]["type"] == "warning"),
            "exceptions": sum(1 for event in events if event.get("method") == "Runtime.exceptionThrown"),
            "log_errors": sum(
                1
                for event in events
                if event.get("method") == "Log.entryAdded" and event["params"]["entry"]["level"] == "error"
            ),
            "csp_violations": await self.csp_violations(),
        }


@requires_chrome
@pytest.mark.asyncio
async def test_dashboard_view_toggles_and_search_filter_stay_client_side() -> None:
    """Table->Bar->Pie toggles and the Filter box never leave the browser."""
    mock_fetch = AsyncMock(side_effect=_fixture_dispatch)
    server = build_mcp_server(_config())
    with patch("nextdns_mcp.transport._api_request", mock_fetch):
        res = await server.call_tool("overviewDashboard", {"profile_id": PROFILE, "section": "overview"})
        assert not res.is_error
        wire = res.structured_content
        assert isinstance(wire, dict)
        upstream_at_delivery = mock_fetch.await_count
        assert upstream_at_delivery >= 3  # status + series + domains really fetched

        async with _LiveSession(wire) as session:
            await session.await_render("NextDNS Overview Dashboard")
            # Snapshot the CSP ledger right after render and BEFORE any
            # interaction: the bundle-load zod-JIT artifact (if Chrome flags
            # it) is already recorded here, and every view toggle, filter,
            # and the final audit must leave this list byte-identical.
            initial_csp = await session.csp_violations()
            assert len(initial_csp) <= 1, initial_csp
            assert all(_is_known_csp_artifact(v) for v in initial_csp), initial_csp
            assert session.served_renderer() == bundled_renderer_html().encode("utf-8")
            rows0 = await session.card_rows("Interactive Explorer")
            assert rows0 is not None and len(rows0) == 3, rows0
            domains = ("alpha.example", "beta.test", "gamma.example")
            assert all(any(domain in text for text in rows0) for domain in domains), rows0
            page_svgs = await session.evaluate("window.__pageSvgs()")
            assert page_svgs and all(svg["w"] > 0 and svg["h"] > 0 for svg in page_svgs), page_svgs

            # Two unmeasured cycles warm the JIT; the < 1 ms contract measures warm dispatch.
            await session.toggle("Interactive Explorer", "Bar")
            await session.toggle("Interactive Explorer", "Pie")

            toggle_samples: list[float] = []
            toggle_updates: list[float] = []
            for i in range(10):
                label = "Bar" if i % 2 == 0 else "Pie"
                sample = await session.toggle("Interactive Explorer", label)
                assert "error" not in sample, sample
                assert 0 < sample["updateMs"] < _UPDATE_BOUND_MS, sample
                assert sample["svgs"] and all(s["w"] > 0 and s["h"] > 0 for s in sample["svgs"]), sample
                toggle_samples.append(sample["dispatchMs"])
                toggle_updates.append(sample["updateMs"])
            # Also measured: the filter contract below needs the table view.
            back = await session.toggle("Interactive Explorer", "Table")
            assert "error" not in back and 0 < back["updateMs"] < _UPDATE_BOUND_MS, back
            toggle_samples.append(back["dispatchMs"])
            toggle_updates.append(back["updateMs"])
            toggle_median, toggle_update_median = _assert_latency_contract(
                toggle_samples, toggle_updates, "dashboard viewMode toggle"
            )

            filtered = await session.search("Interactive Explorer", "example")
            assert "error" not in filtered and 0 < filtered["updateMs"] < _UPDATE_BOUND_MS, filtered
            assert filtered["after"] == 2, filtered
            kept = await session.card_rows("Interactive Explorer")
            assert kept is not None, kept
            assert any("alpha.example" in text for text in kept), kept
            assert any("gamma.example" in text for text in kept), kept
            assert not any("beta.test" in text for text in kept), kept

            # Start with "" - the functional check left the filter on "example", and
            # re-setting the same value changes nothing for the poller to detect.
            search_samples: list[float] = []
            search_updates: list[float] = []
            for i in range(10):
                query = "" if i % 2 == 0 else "example"
                sample = await session.search("Interactive Explorer", query)
                assert "error" not in sample, sample
                assert 0 < sample["updateMs"] < _UPDATE_BOUND_MS, sample
                search_samples.append(sample["dispatchMs"])
                search_updates.append(sample["updateMs"])
            search_median, search_update_median = _assert_latency_contract(
                search_samples, search_updates, "dashboard table filter"
            )
            await session.search("Interactive Explorer", "")
            final_rows = await session.card_rows("Interactive Explorer")
            assert final_rows is not None and len(final_rows) == 3, final_rows

            report = await session.audit()
            assert report["bridge_calls"] == [], report
            assert report["external_urls"] == [], report
            assert report["console_errors"] == 0, report
            assert report["exceptions"] == 0, report
            assert report["log_errors"] == 0, report
            # Zero NEW CSP violations of any kind after render: every view
            # toggle and filter interaction must leave the ledger exactly as
            # the post-render snapshot found it (at most the one caught
            # startup zod-JIT artifact, and zero external/resource violations).
            assert report["csp_violations"] == initial_csp, report
            assert all(_is_known_csp_artifact(v) for v in report["csp_violations"]), report
            assert len(report["csp_violations"]) <= 1, report
        assert mock_fetch.await_count == upstream_at_delivery, "interaction reached upstream HTTP"
        print(
            "TIER2-MEASUREMENTS dashboard:",
            json.dumps(
                {
                    "toggle_dispatch_median_ms": toggle_median,
                    "toggle_dispatch_samples_ms": toggle_samples,
                    "toggle_update_median_ms": toggle_update_median,
                    "toggle_update_samples_ms": toggle_updates,
                    "search_dispatch_median_ms": search_median,
                    "search_dispatch_samples_ms": search_samples,
                    "search_update_median_ms": search_update_median,
                    "search_update_samples_ms": search_updates,
                    "page_svg_dims": page_svgs,
                    "initial_csp_violations": initial_csp,
                    "final_csp_violations": report["csp_violations"],
                    "audit": report,
                }
            ),
        )


@requires_chrome
@pytest.mark.asyncio
async def test_plot_stacked_toggle_is_client_side_and_preserves_the_chart() -> None:
    """The stacked toggle flips local state; the chart re-renders in place, zero calls."""
    mock_fetch = AsyncMock(side_effect=_fixture_dispatch)
    server = build_mcp_server(_config())
    with patch("nextdns_mcp.transport._api_request", mock_fetch):
        res = await server.call_tool("plotAnalytics", {"metric": "status", "profile_id": PROFILE, "interval": 3600})
        assert not res.is_error
        wire = res.structured_content
        assert isinstance(wire, dict)
        assert wire["state"]["stacked"] is False
        upstream_at_delivery = mock_fetch.await_count

        async with _LiveSession(wire) as session:
            await session.await_render("NextDNS Analytics: status")
            # Snapshot the CSP ledger right after render and BEFORE any
            # interaction: the bundle-load zod-JIT artifact (if Chrome flags
            # it) is already recorded here, and every stacked toggle and the
            # final audit must leave this list byte-identical.
            initial_csp = await session.csp_violations()
            assert len(initial_csp) <= 1, initial_csp
            assert all(_is_known_csp_artifact(v) for v in initial_csp), initial_csp
            assert session.served_renderer() == bundled_renderer_html().encode("utf-8")
            initial = await session.plot_info()
            assert initial["heading"] == "NextDNS Analytics: status", initial
            assert initial["button"] is True, initial
            assert initial["svgs"] and all(svg["w"] > 0 and svg["h"] > 0 for svg in initial["svgs"]), initial
            assert len(initial["areaPaths"]) >= 2, initial

            # Two unmeasured cycles first: the < 1 ms contract measures warm dispatch.
            await session.plot_toggle()
            await session.plot_toggle()
            samples: list[float] = []
            updates: list[float] = []
            for _ in range(8):
                sample = await session.plot_toggle()
                assert "error" not in sample, sample
                assert 0 < sample["updateMs"] < _UPDATE_BOUND_MS, sample
                assert sample["svgs"] and all(svg["w"] > 0 and svg["h"] > 0 for svg in sample["svgs"]), sample
                samples.append(sample["dispatchMs"])
                updates.append(sample["updateMs"])
            sample_median, update_median = _assert_latency_contract(samples, updates, "plot stacked toggle")

            final = await session.plot_info()
            assert len(final["svgs"]) == len(initial["svgs"]), final
            assert all(svg["w"] > 0 and svg["h"] > 0 for svg in final["svgs"]), final
            for before_svg, after_svg in zip(initial["svgs"], final["svgs"], strict=True):
                assert abs(after_svg["w"] - before_svg["w"]) <= 2, final
                assert abs(after_svg["h"] - before_svg["h"]) <= 2, final
            assert len(final["areaPaths"]) >= 2, final

            report = await session.audit()
            assert report["bridge_calls"] == [], report
            assert report["external_urls"] == [], report
            assert report["console_errors"] == 0, report
            assert report["exceptions"] == 0, report
            assert report["log_errors"] == 0, report
            # Zero NEW CSP violations of any kind after render: every stacked
            # toggle must leave the ledger exactly as the post-render snapshot
            # found it (at most the one caught startup zod-JIT artifact, and
            # zero external/resource violations).
            assert report["csp_violations"] == initial_csp, report
            assert all(_is_known_csp_artifact(v) for v in report["csp_violations"]), report
            assert len(report["csp_violations"]) <= 1, report
        assert mock_fetch.await_count == upstream_at_delivery, "interaction reached upstream HTTP"
        print(
            "TIER2-MEASUREMENTS plot:",
            json.dumps(
                {
                    "toggle_dispatch_median_ms": sample_median,
                    "toggle_dispatch_samples_ms": samples,
                    "toggle_update_median_ms": update_median,
                    "toggle_update_samples_ms": updates,
                    "initial_svg_dims": initial["svgs"],
                    "final_svg_dims": final["svgs"],
                    "initial_csp_violations": initial_csp,
                    "final_csp_violations": report["csp_violations"],
                    "audit": report,
                }
            ),
        )


@requires_chrome
@pytest.mark.asyncio
async def test_renderer_boots_inside_sandboxed_srcdoc_iframe() -> None:
    """The packed renderer unpacks and boots under Open WebUI-style sandboxing.

    The guest runs in ``<iframe sandbox="allow-scripts" srcdoc=...>`` - a
    ``null`` opaque origin with no ``allow-same-origin``, exactly how MCP
    Apps hosts such as Open WebUI embed UI records - so the host page can
    neither read the guest DOM nor reach into its window beyond
    ``postMessage``, and the renderer document is never fetched over the
    network. The boot contract is therefore the MCP Apps handshake itself:
    the self-extracting bootstrap must gunzip both payloads through
    ``DecompressionStream("gzip")``, inject the stylesheet and the module
    script, and mount the app, which then sends ``ui/initialize`` and
    ``ui/notifications/initialized``; the bridge answers ``ui/initialize``
    and delivers the real ``overviewDashboard`` wire as
    ``ui/notifications/tool-result``. Zero uncaught exceptions, zero console
    errors, zero external network requests, and zero bridge ``tools/call``
    attempts prove the air-gapped unpacking under the empty-origin CSP.
    """
    mock_fetch = AsyncMock(side_effect=_fixture_dispatch)
    server = build_mcp_server(_config())
    with patch("nextdns_mcp.transport._api_request", mock_fetch):
        res = await server.call_tool("overviewDashboard", {"profile_id": PROFILE, "section": "overview"})
        assert not res.is_error
        wire = res.structured_content
        assert isinstance(wire, dict)
        upstream_at_delivery = mock_fetch.await_count
        assert upstream_at_delivery >= 3  # status + series + domains really fetched

        async with _LiveSession(wire, page=_sandbox_host_page(wire)) as session:
            await session.await_sandbox_boot()
            # The opaque guest exposes no DOM to poll, so let the delivered
            # tool-result render settle before auditing: this bounds "booted"
            # to "booted and rendered without any error surfacing".
            await asyncio.sleep(2.0)
            report = await session.audit()
            assert report["bridge_calls"] == [], report
            assert report["external_urls"] == [], report
            assert report["console_errors"] == 0, report
            assert report["exceptions"] == 0, report
            assert report["log_errors"] == 0, report
            methods = await session.evaluate("window.__receivedMethods")
            assert isinstance(methods, list)
            assert "ui/initialize" in methods, methods
            assert "ui/notifications/initialized" in methods, methods
            print(
                "TIER2-MEASUREMENTS sandboxed-srcdoc:",
                json.dumps({"received_methods": methods, "audit": report}),
            )
        assert mock_fetch.await_count == upstream_at_delivery, "interaction reached upstream HTTP"
