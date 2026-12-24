# AGENT.md — Rules for AI agents and contributors

Canonical contributor guide. Tool settings live in `pyproject.toml` and CI, not duplicated here. ADRs are `docs/architecture/NNNN-*.md`; read the ADR for the area you touch. ADRs 0011–0014 record accepted target architecture; their `Implementation status` sections state what is live now versus landing in phased PRs. Never write code for an unlanded target rule that breaks current tests.

## Git and pull requests

- Never push to `main`. Work on a feature branch and open a PR. Never approve or merge PRs; humans review, approve, and merge.
- Open PRs with one release label, `no-release`. Only the repository owner sets `bump-*` labels; never add or edit them yourself.
- Never commit secrets. Keep changes small and self-contained. Preserve README and CI content; update README run/test docs if adding a top-level file.

## Architecture and safety intent

- **Generated tools (ADRs 0001, 0011):** generate from `src/nextdns_mcp/nextdns-openapi.yaml` with FastMCP's parser and our transport. Never use `FastMCP.from_openapi()` or hand-write a parallel endpoint surface. Composites are `plotAnalytics`, `dohLookup`, and `overviewDashboard`. Do not add parallel argument validators.
- **Typed errors and profile IDs (ADRs 0010, 0011):** tools call `api_request_payload()`, never `_api_request()` or private wrappers around it. Raw analytics callers use `fetch_analytics_payload()` and `is_error_payload()`. Cross-module error helpers use public names. A resolver returning neither ID nor error must yield `internal_error`, never `assert`. Add new profile-resolution call sites to the site tables in `tests/unit/test_profile_resolver.py` while those tests apply.
- **Writes and logs:** enforce profile IDs, `NEXTDNS_WRITABLE_PROFILES`, `NEXTDNS_READ_ONLY`, and protected profiles on every write (`docs/safety.md`). Never log URL query strings or API keys at INFO or above: use `redacted()` and `log_safe_error()` from `src/nextdns_mcp/client.py` and keep `httpx`/`httpcore` loggers at WARNING.
- **Config and resources (ADRs 0004, 0009):** imports never load `.env`, mutate env, or build servers/clients. Use `configure()` and per-server `ServerResources`. Register every long-lived client with its server and close all in `server_lifespan`, draining redirect pools. Keep `/health` a binary readiness probe with no credential-validity details.
- **Disclosure and call log (ADR 0003):** each executed call yields exactly one call-log row under the real tool name. Keep current middleware order until ADR 0011's in-tool normalizer lands. Dropped or coerced arguments must stay reported (`ignored_arguments` and hint).
- **UI and boundaries (ADRs 0005, 0002, 0012, 0013):** keep plain JSON tools alongside App tools. Keep `charts.py` free of `prefab_ui` and dashboard boundaries per current tests. Do not add new `_impl` wrappers or module `__getattr__` shims; existing wrappers pass current forwarding tests until retired. Model-written Python runs only in the hermetic server sandbox with server-side wire validation. Never bump FastMCP or `prefab-ui` in unrelated PRs; ADR 0012 sets exact pins in its implementation cutover. Container channels follow ADRs 0006 and 0007.

## Taste, gates, and testing

- Prefer plain functions and small cohesive classes over wrappers, shims, speculative knobs, and regex parsers for structured formats. Use public upstream APIs; borrowed private hooks need an ADR entry and contract test. Every abstraction must earn its keep.
- Comments: keep only a non-obvious current constraint, a referenced upstream/security workaround, or an invisible failure mode. Delete code restatements, git-history or ticket narration, and gate meta-commentary.
- Run the gates configured in `pyproject.toml` and `.github/workflows/unit-tests.yml` (target gates in ADR 0014). Never skip failing tests or narrow a gate's scope:

```bash
uv run ruff check --fix src/ tests/ scripts/
uv run ruff format src/ tests/ scripts/
uv run mypy src scripts tests
uv run xenon --max-absolute A --max-modules A --max-average A src/ scripts/
uv run pytest tests/unit --cov=src/nextdns_mcp --cov=scripts --cov-report=term-missing
```

(`xenon` stays until ADR 0014's Ruff `C901` cutover lands.)
- Add unit tests in `tests/unit/` for new behavior (`tests/integration/` holds no unit tests). Keep CI's statement and branch coverage thresholds; write specific reasons on `# pragma: no cover`. Put workflow, Dockerfile, and action-security assertions in CI validators (`actionlint`, workflow security steps, container E2E), not new pytest files; only existing test exceptions remain.
