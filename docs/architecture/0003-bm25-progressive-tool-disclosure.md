# ADR 0003 — Progressive tool disclosure by BM25 search ("search, then call by exact name")

Status: accepted (4.0.0, and the default since). Applies to `src/nextdns_mcp/tool_search.py`,
`src/nextdns_mcp/tool_search_rank.py`, `src/nextdns_mcp/tool_search_answer.py`,
`src/nextdns_mcp/tool_search_shape.py`, the transform mount in `src/nextdns_mcp/server_factory.py`,
the `NEXTDNS_TOOL_SEARCH` flag in `src/nextdns_mcp/config.py`, and the `initialize`
instructions in `src/nextdns_mcp/usage.py`. It sits **on top of** ADR 0001: the catalog is
generated there, disclosed here.

## Context

ADR 0001 replaced eight grouped tools with one tool per operation — 78 generated
operations plus the composites the document cannot describe. That fixed the catalog's
completeness and immediately created a second problem: `tools/list` now advertises all of
them, each with its own spec description, in every session, for every client.

What that costs was measured, not guessed. Four fully-described search results still
measured about 10 KB, and the live run that carried 10-18 KB per discovery stalled 27
times in 29 steps.

The failure mode of naive disclosure was measured too. FastMCP's `BM25SearchTransform`
ranks prose similarity, and small models query with tool-shaped guesses —
`updateProfile`, `replace_parental_services`, `add dns rewrite record` — rather than task
descriptions, so the search comes back empty and the model then invents a name that is not
in the catalog at all and fails the step.

The options:

1. **Keep the full listing** and accept the context cost forever.
2. **FastMCP's pattern-match transform.** Rejected before this server shipped: it ranks
   nothing (matches come back in registration order) and none of the live model
   validations that shaped this feature ran under it.
3. **FastMCP's BM25 transform, with its two failure modes closed here** — the choice made.

## Decision

**Default to `bm25`: `tools/list` publishes only the synthetic `search_tools` +
`call_tool` pair, and the real catalog is discovered by searching it. Two generic safety
nets make discovery survive a bad query, and disclosure never touches authorization.**

- The mode is an environment decision resolved once: `NEXTDNS_TOOL_SEARCH` accepts `off`
  and `bm25`, unset means `bm25`, and any other value fails startup with
  `ConfigurationError` (`src/nextdns_mcp/config.py`). `bm25` is the default
  because every live-model validation of this contract ran under it; the full listing is
  the explicit opt-out.
- The transform is mounted when the `FastMCP` instance is constructed, because the
  middleware that repairs `call_tool` shape has to exist on the instance before any call
  is served (`src/nextdns_mcp/server_factory.py`). A mode that config accepts and this
  module has not implemented raises at startup rather than silently meaning "no
  disclosure" (`src/nextdns_mcp/tool_search.py`).
- The synthetic names stay FastMCP's: `search_tools` plural, `call_tool` singular. That
  asymmetry is upstream's contract, not a local inconsistency to rename
  (`src/nextdns_mcp/tool_search.py`). Their descriptions are replaced with this
  server's discovery contract, because under disclosure they are the only always-visible
  place to say that the catalog is hidden and that guessing a name fails
  (`src/nextdns_mcp/tool_search.py`).
- Two safety nets, both task-independent and client-agnostic — no prompt hints, no
  per-task routing (`src/nextdns_mcp/tool_search.py`):
  1. **Full-catalog fallback.** A query that matches nothing answers with every tool,
     reads first, rather than an empty list
     (`src/nextdns_mcp/tool_search.py`).
  2. **Name-aware re-rank.** A tool whose own name carries the caller's words is never
     left out of the answer, and ranks first, with BM25's order preserved on ties. The
     re-rank runs over the full merged list and the slice comes last — slicing first cut
     tools out before the name scorer ever saw them
     (`src/nextdns_mcp/tool_search.py`, ranking machinery in
     `src/nextdns_mcp/tool_search_rank.py`). "Named" has two tiers: a caller who spells a
     tool's **full name** (case-insensitively, in camelCase or its snake_case /
     space-separated spelling) puts that tool ahead of every non-exact result in its
     existing relative order, exempt from the top-6 count slice and the 8 KB ranked byte
     budget up to the 128 KB fallback ceiling. The spelling must stand at identifier
     boundaries — a complete identifier, or a complete run of words the caller separated
     — so a name that only appears inside a longer identifier (`clearLogsBackup`,
     `previewClearLogs`) earns no exemption. Word-overlap matches, embedded names included,
     fill the remaining 6-entry / 8 KB ranked budget.
- Read/write ordering in the fallback is a fact, not a name shape. A route the
  endpoint map marks as a write is a write; otherwise a tool's own `readOnlyHint`
  decides — a GET route annotated non-read (`downloadLogs` writes a CSV) counts
  as a write, and an off-map or read-annotated name reads. The name heuristic this
  replaced read every `list*` tool as a write, and defaulting off-map names to
  `GET` let a loose match reach `generate_prefab_ui`, a tool that executes code
  (`src/nextdns_mcp/constants.py`, `is_write_tool`).
- Byte budgets are part of the contract: 1,400 characters of description per result, 8 KB
  for a ranked answer, 128 KB for the fallback, top 6 ranked entries
  (`src/nextdns_mcp/tool_search_answer.py`, `src/nextdns_mcp/tool_search.py`).
  Exact full-name matches are the one exception to the top-6 / 8 KB ranked limits: they
  are kept ahead of every other result, non-exact results fill only the capacity left
  under 6 entries / 8 KB, and the whole answer stays under the 128 KB ceiling
  (`src/nextdns_mcp/tool_search_answer.py`, `src/nextdns_mcp/tool_search.py`).
  The fallback gets its own larger ceiling because it *is* the catalog: an answer that
  silently drops entries teaches the caller the catalog is smaller than it is
  (`src/nextdns_mcp/tool_search_answer.py`, `src/nextdns_mcp/tool_search.py`).
- `CallToolShapeMiddleware` repairs the three ways live callers wrap `call_tool` wrong —
  the whole search answer where a name belongs, a name typed from memory, and parameters
  sent beside `name` instead of inside `arguments`. A re-target is reported on the payload
  and in the log, and an answer whose head is a write is refused rather than run
  (`src/nextdns_mcp/tool_search_shape.py`). Its load-bearing position in the
  middleware chain is specified below.
- The catalog block of the `initialize` instructions is emitted only with disclosure
  on; `NEXTDNS_TOOL_SEARCH=off` omits it and the closing directive together. Under
  disclosure, a non-empty catalog at or below `ADVERTISE_CATALOG_MAX_TOOLS`
  (`src/nextdns_mcp/usage.py`) states every tool name by the exact name `call_tool`
  takes. Above that — and for an empty catalog, where there is nothing to list — the
  names are omitted and both discovery tools are described: `search_tools`, whose
  answers carry the exact names and schemas, and `call_tool`, which runs one of them
  by that exact name. `tools/list` publishes the catalog only when
  `NEXTDNS_TOOL_SEARCH=off` (`src/nextdns_mcp/usage.py`, `src/nextdns_mcp/server_factory.py`).
  The threshold was originally 12; #919 raised it to 1000 so all 81 shipped tool names
  are advertised, and added the closing directive to call `search_tools` first. That
  directive is instruction, not enforcement: `CallToolShapeMiddleware` executes a
  well-formed `call_tool` call that already names a registered tool without a prior
  search, and normalises some near-miss read names to the tool they match
  (`src/nextdns_mcp/tool_search_shape.py`).
- Disclosure hides names; it does not grant or withhold permission. The ACL, the
  destination allow-list, redaction, and the typed error contract live on the client every
  call path goes through, so a hidden tool is still callable and a visible tool is still
  denied when it should be (ADR 0001 "On top of the surface", and
  `docs/troubleshooting.md:41-42`).

## Middleware execution and call logging

`create_mcp_server()` adds middleware in its execution order: FastMCP runs the
first-added middleware outermost. The load-bearing order is:

1. `CallToolShapeMiddleware`, only under disclosure;
2. `StripExtraFieldsMiddleware`;
3. `CallLogMiddleware`, only when `NEXTDNS_CALL_LOG` is set.

Shape repair must run before the extra-field filter because the misplaced parameters it
rescues are exactly the unknown keys the filter would otherwise drop. It must also run
before the call log so the log records the resolved tool name and repaired arguments,
not the malformed incoming call.

The synthetic `call_tool` dispatches through the server's own `call_tool` and therefore
re-enters the whole chain for the resolved target. `constants.SYNTHETIC_TOOL_NAMES` skips
`search_tools` and `call_tool` for call logging so one disclosed call does not produce two
rows, and the outer relaxation pass keys on the resolved target rather than the wrapper.
The invariant across FastMCP upgrades is **exactly one call-log row per executed call**,
under the real tool name and carrying the arguments the tool actually received. The
disclosure-proxy row test in `tests/unit/test_call_log.py` detects a dispatch change;
treat that failure as a chain-order question before changing logging behavior.

## Consequences

**Gained**

- The catalog can keep growing with the document without a per-session context cost, and
  without the client holding names it will never use.
- A query that matches nothing degrades to the whole surface, reads first, instead of an
  empty list that sends the model off to invent a tool.
- A caller that names a tool gets that tool, whatever its description happens to say.
- Mis-shaped `call_tool` wrappers become a call, or a refusal that says why, instead of a
  step that ends with no call at all.

**Accepted costs**

- `tools/list` is no longer the catalog by default. A client that expects to enumerate
  tools has to set `NEXTDNS_TOOL_SEARCH=off`, and that is the most common question about
  this server — which is why it is answered in `README.md`, `docs/getting-started.md`,
  `docs/usage.md`, `docs/faq.md`, and `docs/troubleshooting.md`.
- `search_tools` and `call_tool` are public contract now: renaming them breaks every
  client that learned them.
- A ranked search answer is not the whole catalog, so a caller must not infer catalog
  size from one answer.
- The transform borrows FastMCP's private surface — `_search`, `_make_search_tool`,
  `_make_call_tool`, and the privately-set `_max_results` — which is
  why the `fastmcp>=4.1.8` floor in `pyproject.toml` is kept with it. The complete
  upstream compatibility inventory and its bump checks live in
  [ADR 0008](0008-upstream-integration-compatibility-surface.md); these private hooks
  can otherwise fail at request time without an import or type-checking failure.
- The word memos and per-tool payload caches assume a static catalog registered once at
  startup. A tool re-registered at runtime is a fresh instance with a fresh entry, and the
  stale entry lives for the life of the process.
- Read/write classification drives ordering and the refusal of a re-targeted write; it is
  not the authorization layer, and a wrong classification is a ranking bug, never a grant.

## History

- `e808646` (#378, 4.0.0): progressive disclosure lands with the one-tool-per-operation
  surface — "discovery is gated, access is not" — initially offered as three modes.
- The pattern-match mode is dropped before that release ships; the accepted set is `off`
  and `bm25`, for the ranking and validation reasons recorded above.
- `81142b4` (#471): documentation re-pointed at the hand-written tools the surface rewrite
  left behind.
- `614f829` (#570): off-map tools are classified from their own `readOnlyHint` instead of
  a default `GET`, closing the path where a loose BM25 match could invoke
  `generate_prefab_ui`.
- `6df1cd5` (#590): the `fastmcp` pin becomes a `>=4.1.8` floor — the version the borrowed
  search-transform surface is pinned against.
- `c07e77ad` (#919, re-merged in `da452529` / #931): `ADVERTISE_CATALOG_MAX_TOOLS`
  raised 12 → 1000 so all 81 tool names are advertised in `initialize`, plus the
  `search_tools`-first directive — both shipped among that commit's broader
  search-relevance changes, with which the two live-model sweeps reached 100/100.
