# ADR 0003 — Progressive tool disclosure and call logging

Status: accepted

## Context

Listing 81 fully described OpenAPI tools costs over 100 KB (about 26k tokens) per session. Disclosure must keep that context small without hiding access rules, breaking models that know exact tool names, or multiplying call-log rows through proxy re-entry.

## Decision

**Use stock FastMCP BM25 search with public configuration hooks, two-middleware execution, and honest `initialize` instructions. Disclosure never changes authorization.**

1. Read `NEXTDNS_TOOL_SEARCH` once per server config: accept only `bm25` (default) or `off`; raise `ConfigurationError` on any other value.
2. In `bm25` mode construct stock `fastmcp.server.transforms.search.BM25SearchTransform` with `max_results=6`, `always_visible=["overviewDashboard", "plotAnalytics"]`, and a pure `search_result_serializer` passed to the public constructor parameter. Never subclass to override `_search`, `_make_search_tool`, or `_make_call_tool`, never mutate `_search_result_serializer` or `FunctionTool.fn`, and never patch `Tool.model_copy` behavior.
3. Write `compact_serializer` as a pure function (no `ContextVar` mode flags) returning at most 8 KiB of JSON-ready entries with `name`, `title`, description capped at 1,400 characters, and `inputSchema`. When given an empty sequence (`[]` from a zero-hit query), return a compact object or list under 2 KiB naming domain areas and example query terms (`denylist`, `analytics series`, `rewrite`, `security`, `dashboard`) and telling the caller to retry with broader words or an exact operation name. Never return the full catalog from a zero-hit search.
4. In `bm25` mode `tools/list` exposes exactly four tools: `overviewDashboard`, `plotAnalytics`, `search_tools`, and `call_tool`. All remaining model-visible tools (79 in the default catalog: the 78 OpenAPI-generated tools plus `dohLookup`, plus the opt-in generative UI tools when enabled) remain callable by exact name. Set the stock transform's `always_visible` pin list to the two entry tools and verify by contract test that `search_tools` catalog filtering excludes app-only tools (`visibility=["app"]`) via `is_model_visible`.
5. In `off` mode mount no search transform, list every real tool, and omit the disclosure block from `server.instructions`.
6. Write `server_instructions` as short directives:
   - Describe one-tool-per-`operationId` naming, `overviewDashboard`/`plotAnalytics`/`dohLookup` roles, and typed error payloads with `code` and `hint`.
   - Under `bm25`, state that `overviewDashboard`, `plotAnalytics`, `search_tools`, and `call_tool` are listed directly, that `search_tools` returns exact names and `inputSchema` for the rest, and that callers knowing an exact tool name may pass it to `call_tool` directly. Never claim guessing exact names fails and never list all 81 names in `initialize`.
7. Under `bm25`, run middleware in this exact execution order (first added runs outermost): `CallToolShapeMiddleware` then `CallLogMiddleware` (when `NEXTDNS_CALL_LOG` is set). Do not add argument-stripping or coercion middleware; normalization runs inside tools per [ADR 0001](0001-openapi-spec-generated-tools.md).
8. Keep `CallToolShapeMiddleware` under 200 lines as a pure shape repair for `context.message.name == "call_tool"` only:
   - Pass `{"name": <registered string>, "arguments": <dict>}` calls straight through.
   - Lift non-`arguments` sibling parameters into `arguments` when they match the target tool's `inputSchema` properties.
   - Reject ambiguous or unsafe payloads — including a search-answer list/object whose top match is a write — by returning a `ToolResult` typed `invalid_argument` refusal per [ADR 0010](0010-fail-closed-transport-and-typed-errors.md), never raising bare `ToolError`. Never re-target a write based on fuzzy name similarity.
9. Keep `CallLogMiddleware` writing exactly one canonical JSONL row per executed real tool call:
   - Skip outer proxy frames for `search_tools` and `call_tool` (`SYNTHETIC_TOOL_NAMES`) and record the inner target execution once with its resolved tool name and effective arguments.
   - Resolve tool names through one shared helper `resolve_tool_for_dispatch(server, name)` that tries `await server.get_tool(name)` and then `parse_hashed_backend_name(name)` plus `await server.get_tool_by_hash(digest, local_name)`. Record the resolved `tool.name`, never a raw `__<12hex>_` prefix.
   - Open one `O_APPEND | O_CREAT` file descriptor with mode `0600` for the middleware lifetime, write one bounded JSON line per call under an `asyncio.Lock`, and close the descriptor in `server_lifespan`. Never open and close the log file per call, and never log credentials or URL query strings.
10. Preserve disclosure and call-log contracts with behavioral tests driving real `server.call_tool` and MCP wire calls under `bm25` and `off`: four listed tools in `bm25`, app-only callbacks absent from `search_tools`, zero-hit answer under 2 KiB, typed shape refusals, hashed callback calls logged once under canonical names, and middleware order asserted through execution behavior.

## Consequences

- Progressive disclosure uses public FastMCP hooks with no private transform or function monkeypatching and cannot dump 100 KB catalogs on a typo query.
- Models with exact tool names can call directly; models without schemas get compact bounded search answers.
- Call logging has one write path, one handle, and unambiguous canonical tool names even with `FastMCPApp` callbacks and disclosure re-entry.
