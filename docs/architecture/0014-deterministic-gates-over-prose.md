# ADR 0014 — Deterministic gates over prose and lean contributor instructions

Status: accepted (target architecture; implementation phased). Supersedes [ADR 0008](0008-upstream-integration-compatibility-surface.md)'s manual private-hook inventory approach with exact pins, public-API preferences, and contract tests (inventory prose is retired as implementation lands) and replaces quality-tooling rules previously stated in `AGENT.md`.

## Context

`AGENT.md` grew to 90 lines (~10.9 KB) by restating tool configuration and compensating with prose for missing or misfiring automated checks:

- Line 57 says Ruff, mypy, coverage, and complexity configuration belongs in `pyproject.toml` and CI, then lines 60–66 duplicate the commands. One bullet references a "planned" workflow guard step while another bullet says it is already live.
- Hand-written prose mandates structural boilerplate (`_impl` parameter re-declaration) and manual checklists (registering profile call sites) that drift.
- Five bespoke AST boundary test modules total 2,225 lines, including a 577-line private-import test carrying a `LEGACY_CROSS_MODULE_PRIVATES` allowlist of known private imports.
- `xenon --max-absolute A` (cyclomatic complexity ≤ 5 on every block) forces artificial function splitting and tricks such as `any((a, b))` tuple allocation to disable short-circuiting, while `transport.py` decompression and `tools/logs/stream.py` CSV scanning pass untyped state tuples/dicts across tiny helpers.
- Ruff enables only `E4`, `E7`, `E9`, `F`, `I`, and `RUF100`; mypy sets only `disallow_untyped_defs` on `nextdns_mcp.*` and `scripts.*` (not `strict`); dependency floors (`fastmcp>=4.1.8`, `prefab-ui>=0.21.1,<0.22`, `mypy>=1.20.1`) resolve to FastMCP 4.2.9, Prefab 0.21.1, and mypy 2.4.1 despite heavy private or version-coupled hooks.
- Prose rules that lacked automated checks are widely violated: comments and docstrings narrate issue numbers, PRs, and "used to..." history; `## History` sections in ADRs duplicate `git log` (~113 lines across seven ADRs); ADR 0002 cites a removed `_renderer_csp()` symbol and ADR 0008 describes an in-place `__class__` `RenderedApp` swap that current code no longer uses. `docs/generative-ui.md` states three different CSP policies in adjacent sections.
- `.github/workflows/unit-tests.yml` runs four jobs that each repeat checkout and `uv sync --frozen --all-extras` and embeds ~130 lines of bash/Python in YAML to parse `coverage.json`.

## Decision

### 1. Ruff replaces xenon and hand-written boundary tests

- Remove `xenon` (dev dependency and CI job). Use Ruff `C901` with `[tool.ruff.lint.mccabe] max-complexity = 10`. Split functions by cohesive responsibility, never to dodge a counter.
- Expand `[tool.ruff.lint]` to an explicit rule list with `preview = true` (needed for `PLC2701` in Ruff 0.17):

```toml
preview = true
select = ["E", "W", "F", "I", "UP", "B", "SIM", "ASYNC", "C4", "PIE", "PERF", "RET", "RSE", "RUF", "LOG", "G", "C901", "SLF001", "PLC2701"]
```

  - `preview = true` also enables preview rules inside listed group prefixes (for example `RUF105`); the exact list above was dry-run measured on `src/` with Ruff 0.17.7 at **119 findings** before cleanup, not guessed. Any future prefix addition requires a dry run.
  - Omit `TID252` (relative intra-package imports are consistent house style), `PT` (churn across thousands of tests), `TC` (Pydantic/FastMCP runtime annotations must not move into `TYPE_CHECKING`), and broad `S` (sandbox `subprocess` spawning is intentional and already guarded). Keep `per-file-ignores` narrow (for example `ASYNC109` only on timeout-managing sandbox wrappers).
  - Enforce cross-module privacy with Ruff `SLF001` and preview `PLC2701` at **0 violations in `src/`** with no source grandfather list (`tests/**` may have targeted `per-file-ignores` where tests deliberately exercise module internals, migrating to constructor seams per ADR 0011). Fix `G004` by switching f-string logs to lazy `%s` arguments.
- Fix `src/nextdns_mcp/spec_routes.py`'s YAML loader expression to pass a concrete safe `CSafeLoader` class directly instead of `getattr(yaml, "CSafeLoader", yaml.SafeLoader)` so static analysis sees an unambiguous safe loader.

### 2. Mypy strictness scoped realistically

- `[tool.mypy]` keeps `python_version = "3.12"`, `files = ["src", "scripts", "tests"]`, and `mypy_path = "src"`.
- A per-module override `[[tool.mypy.overrides]] module = ["nextdns_mcp.*", "scripts.*"] strict = true` enables full strict checking on source and scripts (verified accepted by mypy 2.4.1; baseline measured 20 errors in `src/nextdns_mcp` and 18 in `scripts`, 38 total). Pin `mypy>=2.4,<3` in the dev group.
- `tests.*` is not set to full `strict` in one step (measured 4,913 strict errors across 108 files). Phase `disallow_untyped_defs` on `tests.*` via an explicit per-module ratchet list that may only shrink.

### 3. Architecture boundaries via `import-linter` and Ruff

- Add `import-linter` to `dependency-groups.dev` (uses the `grimp` import-graph builder, which includes deferred function-local imports). Configure in `pyproject.toml` under `[tool.importlinter]` with `root_package = "nextdns_mcp"`, `include_external_packages = true` (required for contracts banning external packages such as `prefab_ui`), and `exclude_type_checking_imports = true`.
- Use `[[tool.importlinter.contracts]]` entries of type `layers`, `independence`, and `forbidden` for: server/composition layers over `spec`/`apps`/`tools` over `transport`/`clients` over `profile_access`/`errors`; `errors` as a leaf importing no sibling NextDNS modules; `nextdns_mcp.charts` and `nextdns_mcp.spec` forbidden from `prefab_ui` (explicit `allow_indirect_imports` chosen per contract and verified in CI); `call_log` forbidden from generative UI validation modules; `apps` and `spec` independent (neither imports the other internally — composition root in `server.py` wires them).
- Run `uv run lint-imports` directly in CI. Replace the five hand-written `test_*boundar*.py` import-graph and private-import AST suites (2,225 lines) and `LEGACY_CROSS_MODULE_PRIVATES` with these contracts and Ruff `SLF001`/`PLC2701`. Delete implementation-trivia tests (such as which single module may instantiate one chart class) while keeping behavioral tests and one subprocess import-purity test (fresh interpreter `sys.modules` check that importing non-UI modules and building the default server loads neither `prefab_ui` nor generative sandbox modules and does not mutate `os.environ`). Fix `call_log/evidence.py` so it does not import the generative validator allowlists at module import time.

### 4. Custom CI checks are standalone scripts, not pytest tests

- Honor the existing policy against new pytest tests for GitHub Actions workflows, Dockerfiles, and repository infrastructure. Put custom structural and infrastructure checks in small committed Python scripts invoked directly as CI steps:
  - `scripts/check_invariants.py` — one AST pass per file checking `assert` in `src/` (or Ruff `S101` for `assert` alone), direct `_api_request` use outside `transport.py`, `os.environ`/`os.getenv` reads outside `config.py` and the default ACL resolver, `jsonschema` imports inside `src/nextdns_mcp` after ADR 0011 lands, imports from private upstream modules (`prefab_ui.sandbox._pyodide` etc.), in-place `__class__` swaps or `FunctionTool.fn` patching, `# pragma: no cover` without a why comment, and `log` URL arguments lacking redaction where applicable. It also checks written-instruction hygiene below.
  - `scripts/check_coverage.py` — reads `coverage.json`, verifies `meta.branch_coverage` is true, and checks integer `num_statements == covered_lines` and `num_branches == covered_branches` for total and each file. Replaces the inline YAML percent-string parser with no loss of gate strength. Coverage scope stays at current 100% statement and branch requirements on `src/nextdns_mcp` and `scripts` unless maintainers explicitly approve a separate change scoping per-file 100% off LLM benchmark glue — this ADR does not relax coverage.
  - `scripts/check_workflows.py` — extracts the existing workflow security invariants (40-hex `uses:` pins, no `write-all` top-level permissions, fork/release gates) from inline YAML Python so they can be read and maintained as a script, run as a CI step alongside pinned `actionlint`. Do not add pytest tests for these validator scripts; CI runs them directly against the repository.
- Consolidate CI `mypy` and `ruff` jobs into one `quality` job sharing one checkout and one `uv sync --frozen --all-extras` (and remove the `xenon` job). Keep the workflow display `name: Unit Tests` unchanged because `.github/workflows/auto-merge-cleanup-evidence.yml` matches that exact name. Keep `uv lock --check` running once per workflow.

### 5. Exact dependency pins and public upstream APIs

- Pin `"prefab-ui==0.21.1"` and `"fastmcp==4.2.9"` exactly in `project.dependencies` and declare `pydantic` (and `pydantic-core` when imported directly) explicitly with bounded major ranges (`>=2.12,<3` matching resolved lock). Dependabot proposes deliberate bump PRs; a version bump must pass contract tests before review and is never treated as a lockfile-only change when wire schemas or hook behavior are involved.
- Prefer public APIs (`app.add_tool`, `Tool.convert_result`, `BM25SearchTransform(search_result_serializer=...)`, `importlib` package paths) over private attributes (`_local._add_component`, `_make_search_tool`, `FunctionTool.fn` mutation, `prefab_ui.sandbox._pyodide`). `check_invariants.py` enforces this list deterministically.

### 6. Written instructions budget and what stays in prose

Prose keeps only architectural intent, security rationale, human release governance, and taste. Everything mechanically checkable moves to the gates above.

- `AGENT.md` budget: at most **40 lines** and **5,000 bytes**, checked by `check_invariants.py`. It never duplicates configuration rationale or linter-rule explanations; at most one short local verification command block matching current CI gates is allowed during migration.
- ADR hygiene, enforced by `check_invariants.py`: no heading lines matching `^## History` and no line-number references of the form `file.py:NN` outside inline code spans in `docs/architecture/*.md` (rule text may mention the pattern inline in backticks). ADRs describe decisions, context, consequences, and — while target ADRs are being rolled out — an explicit `Implementation status` section. Superseded ADRs carry a `Status:` link to the amending/superseding ADR rather than rewritten history. History belongs in `git log` and GitHub Releases. `CHANGELOG.md` version presence is checked in `scripts/version_sync.py` rather than prose checklists.
- Code comment hygiene: `check_invariants.py` caps `issue #`/`WORK-` ticket references in `src/nextdns_mcp` comments/docstrings at a small reviewed allowlist (at most 10, reserved for non-obvious upstream bug or security workarounds with links). Judging whether a sentence earns its place beyond those mechanical patterns remains human/LLM review judgment.
- `.github/copilot-instructions.md` stays a one-line pointer to `AGENT.md` with no extra rule text. Prose that must be deleted once its gates are live includes: duplicated command/config paragraphs, `_impl` wrapper forwarding rules, manual profile-site registration instructions once site discovery is automated, private-boundary and `import-linter` restatements, xenon rules, manual ADR 0008 hook checklists, and Docker channel micro-rules duplicated from ADRs 0006/0007.

## Consequences

- Contributors get fast, specific tool feedback from Ruff, mypy, and `lint-imports` instead of reading pages of prose or tripping brittle custom AST tests.
- Removing xenon's per-block CC ≤ 5 cap lets cohesive functions be written plainly, while `C901` still catches runaway branching.
- Exact pins trade automatic minor dependency uptake for wire/contract stability; dependency upgrades become deliberate PRs with contract test evidence.
- This documentation PR lands the ADRs and lean `AGENT.md` before the implementation PRs that install the new gates.

## Implementation status

- **Live on `main` today:** Ruff `E4/E7/E9/F/I/RUF100`, `xenon` CC ≤ 5, current mypy non-strict config, bespoke `test_*boundar*.py` suites, inline YAML coverage/security scripts, and the 90-line `AGENT.md` (replaced in this docs PR).
- **Phased implementation PRs:** the first implementation PR lands exact pins, the Ruff expansion (`C901` replacing xenon immediately), mypy per-module `strict = true` on source and scripts, and script-based CI coverage/workflow checks with identical verdicts. Subsequent cleanup PRs remove the AST boundary suites once `import-linter` contracts and private-import cleanup cover them and add the `AGENT.md`/ADR hygiene and comment-reference checks to `check_invariants.py`. The `AGENT.md` line/byte budget in this PR applies immediately and is kept without requiring `check_invariants.py` to exist first.
