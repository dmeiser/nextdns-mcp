"""Exercises the real config validation code paths instead of mocking them, so
the environment handling that ships to users is what gets verified."""

import os
import sys
from unittest.mock import patch

import pytest


@pytest.fixture
def clean_env(monkeypatch):
    """Wipe ambient variables so a developer's shell (or an earlier test) cannot
    quietly change which config code path runs."""
    for key in list(os.environ.keys()):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch.setenv


def test_validate_configuration_raises_on_missing_api_key(clean_env):
    if "nextdns_mcp.config" in sys.modules:
        del sys.modules["nextdns_mcp.config"]

    import nextdns_mcp.config as config

    with pytest.raises(config.MissingApiKeyError):
        config.validate_configuration()


def test_log_api_key_error_calls_logger(clean_env):
    if "nextdns_mcp.config" in sys.modules:
        del sys.modules["nextdns_mcp.config"]

    import logging
    from unittest.mock import Mock

    import nextdns_mcp.config as config

    mock_logger = Mock(spec=logging.Logger)

    with patch.object(config, "logger", mock_logger):
        config._log_api_key_error()

        assert mock_logger.critical.call_count == 4
        mock_logger.critical.assert_any_call("NEXTDNS_API_KEY is required")


def test_validate_configuration_logs_access_control(clean_env):
    clean_env("NEXTDNS_API_KEY", "test-key")

    if "nextdns_mcp.config" in sys.modules:
        del sys.modules["nextdns_mcp.config"]

    import logging
    from unittest.mock import Mock

    import nextdns_mcp.config as config

    mock_logger = Mock(spec=logging.Logger)

    with patch.object(config, "logger", mock_logger):
        config.validate_configuration()

        assert mock_logger.info.call_count >= 2
