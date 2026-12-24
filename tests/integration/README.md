# Integration Tests

Follow the [testing and quality gate rules](../../AGENT.md#testing-and-quality-gates) and [ADR 0011](../../docs/architecture/0011-deterministic-gates.md) to place tests in the right tier.

## Three verification tiers

| Tier | Location / runner | What belongs there |
|------|-------------------|--------------------|
| Fast unit and contract tests | `tests/unit/` (`uv run pytest tests/unit`) | Offline behavioral tests of public tools, validators, ACL checks, error payloads, `Rx` component trees, and disclosure over mocked transports. Never call the live NextDNS API or download Pyodide from the network. |
| Local subprocess and sandbox integration tests | `tests/integration/` | Real local Deno/Pyodide worker processes against a pre-seeded local cache and local fixture HTTP servers, verifying sandbox disposal, timeouts, cancellation, and wire validation end to end. Never call the live NextDNS account. |
| Built-container and live E2E checks | `scripts/run_container_e2e.py` and `scripts/ai_e2e_harness.py` | Real MCP wire calls and `/health` against a built container (including catalog coverage per [ADR 0001](../../docs/architecture/0001-openapi-spec-generated-tools.md)), and model-driven scenarios on designated test profiles. Driven by CI workflows. |

## Rules for tests in this directory

- Exercise behavior through public interfaces, worker stdin/stdout protocol, or HTTP wire calls. Never assert on source text or AST shapes.
- Use a per-test or per-worker writable scratch directory and clean it up. Never share mutable worker interpreter state between tests or expect interpreter reuse across renders.
- Keep network access local to loopback fixture servers. Live NextDNS calls belong only in the designated E2E harnesses above.

## Running

```bash
uv run pytest tests/unit -q
uv run pytest tests/integration -q
uv run python scripts/run_container_e2e.py --help
```
