"""Cover the profile ACL configuration surface: defaults, ALL, explicit lists,
read-only mode, and the audit logging that reports the effective policy."""

import logging
import os
from unittest.mock import Mock, patch

import pytest


@pytest.fixture
def mock_logger():
    return Mock(spec=logging.Logger)


@pytest.fixture
def patch_env(monkeypatch):
    """Start from a wiped environment so each test's ACL assertions reflect
    only the variables that test sets, not the developer's shell."""
    for key in list(os.environ.keys()):
        monkeypatch.delenv(key, raising=False)

    return monkeypatch.setenv


def test_profile_access_defaults(patch_env):
    """Unconfigured ACLs must deny everything: the default is deny-all, not
    allow-all."""
    from nextdns_mcp import config

    assert not config.can_read_profile("any-profile")
    assert not config.can_write_profile("any-profile")


def test_profile_access_all(patch_env):
    patch_env("NEXTDNS_READABLE_PROFILES", "ALL")
    patch_env("NEXTDNS_WRITABLE_PROFILES", "ALL")

    from nextdns_mcp import config

    assert config.can_read_profile("any-profile")
    assert config.can_write_profile("any-profile")


def test_readable_profiles_restricted(patch_env):
    patch_env("NEXTDNS_READABLE_PROFILES", "profile1,profile2")
    patch_env("NEXTDNS_WRITABLE_PROFILES", "profile3")

    from nextdns_mcp import config

    assert config.can_read_profile("profile1")
    assert config.can_read_profile("profile2")

    assert not config.can_read_profile("profile4")

    assert config.can_read_profile("profile3")

    readable_set = config.get_readable_profiles_set()
    assert readable_set == {"profile1", "profile2", "profile3"}


def test_writable_profiles_restricted(patch_env):
    patch_env("NEXTDNS_READABLE_PROFILES", "profile1,profile2")
    patch_env("NEXTDNS_WRITABLE_PROFILES", "profile1,profile2")

    from nextdns_mcp import config

    assert config.can_write_profile("profile1")
    assert config.can_write_profile("profile2")
    assert not config.can_write_profile("profile3")

    assert config.can_read_profile("profile1")
    assert config.can_read_profile("profile2")

    writable_set = config.get_writable_profiles_set()
    assert writable_set == {"profile1", "profile2"}


def test_readable_profiles_include_writable(patch_env):
    """Write access implies read: a profile writable-but-not-listed as readable
    must still be readable."""
    patch_env("NEXTDNS_READABLE_PROFILES", "profile1,profile2")
    patch_env("NEXTDNS_WRITABLE_PROFILES", "profile2,profile3")

    from nextdns_mcp import config

    assert config.can_read_profile("profile1")
    assert config.can_read_profile("profile2")

    assert config.can_read_profile("profile3")

    assert not config.can_write_profile("profile1")
    assert config.can_write_profile("profile2")
    assert config.can_write_profile("profile3")

    readable_set = config.get_readable_profiles_set()
    assert readable_set == {"profile1", "profile2", "profile3"}


def test_writable_all_implies_readable_all(patch_env):
    """Test that writable ALL grants read access to all profiles.

    Regression test for https://github.com/dmeiser/nextdns-mcp/issues/133:
    writable=ALL must imply read-all (write implies read), so a full-write
    admin restricted to one readable profile can still read every profile.
    """
    patch_env("NEXTDNS_READABLE_PROFILES", "p1")
    patch_env("NEXTDNS_WRITABLE_PROFILES", "ALL")

    from nextdns_mcp import config

    assert config.get_readable_profiles_set() == config.ALLOW_ALL_PROFILES

    assert config.can_read_profile("p1")
    assert config.can_read_profile("p2")
    assert config.can_read_profile("any-other-profile")


def test_all_profiles_sentinel_is_immutable():
    """The shared 'ALL' sentinel cannot be widened by any caller (PRIN-9)."""
    from nextdns_mcp import config

    assert isinstance(config.ALLOW_ALL_PROFILES, frozenset)
    with pytest.raises(AttributeError):
        config.ALLOW_ALL_PROFILES.add("profile1")  # type: ignore[attr-defined]


def test_read_only_mode_blocks_writes(patch_env):
    """Read-only mode is the kill switch: even profiles listed as writable
    must lose write access while reads keep working."""
    patch_env("NEXTDNS_READ_ONLY", "true")
    patch_env("NEXTDNS_READABLE_PROFILES", "profile1,profile2")
    patch_env("NEXTDNS_WRITABLE_PROFILES", "profile1,profile2")

    from nextdns_mcp import config

    assert config.can_read_profile("profile1")
    assert config.can_read_profile("profile2")

    assert not config.can_write_profile("profile1")
    assert not config.can_write_profile("profile2")
    assert not config.can_write_profile("profile3")

    writable_set = config.get_writable_profiles_set()
    assert writable_set is None


def test_log_access_control_all_access(mock_logger, patch_env):
    patch_env("NEXTDNS_READABLE_PROFILES", "ALL")
    patch_env("NEXTDNS_WRITABLE_PROFILES", "ALL")

    with patch("nextdns_mcp.config.logger", mock_logger):
        from nextdns_mcp import config

        config._log_access_control_settings()

    mock_logger.info.assert_any_call("All profiles are %s (no restrictions)", "readable")
    mock_logger.info.assert_any_call("All profiles are %s (no restrictions)", "writable")


def test_log_access_control_read_only(mock_logger, patch_env):
    """The read-only banner must be loud and unambiguous in operator logs."""
    patch_env("NEXTDNS_READ_ONLY", "true")
    with patch("nextdns_mcp.config.logger", mock_logger):
        from nextdns_mcp import config

        config._log_access_control_settings()

    mock_logger.info.assert_any_call("Read-only mode is ENABLED - all write operations are disabled")


def test_log_access_control_restricted(mock_logger, patch_env):
    patch_env("NEXTDNS_READABLE_PROFILES", "profile1,profile2")
    patch_env("NEXTDNS_WRITABLE_PROFILES", "profile2")

    with patch("nextdns_mcp.config.logger", mock_logger):
        from nextdns_mcp import config

        config._log_access_control_settings()

    mock_logger.info.assert_any_call("%s profiles restricted to: %s", "Readable", ["profile1", "profile2"])
    mock_logger.info.assert_any_call("%s profiles restricted to: %s", "Writable", ["profile2"])
