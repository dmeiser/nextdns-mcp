"""Integration tests for config validation - actually executes the code."""

import os
import sys
from unittest.mock import patch

import pytest


@pytest.fixture
def clean_env(monkeypatch):
    """Clean environment for each test."""
    for key in list(os.environ.keys()):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch.setenv


def test_validate_configuration_raises_on_missing_api_key(clean_env):
    """Test that validate_configuration raises MissingApiKeyError when no API key."""

    if "nextdns_mcp.config" in sys.modules:
        del sys.modules["nextdns_mcp.config"]

    import nextdns_mcp.config as config  # noqa: PLR0402

    with pytest.raises(config.MissingApiKeyError):
        config.validate_configuration()


def test_log_api_key_error_calls_logger(clean_env):
    """Test that _log_api_key_error actually logs messages."""
    if "nextdns_mcp.config" in sys.modules:
        del sys.modules["nextdns_mcp.config"]

    import logging
    from unittest.mock import Mock

    import nextdns_mcp.config as config  # noqa: PLR0402

    mock_logger = Mock(spec=logging.Logger)

    with patch.object(config, "logger", mock_logger):
        config._log_api_key_error()

        assert mock_logger.critical.call_count == 4
        mock_logger.critical.assert_any_call("NEXTDNS_API_KEY is required")


def test_validate_configuration_logs_access_control(clean_env):
    """Test that validate_configuration calls _log_access_control_settings."""
    clean_env("NEXTDNS_API_KEY", "test-key")

    if "nextdns_mcp.config" in sys.modules:
        del sys.modules["nextdns_mcp.config"]

    import logging
    from unittest.mock import Mock

    import nextdns_mcp.config as config  # noqa: PLR0402

    mock_logger = Mock(spec=logging.Logger)

    with patch.object(config, "logger", mock_logger):
        config.validate_configuration()

        assert mock_logger.info.call_count >= 2
