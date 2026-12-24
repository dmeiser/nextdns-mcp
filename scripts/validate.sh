#!/usr/bin/env bash
set -euo pipefail

uv lock --check
uv run ruff check src/ tests/ scripts/
uv run ruff format --check src/ tests/ scripts/
uv run mypy src scripts tests
uv run lint-imports
uv run python scripts/check_invariants.py
uv run python scripts/check_workflows.py
command -v deno >/dev/null 2>&1 || { echo "deno is required for unit tests (sandbox smoke tests skip without it)" >&2; exit 1; }
uv run pytest tests/unit --cov=src/nextdns_mcp --cov=scripts --cov-branch --cov-report=json
uv run python scripts/check_coverage.py coverage.json
