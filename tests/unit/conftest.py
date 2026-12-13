"""Shared fixtures for the unit-test suite."""

import pytest

from scripts import ai_e2e_harness


@pytest.fixture(scope="session")
def h():
    """The E2E harness entry module, ``scripts.ai_e2e_harness``.

    Session-scoped on purpose: every test file patches attributes on this one
    module, and the harness siblings import each other as ``scripts.*``, so a
    per-module fixture would hand later files a second copy whose patches the
    already-imported siblings never see.
    """
    return ai_e2e_harness
