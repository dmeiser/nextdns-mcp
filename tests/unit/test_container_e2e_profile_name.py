"""Unit tests for container E2E test-profile naming (WORK-526)."""

from unittest.mock import patch

from scripts.container_e2e_phases import _profile_name


def test_profile_name_does_not_depend_on_wall_clock():
    """Two names generated in the same second must differ (no second-collision)."""
    fixed = 1797175885.0
    with (
        patch("time.time", return_value=fixed),
        patch.dict("os.environ", {"GITHUB_RUN_ID": "999", "GITHUB_RUN_ATTEMPT": "1"}, clear=False),
    ):
        names = {_profile_name("slim") for _ in range(100)}
    assert len(names) == 100


def test_profile_name_differs_across_variants():
    """Slim and alpine jobs in the same run must not share a name."""
    with patch.dict("os.environ", {"GITHUB_RUN_ID": "999", "GITHUB_RUN_ATTEMPT": "1"}, clear=False):
        assert _profile_name("slim") != _profile_name("alpine")
