/**
 * Vendored Pyodide sandbox runner for NextDNS MCP (ADR 0002, ADR 0008).
 *
 * Protocol (JSON lines over stdin/stdout):
 *   Request:  {"id": "...", "code": "...", "data": {"key": "value"}}
 *   Response: {"id": "...", "result": <PrefabApp JSON>} or {"id": "...", "error": "..."}
 */

import { loadPyodide } from "npm:pyodide@0.27.8";
import { readLines } from "https://deno.land/std@0.224.0/io/read_lines.ts";
import { walk } from "https://deno.land/std@0.224.0/fs/walk.ts";

const realLog = console.log;
console.log = (...args) => console.error("[pyodide]", ...args);

const prefabSrc = Deno.args[0];
if (!prefabSrc) {
  console.error("Usage: runner.js <path-to-prefab_ui-source-or-.zip-bundle>");
  Deno.exit(1);
}

const sitePackages = "/lib/python3.12/site-packages";
const isBundle = prefabSrc.endsWith(".zip");
// Kick the bundle read off before the WASM boot so the two overlap; the
// await below lands after loadPackage has had the same window.
const bundleRead = isBundle ? Deno.readFile(prefabSrc) : null;

const pyodide = await loadPyodide({
  stdout: () => {},
  stderr: () => {},
  enableRunUntilComplete: false,
});
const packageLoad = pyodide.loadPackage(["pydantic"]);

if (isBundle && bundleRead) {
  // One sealed read + one in-FS unpack replaces 100+ sequential per-file reads.
  const bytes = await bundleRead;
  pyodide.FS.mkdirTree(sitePackages);
  pyodide.FS.chdir(sitePackages);
  pyodide.unpackArchive(bytes, "zip");
  pyodide.FS.chdir("/");
} else {
  const createdDirs = new Set();
  for await (const entry of walk(prefabSrc, { exts: [".py"] })) {
    if (!entry.isFile) continue;
    const relPath = entry.path.slice(prefabSrc.length).replaceAll("\\", "/");
    const target = `${sitePackages}/prefab_ui${relPath}`;
    const dir = target.slice(0, target.lastIndexOf("/"));
    if (!createdDirs.has(dir)) {
      pyodide.FS.mkdirTree(dir);
      createdDirs.add(dir);
    }
    pyodide.FS.writeFile(target, await Deno.readTextFile(entry.path));
  }
}
await packageLoad;
// Restore console.log only AFTER the package load has actually finished:
// ``loadPackage`` resolves asynchronously, and Pyodide emits its progress
// lines through ``console.log`` while it resolves. A progress line landing
// on stdout before the JSON-lines protocol starts corrupts ``_decode_response``
// on the Python side, so the redirect must outlive the await.
console.log = realLog;

await pyodide.runPythonAsync("import prefab_ui");

const HARNESS = `
import json as _json
from prefab_ui.components.base import _component_stack
from prefab_ui.components.base import Component as _C, ContainerComponent as _CC
from prefab_ui.app import PrefabApp as _PA

def _execute_prefab(_code, _data):
    _component_stack.set(None)
    _ns = dict(_data)
    exec(_code, _ns)

    _apps = [v for k, v in _ns.items() if not k.startswith('_') and isinstance(v, _PA)]
    _comps = [v for k, v in _ns.items() if not k.startswith('_') and isinstance(v, _C)]

    _all_children = set()
    _pending = []
    for _c in _comps:
        if isinstance(_c, _CC):
            for _ch in _c.children:
                if id(_ch) not in _all_children:
                    _all_children.add(id(_ch))
                    _pending.append(_ch)
    while _pending:
        _c = _pending.pop()
        if isinstance(_c, _CC):
            for _ch in _c.children:
                if id(_ch) not in _all_children:
                    _all_children.add(id(_ch))
                    _pending.append(_ch)
    _roots = [_c for _c in _comps if id(_c) not in _all_children]

    _target = _apps[-1] if _apps else (_roots[-1] if _roots else None)
    if _target is None:
        raise ValueError("Code must assign a PrefabApp or Component to a variable")

    if isinstance(_target, _PA):
        return _target.to_json()
    return {"$prefab": {"version": "0.3"}, "view": _target.to_json()}
`;

await pyodide.runPythonAsync(HARNESS);

// Boot is finished: revoke host read/write/net so nothing spawned by generated
// code can reach the Deno host's filesystem or network at runtime.
for (const name of ["read", "write", "net"]) {
  await Deno.permissions.revoke({ name });
}

console.error("pyodide:ready");

for await (const line of readLines(Deno.stdin)) {
  if (!line.trim()) continue;
  let requestId;
  try {
    const { id, code, data } = JSON.parse(line);
    requestId = id;
    const resultStr = await pyodide.runPythonAsync(
      `_json.dumps({"result": _execute_prefab(${JSON.stringify(
        code,
      )}, _json.loads(${JSON.stringify(JSON.stringify(data || {}))}))}, ensure_ascii=False, separators=(",", ":"))`,
    );
    realLog(JSON.stringify({ ...JSON.parse(resultStr), id: requestId }));
  } catch (err) {
    const msg = String(err.message || err);
    // Drop blank lines and Pyodide's "For further information visit ..." docs
    // footer so the last remaining line is the actionable error.
    const lines = msg.split("\n").map((l) => l.trim()).filter((l) => l && !l.startsWith("For further information visit "));
    const short = lines[lines.length - 1] || msg;
    realLog(JSON.stringify({ id: requestId, error: short }));
  }
}
