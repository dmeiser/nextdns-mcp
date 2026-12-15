# Integration Tests

This directory holds no tests. The integration layer lives in the unit suite and in
`scripts/`, and this file says which is which, so nobody adds a live-API test here by
accident or looks for coverage that has moved.

## Where the integration coverage lives

| Concern | Where it runs |
|---------|---------------|
| Server creation, disclosure wiring, tool registration | `tests/unit/test_mcp_server.py` — mocked, no live API calls |
| The spec-generated surface: one tool per `operationId`, the endpoint registry, the transport that keeps the ACL in the path | `tests/unit/test_spec_tools.py` |
| The typed error contract, asserted through a generated tool | `tests/unit/test_error_contract.py` |
| Profile access control, including the `NEXTDNS_PROTECTED_PROFILES` denylist | `tests/unit/test_access_control.py`, `tests/unit/test_access_controlled_client.py` |
| The real MCP wire over a built container, plus `/health` | `scripts/run_container_e2e.py`, run by `.github/workflows/e2e-container.yml` |
| Live model-driven validation against the account | `scripts/ai_e2e_harness.py` (see `scripts/README.md`) |

## Tool-surface contract

[ADR 0001](../../docs/architecture/0001-openapi-spec-generated-tools.md) defines the generated catalog and its exceptions. The composite tools covered beside it are `overviewDashboard`, `plotAnalytics`, and `dohLookup`. The container E2E job pins `NEXTDNS_TOOL_SEARCH=off` so its steps can name tools directly instead of using the default disclosure pair.

## Running the tests

```bash
uv sync

# The suites above (no API key, no network)
uv run pytest tests/unit/test_mcp_server.py tests/unit/test_spec_tools.py \
  tests/unit/test_error_contract.py tests/unit/test_access_control.py \
  tests/unit/test_access_controlled_client.py -v

# Coverage over the same code paths
uv run pytest tests/unit --cov=src/nextdns_mcp --cov-report=term-missing
```

The container E2E run needs a built image and an API key and is driven by CI; run it
with `uv run python scripts/run_container_e2e.py --help` for its own options.

## Adding tests

Follow the [development and quality rules](../../AGENT.md#development-and-quality-rules) and place coverage for this layer as follows:

- New behaviour in the generated surface: add to `tests/unit/test_spec_tools.py` (or
  `test_error_contract.py` when the point is the payload shape). Use mocks; no live calls.
- New local/composite tool: cover it in its own unit suite, and add its exception to
  `scripts/validate_schema.py` so the catalog-to-document check still holds.
- Anything that needs the real API belongs in `scripts/run_container_e2e.py` (deterministic
  wire checks) or `scripts/ai_e2e_harness.py` (model-driven), not in this directory.
