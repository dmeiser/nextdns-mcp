"""Unit tests for container E2E test-profile naming (WORK-526)."""

import uuid
from unittest.mock import patch

from scripts.container_e2e_phases import _profile_name


def test_profile_name_differs_when_uuids_share_a_prefix():
    """Two UUIDs sharing their first eight hex chars must still give different names.

    Pinned clock, pinned env, and two distinct UUIDs that agree only on those
    eight characters: this is the exact shape that collided when the name kept
    only ``hex[:8]`` (32 bits). With the full UUID retained the names differ.
    """
    fixed = 1797175885.0
    first = uuid.UUID("01234567-aaaa-0000-0000-000000000000")
    second = uuid.UUID("01234567-bbbb-0000-0000-000000000000")
    env = {"GITHUB_RUN_ID": "49129796136", "GITHUB_RUN_ATTEMPT": "1"}
    with (
        patch("time.time", return_value=fixed),
        patch.dict("os.environ", env, clear=False),
        patch("scripts.container_e2e_phases.uuid.uuid4", side_effect=[first, second]),
    ):
        first_name = _profile_name("alpine")
        second_name = _profile_name("alpine")
    assert first_name != second_name


def test_profile_name_differs_across_variants():
    """Slim and alpine jobs in the same run must not share a name.

    The UUID is held constant, so the only way the names can differ is the
    variant segment; dropping it from the format fails this test.
    """
    env = {"GITHUB_RUN_ID": "999", "GITHUB_RUN_ATTEMPT": "1"}
    fixed = uuid.UUID("01234567-aaaa-0000-0000-000000000000")
    with (
        patch.dict("os.environ", env, clear=False),
        patch("scripts.container_e2e_phases.uuid.uuid4", return_value=fixed),
    ):
        assert _profile_name("slim") != _profile_name("alpine")
