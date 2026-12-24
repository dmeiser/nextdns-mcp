"""Unit tests for error handling in configuration."""

import logging
from unittest.mock import Mock, call

import pytest

from nextdns_mcp import config
from nextdns_mcp.clients import create_nextdns_client
from nextdns_mcp.config import ConfigurationError, MissingApiKeyError


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Clean configuration environment variables before each test."""
    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
    monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)
    monkeypatch.delenv("NEXTDNS_READ_ONLY", raising=False)
    monkeypatch.delenv("NEXTDNS_READABLE_PROFILES", raising=False)
    monkeypatch.delenv("NEXTDNS_WRITABLE_PROFILES", raising=False)


@pytest.fixture
def active_config():
    """Get the currently loaded nextdns_mcp.config module."""
    import sys

    return sys.modules.get("nextdns_mcp.config", config)


@pytest.fixture
def mock_logger(monkeypatch, active_config):
    """Mock nextdns_mcp.config.logger for verifying log calls."""
    logger_mock = Mock(spec=logging.Logger)
    monkeypatch.setattr(active_config, "logger", logger_mock)
    return logger_mock


def test_log_api_key_error(active_config, mock_logger):
    """Test API key error logging."""
    active_config._log_api_key_error()

    calls = [
        call("NEXTDNS_API_KEY is required"),
        call("Set either:"),
        call("  - NEXTDNS_API_KEY environment variable"),
        call("  - NEXTDNS_API_KEY_FILE pointing to a Docker secret"),
    ]

    for expected_call in calls:
        msg = f"Missing expected critical log: {expected_call}"
        assert expected_call in mock_logger.critical.mock_calls, msg


def test_get_api_key_returns_value(monkeypatch, active_config):
    """Test get_api_key returns the configured key."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "some-key")
    assert active_config.get_api_key() == "some-key"


def test_log_access_control_settings_restricted(monkeypatch, active_config, mock_logger):
    """Test access control logging with both readable and writable restrictions."""
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "true")
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "profile1,profile2")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "profile2")

    active_config._log_access_control_settings()

    expected_calls = [
        call("Read-only mode is ENABLED - all write operations are disabled"),
        call("%s profiles restricted to: %s", "Readable", ["profile1", "profile2"]),
    ]

    for expected_call in expected_calls:
        assert expected_call in mock_logger.info.mock_calls, f"Missing expected info log: {expected_call}"


def test_log_access_control_settings_unrestricted(monkeypatch, active_config, mock_logger):
    """Test access control logging with no restrictions."""
    monkeypatch.delenv("NEXTDNS_READ_ONLY", raising=False)
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")

    active_config._log_access_control_settings()

    expected_calls = [
        call("All profiles are %s (no restrictions)", "readable"),
        call("All profiles are %s (no restrictions)", "writable"),
    ]

    for expected_call in expected_calls:
        assert expected_call in mock_logger.info.mock_calls, f"Missing expected info log: {expected_call}"

    assert mock_logger.info.call_count == 2


def test_log_access_control_settings_default_deny(monkeypatch, active_config, mock_logger):
    """Test access control logging with default deny-all (no profiles set)."""
    monkeypatch.delenv("NEXTDNS_READ_ONLY", raising=False)
    monkeypatch.delenv("NEXTDNS_READABLE_PROFILES", raising=False)
    monkeypatch.delenv("NEXTDNS_WRITABLE_PROFILES", raising=False)

    active_config._log_access_control_settings()

    expected_calls = [
        call("No profiles are %s (deny all by default)", "readable"),
        call("No profiles are %s (deny all by default)", "writable"),
    ]

    for expected_call in expected_calls:
        assert expected_call in mock_logger.info.mock_calls, f"Missing expected info log: {expected_call}"


def test_log_access_control_settings_writable_restricted(monkeypatch, active_config, mock_logger):
    """Test access control logging when writable profiles are restricted and read-only is disabled."""
    monkeypatch.delenv("NEXTDNS_READ_ONLY", raising=False)
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "profile1")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "profile2")

    active_config._log_access_control_settings()

    expected_calls = [
        call("%s profiles restricted to: %s", "Readable", ["profile1", "profile2"]),
        call("%s profiles restricted to: %s", "Writable", ["profile2"]),
    ]

    for expected_call in expected_calls:
        assert expected_call in mock_logger.info.mock_calls, f"Missing expected info log: {expected_call}"


def test_validate_configuration_raises_on_missing_api_key(monkeypatch, active_config, mock_logger):
    """Test validate_configuration raises when API key is missing."""
    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
    monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)

    with pytest.raises(MissingApiKeyError):
        active_config.validate_configuration()

    calls = [
        call("NEXTDNS_API_KEY is required"),
        call("Set either:"),
        call("  - NEXTDNS_API_KEY environment variable"),
        call("  - NEXTDNS_API_KEY_FILE pointing to a Docker secret"),
    ]

    for expected_call in calls:
        msg = f"Missing expected critical log: {expected_call}"
        assert expected_call in mock_logger.critical.mock_calls, msg


def test_validate_configuration_logs_settings(monkeypatch, active_config, mock_logger):
    """Test validate_configuration logs access control settings when API key exists."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "true")
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")

    active_config.validate_configuration()

    assert call("Read-only mode is ENABLED - all write operations are disabled") in mock_logger.info.mock_calls
    assert call("All profiles are %s (no restrictions)", "readable") in mock_logger.info.mock_calls

    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)

    with pytest.raises(MissingApiKeyError):
        active_config.validate_configuration()

    calls = [
        call("NEXTDNS_API_KEY is required"),
        call("Set either:"),
        call("  - NEXTDNS_API_KEY environment variable"),
        call("  - NEXTDNS_API_KEY_FILE pointing to a Docker secret"),
    ]

    for expected_call in calls:
        msg = f"Missing expected critical log: {expected_call}"
        assert expected_call in mock_logger.critical.mock_calls, msg

    assert mock_logger.critical.call_count == 4


@pytest.mark.parametrize(
    ("env_val", "expected"),
    [
        ("10", 10.0),
        ("0.5", 0.5),
        ("45.5", 45.5),
        ("  60  ", 60.0),
        ("0.001", 0.001),
        ("1e-4", 0.0001),
        ("86400", 86400.0),
    ],
)
def test_get_http_timeout_valid_values(monkeypatch, active_config, env_val, expected):
    """Test get_http_timeout returns expected float for valid inputs."""
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", env_val)
    assert active_config.get_http_timeout() == expected


def test_get_http_timeout_default_when_unset(monkeypatch, active_config):
    """Test get_http_timeout returns 30.0 when NEXTDNS_HTTP_TIMEOUT is unset."""
    monkeypatch.delenv("NEXTDNS_HTTP_TIMEOUT", raising=False)
    assert active_config.get_http_timeout() == 30.0


@pytest.mark.parametrize(
    "invalid_val",
    ["abc", "not-a-number", "10s", "True", "None"],
)
def test_get_http_timeout_invalid_raises_configuration_error(monkeypatch, active_config, invalid_val):
    """Test get_http_timeout raises ConfigurationError with actionable message on invalid strings."""
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", invalid_val)
    with pytest.raises(ConfigurationError) as exc_info:
        active_config.get_http_timeout()

    err_msg = str(exc_info.value)
    assert "NEXTDNS_HTTP_TIMEOUT" in err_msg
    assert repr(invalid_val) in err_msg
    assert "Expected a positive number of seconds." in err_msg
    assert exc_info.value.__cause__ is None
    assert isinstance(exc_info.value, ValueError)


@pytest.mark.parametrize(
    "empty_val",
    ["", "   ", "\t", "\n", " \t \n "],
)
def test_get_http_timeout_empty_raises_configuration_error(monkeypatch, active_config, empty_val):
    """Test get_http_timeout raises ConfigurationError with actionable message on empty/whitespace values."""
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", empty_val)
    with pytest.raises(ConfigurationError) as exc_info:
        active_config.get_http_timeout()

    err_msg = str(exc_info.value)
    assert "NEXTDNS_HTTP_TIMEOUT" in err_msg
    assert repr(empty_val) in err_msg
    assert "Expected a positive number of seconds." in err_msg
    assert exc_info.value.__cause__ is None


@pytest.mark.parametrize(
    "boundary_val",
    ["0", "0.0", "-0.0", "-1", "-0.001", "-30", "nan", "-nan", "inf", "-inf"],
)
def test_get_http_timeout_boundary_invalid_raises_configuration_error(monkeypatch, active_config, boundary_val):
    """Test get_http_timeout raises ConfigurationError for non-positive or non-finite boundary values."""
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", boundary_val)
    with pytest.raises(ConfigurationError) as exc_info:
        active_config.get_http_timeout()

    err_msg = str(exc_info.value)
    assert "NEXTDNS_HTTP_TIMEOUT" in err_msg
    assert repr(boundary_val) in err_msg
    assert "Expected a positive number of seconds." in err_msg
    assert exc_info.value.__cause__ is None


@pytest.mark.parametrize(
    ("env_val", "expected"),
    [("1000", 1000), ("536870912", 536870912), ("  1073741824  ", 1073741824)],
)
def test_get_download_max_bytes_valid_values(monkeypatch, active_config, env_val, expected):
    """Test get_download_max_bytes returns expected int for valid inputs."""
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", env_val)
    assert active_config.get_download_max_bytes() == expected


def test_get_download_max_bytes_default_when_unset(monkeypatch, active_config):
    """Test get_download_max_bytes returns 1 GiB when NEXTDNS_DOWNLOAD_MAX_BYTES is unset."""
    monkeypatch.delenv("NEXTDNS_DOWNLOAD_MAX_BYTES", raising=False)
    assert active_config.get_download_max_bytes() == active_config.DEFAULT_DOWNLOAD_MAX_BYTES == 1024 * 1024 * 1024


@pytest.mark.parametrize(
    "invalid_val",
    ["abc", "not-a-number", "0", "-5", "1.5", ""],
)
def test_get_download_max_bytes_invalid_raises_configuration_error(monkeypatch, active_config, invalid_val):
    """Test get_download_max_bytes raises ConfigurationError with actionable message on invalid strings."""
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", invalid_val)
    with pytest.raises(ConfigurationError) as exc_info:
        active_config.get_download_max_bytes()

    err_msg = str(exc_info.value)
    assert "NEXTDNS_DOWNLOAD_MAX_BYTES" in err_msg
    assert repr(invalid_val) in err_msg
    assert "Expected a positive integer of bytes." in err_msg
    assert exc_info.value.__cause__ is None
    assert isinstance(exc_info.value, ValueError)


@pytest.mark.parametrize(
    ("env_val", "expected"),
    [("1024", 1024), ("67108864", 67108864), ("  33554432  ", 33554432)],
)
def test_get_request_max_bytes_valid_values(monkeypatch, active_config, env_val, expected):
    """Test get_request_max_bytes returns expected int for valid inputs."""
    monkeypatch.setenv("NEXTDNS_REQUEST_MAX_BYTES", env_val)
    assert active_config.get_request_max_bytes() == expected


def test_get_request_max_bytes_default_when_unset(monkeypatch, active_config):
    """Test get_request_max_bytes returns 32 MiB when NEXTDNS_REQUEST_MAX_BYTES is unset."""
    monkeypatch.delenv("NEXTDNS_REQUEST_MAX_BYTES", raising=False)
    assert active_config.get_request_max_bytes() == active_config.DEFAULT_REQUEST_MAX_BYTES == 32 * 1024 * 1024


@pytest.mark.parametrize(
    "invalid_val",
    ["abc", "not-a-number", "0", "-5", "1.5", ""],
)
def test_get_request_max_bytes_invalid_raises_configuration_error(monkeypatch, active_config, invalid_val):
    """Test get_request_max_bytes raises ConfigurationError with actionable message on invalid strings."""
    monkeypatch.setenv("NEXTDNS_REQUEST_MAX_BYTES", invalid_val)
    with pytest.raises(ConfigurationError) as exc_info:
        active_config.get_request_max_bytes()

    err_msg = str(exc_info.value)
    assert "NEXTDNS_REQUEST_MAX_BYTES" in err_msg
    assert repr(invalid_val) in err_msg
    assert "Expected a positive integer of bytes." in err_msg
    assert exc_info.value.__cause__ is None
    assert isinstance(exc_info.value, ValueError)


def test_validate_configuration_raises_on_non_https_api_base(monkeypatch, active_config):
    """Test validate_configuration raises when NEXTDNS_API_BASE is not https."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_API_BASE", "http://api.nextdns.io")

    with pytest.raises(ConfigurationError) as exc_info:
        active_config.validate_configuration()

    assert "NEXTDNS_API_BASE" in str(exc_info.value)


def test_validate_configuration_raises_on_invalid_download_max_bytes(monkeypatch, active_config):
    """Test validate_configuration raises ConfigurationError when the download cap is invalid."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "invalid-cap")

    with pytest.raises(ConfigurationError) as exc_info:
        active_config.validate_configuration()

    assert "NEXTDNS_DOWNLOAD_MAX_BYTES" in str(exc_info.value)
    assert "'invalid-cap'" in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_validate_configuration_raises_on_invalid_timeout(monkeypatch, active_config):
    """Test validate_configuration raises ConfigurationError when timeout is invalid."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "invalid-timeout")

    with pytest.raises(ConfigurationError) as exc_info:
        active_config.validate_configuration()

    assert "NEXTDNS_HTTP_TIMEOUT" in str(exc_info.value)
    assert "'invalid-timeout'" in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_validate_configuration_raises_on_empty_timeout(monkeypatch, active_config):
    """Test validate_configuration raises ConfigurationError when timeout is empty."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "")

    with pytest.raises(ConfigurationError) as exc_info:
        active_config.validate_configuration()

    assert "NEXTDNS_HTTP_TIMEOUT" in str(exc_info.value)
    assert "''" in str(exc_info.value)


def test_validate_configuration_raises_on_boundary_zero_timeout(monkeypatch, active_config):
    """Test validate_configuration raises ConfigurationError when timeout is zero."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "0")

    with pytest.raises(ConfigurationError) as exc_info:
        active_config.validate_configuration()

    assert "NEXTDNS_HTTP_TIMEOUT" in str(exc_info.value)
    assert "'0'" in str(exc_info.value)


def test_validate_configuration_raises_on_boundary_zero_download_max_bytes(monkeypatch, active_config):
    """A non-positive download cap refuses startup too, like a zero timeout."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "0")

    with pytest.raises(ConfigurationError) as exc_info:
        active_config.validate_configuration()

    assert "NEXTDNS_DOWNLOAD_MAX_BYTES" in str(exc_info.value)
    assert "'0'" in str(exc_info.value)
    assert exc_info.value.__cause__ is None


@pytest.mark.parametrize("invalid_val", ["abc", "0", "-5"])
def test_validate_configuration_raises_on_invalid_request_max_bytes(monkeypatch, active_config, invalid_val):
    """Startup validation refuses an invalid NEXTDNS_REQUEST_MAX_BYTES."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_REQUEST_MAX_BYTES", invalid_val)

    with pytest.raises(ConfigurationError) as exc_info:
        active_config.validate_configuration()

    assert "NEXTDNS_REQUEST_MAX_BYTES" in str(exc_info.value)
    assert repr(invalid_val) in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_validate_configuration_accepts_default_request_max_bytes(monkeypatch, active_config):
    """An unset NEXTDNS_REQUEST_MAX_BYTES uses the 32 MiB default at startup."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.delenv("NEXTDNS_REQUEST_MAX_BYTES", raising=False)

    active_config.validate_configuration()


def test_missing_api_key_is_catchable_as_configuration_error(active_config):
    """Regression test for #288: one ConfigurationError except covers both call sites.

    A missing NEXTDNS_API_KEY has a single remediation message but is raised
    twice: by validate_configuration() at startup and by
    create_nextdns_client() on first use. Callers catching the documented
    ConfigurationError contract must catch both.
    """
    with pytest.raises(ConfigurationError):
        active_config.validate_configuration()

    with pytest.raises(ConfigurationError):
        create_nextdns_client()


def test_validate_configuration_raises_on_invalid_read_only(monkeypatch, active_config):
    """Test validate_configuration raises ConfigurationError on bad NEXTDNS_READ_ONLY."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "ture")

    with pytest.raises(ConfigurationError) as exc_info:
        active_config.validate_configuration()

    assert "NEXTDNS_READ_ONLY" in str(exc_info.value)
    assert "'ture'" in str(exc_info.value)


def test_validate_configuration_raises_on_invalid_generative_ui(monkeypatch, active_config):
    """Test validate_configuration raises ConfigurationError on bad NEXTDNS_GENERATIVE_UI."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "enabled")

    with pytest.raises(ConfigurationError) as exc_info:
        active_config.validate_configuration()

    assert "NEXTDNS_GENERATIVE_UI" in str(exc_info.value)
    assert "'enabled'" in str(exc_info.value)


def test_validate_configuration_raises_on_invalid_download_escape_formulas(monkeypatch, active_config):
    """The spreadsheet-safe export flag fails startup on a token it cannot parse."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS", "enabled")

    with pytest.raises(ConfigurationError) as exc_info:
        active_config.validate_configuration()

    assert "NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS" in str(exc_info.value)
    assert "'enabled'" in str(exc_info.value)


def test_is_download_escape_formulas_enabled_defaults_off_and_reads_the_tokens(monkeypatch, active_config):
    """Off unless opted in, and the same boolean tokens as the read-only flag."""
    monkeypatch.delenv("NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS", raising=False)
    assert active_config.is_download_escape_formulas_enabled() is False
    for token in ("true", "1", "on", "yes"):
        monkeypatch.setenv("NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS", token)
        assert active_config.is_download_escape_formulas_enabled() is True
