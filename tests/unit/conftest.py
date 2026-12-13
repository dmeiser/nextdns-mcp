"""Shared fixtures for the unit-test suite."""

from typing import Any

import pytest

from scripts import ai_e2e_harness


@pytest.fixture(scope="session")
def harness():
    """The E2E harness entry module, ``scripts.ai_e2e_harness``.

    Session-scoped on purpose: every test file patches attributes on this one
    module, and the harness siblings import each other as ``scripts.*``, so a
    per-module fixture would hand later files a second copy whose patches the
    already-imported siblings never see.
    """
    return ai_e2e_harness


@pytest.fixture
def set_env_api_key(monkeypatch: pytest.MonkeyPatch, mock_api_key: str) -> str:
    """Set NEXTDNS_API_KEY environment variable."""
    monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
    return mock_api_key


@pytest.fixture
def mock_nextdns_base_url() -> str:
    """Provide the NextDNS base URL."""
    return "https://api.nextdns.io"


@pytest.fixture
def mock_doh_response() -> dict[str, Any]:
    """Provide a mock DoH response."""
    return {
        "Status": 0,
        "Question": [{"name": "google.com.", "type": 1}],
        "Answer": [{"name": "google.com.", "type": 1, "TTL": 300, "data": "142.250.190.46"}],
    }


@pytest.fixture
def mock_profiles_response() -> dict[str, Any]:
    """Provide a mock profiles list response."""
    return {
        "data": [
            {"id": "abc123", "name": "Home Network", "fingerprint": "fp:abc"},
            {"id": "def456", "name": "Mobile", "fingerprint": "fp:def"},
        ]
    }
