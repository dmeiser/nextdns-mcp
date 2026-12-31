# AGENT.md — Directive rules for agents and contributors

Follow these rules on every change. Gate settings live in `pyproject.toml` and CI. ADRs in `docs/architecture/NNNN-*.md` are binding specifications; read the ADR for your change area first.

## Git and pull requests

- Work on a feature branch and open a pull request. Never push to `main`, never approve a PR, and never merge a PR; humans review, approve, and merge.
- Open PRs with the single release label `no-release`. Never add or modify `bump-*` labels; only the repository owner sets release bump labels.
- Never commit secrets. Keep changes minimal and self-contained. Do not weaken a lint, type, coverage, or benchmark gate to make a change pass.

## Architecture and safety directives

- **Tools and validation (ADRs 0001, 0010):** generate one tool per OpenAPI `operationId` with FastMCP's parser and our `AccessControlledClient` transport. Never use `FastMCP.from_openapi()` or add parallel endpoint tools. Normalize and validate every tool call through `normalize_arguments` and that tool's compiled `pydantic_core.SchemaValidator` — never import `jsonschema` in `src/` or add a second validator. Never write `_impl` forwarding wrappers or module `__getattr__` shims.
- **Typed errors and profile IDs (ADRs 0001, 0010):** call `api_request_payload()` for REST (use `fetch_analytics_payload()` plus `is_error_payload()` for raw analytics). Return expected refusals as fresh `ToolResult` payloads with `is_error=True`, `structured_content` set, and the codes defined in ADR 0010. Never raise bare `ToolError` for expected refusals, never narrow with `assert`, and always report dropped arguments in `ignored_arguments`.
- **Access control and logs (ADRs 0004, 0010):** enforce `NEXTDNS_READ_ONLY`, `NEXTDNS_READABLE_PROFILES`, `NEXTDNS_WRITABLE_PROFILES`, and `NEXTDNS_PROTECTED_PROFILES` on every write and profile ACL on every read, regardless of tool `visibility`. Never log URL query strings, API keys, or merged `httpx` exception URLs at INFO or above; use `redacted()` and `log_safe_error()`.
- **State and lifecycle (ADRs 0004, 0009):** keep imports side-effect-free (no `.env` loading, env mutation, or client/server creation). Store mutable state per server in `ServerResources`, honor the `ServerConfig` ACL mode, keep warm `get_async()` synchronous, and close every long-lived client in `server_lifespan`. Keep `/health` binary per ADR 0009.
- **Disclosure and call log (ADR 0003):** use stock `BM25SearchTransform` with its public `search_result_serializer`, the pinned `always_visible` UI tools, and the two-middleware chain (`CallToolShapeMiddleware` then `CallLogMiddleware`). Write one call-log row per executed call under its canonical tool name. Never monkeypatch FastMCP private hooks.
- **UI layers (ADRs 0002, 0005):** preserve plain JSON tools alongside App tools. Build curated apps on one `FastMCPApp` via `app.add_tool`, `DigestTool.convert_result`, `Rx` client state, and read-only `visibility=["app"]` callbacks using `on_success=SetState` on `RESULT` — never `result_key`. Run generative Python only in single-use per-render server Pyodide workers and validate its wire tree against closed component props and local-state actions before returning. Keep `charts.py` free of `prefab_ui`. Pin `fastmcp` and `prefab-ui` in `pyproject.toml` (ADR 0008); never write unit tests asserting package versions.
- **Code and comments (ADR 0011):** use public upstream APIs, plain functions, and small cohesive classes; every abstraction must earn its keep. Keep only comments that state a non-obvious current constraint or a referenced security/upstream workaround; delete restatements, ticket chronology, and gate meta-commentary. Container channels follow ADRs 0006 and 0007 strictly.

## Testing and quality gates

- **Three test tiers:** put fast offline behavioral and contract tests in `tests/unit/`, local subprocess/sandbox integration tests in `tests/integration/`, built-container MCP wire and `/health` checks in `scripts/run_container_e2e.py`, and live model checks on designated test profiles in `scripts/ai_e2e_harness.py`.
- **Test real behavior:** exercise public tools, transports, and wire outputs. Never write AST-inspection or source-grepping tests for code structure — enforce structure with `import-linter` and Ruff. Never add coverage-suppression comments or mock-only filler; simplify unreachable branches and reach every branch with a real behavioral test.
- **Infrastructure invariants:** validate GitHub Actions, Dockerfiles, and release rules with pinned `actionlint` and `scripts/check_workflows.py` in CI steps, never in pytest.
- Run the full validation commands before handing off a change and make every gate pass:

```bash
uv run ruff check src/ tests/ scripts/
uv run ruff format --check src/ tests/ scripts/
uv run ty check
uv run lint-imports
uv run python scripts/check_invariants.py
uv run pytest tests/unit
```
