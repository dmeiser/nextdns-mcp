"""Unit tests for access control configuration."""

import pytest

from nextdns_mcp.config import (
    can_read_profile,
    can_write_profile,
    get_readable_profiles,
    get_readable_profiles_set,
    get_writable_profiles,
    get_writable_profiles_set,
    is_read_only,
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Clean access control environment variables before each test."""
    monkeypatch.delenv("NEXTDNS_READABLE_PROFILES", raising=False)
    monkeypatch.delenv("NEXTDNS_WRITABLE_PROFILES", raising=False)
    monkeypatch.delenv("NEXTDNS_READ_ONLY", raising=False)


def test_readable_profiles_empty_config(monkeypatch):
    """Test with no readable profiles configured (deny all)."""
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "")

    assert get_readable_profiles() is None
    assert can_read_profile("any-profile") is False


def test_readable_profiles_all(monkeypatch):
    """Test with readable profiles set to ALL (allow all)."""
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "")

    assert get_readable_profiles() == set()
    assert can_read_profile("any-profile") is True


def test_readable_profiles_restricted(monkeypatch):
    """Test with readable profiles restriction."""
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "profile1,profile2")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "")

    readable = get_readable_profiles_set()
    assert readable == {"profile1", "profile2"}
    assert can_read_profile("profile1") is True
    assert can_read_profile("profile3") is False


def test_readable_includes_writable(monkeypatch):
    """Test that writable profiles are also readable."""
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "profile1,profile2")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "profile2,profile3")

    readable = get_readable_profiles()
    assert readable == {"profile1", "profile2"}

    readable_set = get_readable_profiles_set()
    assert readable_set == {"profile1", "profile2", "profile3"}
    assert can_read_profile("profile1") is True
    assert can_read_profile("profile2") is True
    assert can_read_profile("profile3") is True


def test_writable_all_implies_readable_all(monkeypatch):
    """Test that writable profiles set to ALL implies readable ALL."""
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "profile1")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")

    readable_set = get_readable_profiles_set()
    assert readable_set == set()
    assert can_read_profile("profile1") is True
    assert can_read_profile("any-profile") is True


def test_readable_unset_writable_set(monkeypatch):
    """Test that unset readable profiles adopt writable profiles."""
    monkeypatch.delenv("NEXTDNS_READABLE_PROFILES", raising=False)
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "profile1,profile2")

    assert get_readable_profiles() is None
    readable_set = get_readable_profiles_set()
    assert readable_set == {"profile1", "profile2"}
    assert can_read_profile("profile1") is True
    assert can_read_profile("profile3") is False


def test_readable_unset_writable_all(monkeypatch):
    """Test that unset readable profiles adopt writable ALL."""
    monkeypatch.delenv("NEXTDNS_READABLE_PROFILES", raising=False)
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")

    assert get_readable_profiles() is None
    readable_set = get_readable_profiles_set()
    assert readable_set == set()
    assert can_read_profile("any-profile") is True


def test_writable_profiles_empty_config(monkeypatch):
    """Test with no writable profiles configured (deny all)."""
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "")
    monkeypatch.delenv("NEXTDNS_READ_ONLY", raising=False)

    assert get_writable_profiles() is None
    assert can_write_profile("any-profile") is False


def test_writable_profiles_all(monkeypatch):
    """Test with writable profiles set to ALL (allow all)."""
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
    monkeypatch.delenv("NEXTDNS_READ_ONLY", raising=False)

    assert get_writable_profiles() == set()
    assert can_write_profile("any-profile") is True


def test_writable_profiles_restricted(monkeypatch):
    """Test with writable profiles restriction."""
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "profile1,profile2")
    monkeypatch.delenv("NEXTDNS_READ_ONLY", raising=False)

    writable = get_writable_profiles()
    assert writable == {"profile1", "profile2"}
    assert can_write_profile("profile1") is True
    assert can_write_profile("profile3") is False


def test_readonly_mode_blocks_all_writes(monkeypatch):
    """Test that read-only mode blocks all writes."""
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "profile1,profile2")
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "true")

    assert get_writable_profiles() is None
    assert get_writable_profiles_set() is None
    assert can_write_profile("profile1") is False
    assert can_write_profile("profile2") is False


@pytest.mark.parametrize(
    "value,expected",
    [
        ("true", True),
        ("True", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        (" true", True),
        ("true ", True),
        ("true\n", True),
        ("yes\t", True),
        ("1\n", True),
        ("yes ", True),
        ("false", False),
        ("False", False),
        ("0", False),
        ("no", False),
        ("", False),
        (None, False),
    ],
)
def test_readonly_mode_values(monkeypatch, value, expected):
    """Test different values for NEXTDNS_READ_ONLY, including padded ones.

    An ``env_file`` line or a ConfigMap entry usually arrives with a trailing
    newline or a leading space. That shape has to read the same as the bare
    token, because the padded spelling is what a deployed stack sets when it
    means to deny writes (WORK-310). ``None`` means the variable is unset.
    """
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "profile1")
    if value is None:
        monkeypatch.delenv("NEXTDNS_READ_ONLY", raising=False)
    else:
        monkeypatch.setenv("NEXTDNS_READ_ONLY", value)

    assert is_read_only() is expected

    if expected:
        assert get_writable_profiles() is None
        assert can_write_profile("profile1") is False
    else:
        assert get_writable_profiles() == {"profile1"}
        assert can_write_profile("profile1") is True


@pytest.mark.parametrize("value", ["tru", "ture", "anything-else"])
def test_readonly_unrecognized_token_raises(monkeypatch, value):
    """An unrecognized read-only token fails closed instead of enabling writes."""
    from nextdns_mcp.config import ConfigurationError, load_profile_access_control

    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_READ_ONLY", value)

    for read in (is_read_only, load_profile_access_control, get_writable_profiles):
        with pytest.raises(ConfigurationError, match="Invalid NEXTDNS_READ_ONLY"):
            read()
    with pytest.raises(ConfigurationError, match="Invalid NEXTDNS_READ_ONLY"):
        can_write_profile("abc123")


def test_readonly_post_startup_typo_does_not_enable_writes(monkeypatch):
    """Mutating NEXTDNS_READ_ONLY to a typo after startup refuses writes."""
    from nextdns_mcp.config import ConfigurationError

    monkeypatch.setenv("NEXTDNS_READ_ONLY", "true")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
    assert can_write_profile("abc123") is False

    monkeypatch.setenv("NEXTDNS_READ_ONLY", "tru")
    with pytest.raises(ConfigurationError, match="Invalid NEXTDNS_READ_ONLY"):
        can_write_profile("abc123")


class TestProtectedProfiles:
    """``NEXTDNS_PROTECTED_PROFILES`` denies writes even under ``WRITABLE=ALL``.

    A denylist entry that cannot match any profile id protects nothing, and a
    silent no-op in a *protection* list is the worst failure mode a denylist
    can have - so a malformed entry is a startup configuration error naming
    the entry and the valid shape, not an ignored string.
    """

    def test_protected_denies_writes_even_when_all_are_writable(self, monkeypatch):
        from nextdns_mcp.config import load_profile_access_control

        monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "AB12XYZ0")
        access = load_profile_access_control()
        assert access.can_write("ab12xyz0") is False
        assert access.can_write("zyuxyw") is True
        assert access.can_read("ab12xyz0") is True

    def test_a_malformed_entry_is_a_configuration_error(self, monkeypatch):
        from nextdns_mcp.config import ConfigurationError, get_protected_profiles

        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "ok1234, oops!")
        with pytest.raises(ConfigurationError) as raised:
            get_protected_profiles()
        message = str(raised.value)
        assert "oops!" in message
        assert "6 to 10 lowercase alphanumeric" in message

    def test_a_wrong_length_entry_is_a_configuration_error(self, monkeypatch):
        from nextdns_mcp.config import ConfigurationError, get_protected_profiles

        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "abcde")
        with pytest.raises(ConfigurationError):
            get_protected_profiles()

    def test_validate_configuration_refuses_a_malformed_denylist(self, monkeypatch):
        from nextdns_mcp.config import ConfigurationError, validate_configuration

        monkeypatch.setenv("NEXTDNS_API_KEY", "k")
        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "too-short-to-match")
        with pytest.raises(ConfigurationError):
            validate_configuration()

    def test_startup_names_the_profiles_the_denylist_actually_holds(self, monkeypatch, caplog):
        """The safety net says what it holds, so a typo cannot sit unprotected."""
        import logging

        from nextdns_mcp.config import _log_access_control_settings

        monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "abcdef,7febcd")
        with caplog.at_level(logging.INFO, logger="nextdns_mcp.config"):
            _log_access_control_settings()
        message = next(record.getMessage() for record in caplog.records if "Protected profiles" in record.getMessage())
        assert "abcdef" in message and "7febcd" in message
