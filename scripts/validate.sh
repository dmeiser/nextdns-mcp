#!/usr/bin/env bash
set -euo pipefail

# Mirrors the CI checks (.github/workflows/unit-tests.yml): the lockfile check,
# the generated uv build inputs, and one set of static gates, each required to
# exit 0.
uv lock --check
uv run python scripts/uv_release_sync.py --check
uv run ruff check src/ tests/ scripts/ benchmarks/
uv run ruff format --check src/ tests/ scripts/ benchmarks/
uv run mypy src scripts tests
uv run lint-imports
uv run python scripts/check_invariants.py
uv run python scripts/check_workflows.py

# The unit tests are fully offline: the Deno sandbox smoke tests skip when
# deno is absent from PATH. The Tier-2 live sandbox tests run separately
# against a real deployment: uv run pytest tests/integration/
uv run pytest tests/unit --cov=src/nextdns_mcp --cov=scripts --cov-branch --cov-report=json
uv run python scripts/check_coverage.py coverage.json
