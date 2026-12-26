"""Exercise the file-backed and environment-backed configuration paths of
``nextdns_mcp.config`` against controlled inputs."""

import logging
import subprocess
import sys
from unittest.mock import ANY, Mock, patch

import pytest

from nextdns_mcp import config


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """A leaked ``NEXTDNS_API_KEY`` shadows the key file under test, so both
    sources must start absent."""
    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
    monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)


@pytest.fixture
def active_config():
    """Resolve through ``sys.modules`` so tests exercise the same module
    instance the rest of the suite holds, even if another test reloaded it."""
    import sys

    return sys.modules.get("nextdns_mcp.config", config)


@pytest.fixture
def mock_logger(monkeypatch, active_config):
    """Swap in a mock logger so error-path tests can assert on the log lines
    config emits instead of relying on real log output."""
    logger_mock = Mock(spec=logging.Logger)
    monkeypatch.setattr(active_config, "logger", logger_mock)
    return logger_mock


def test_get_api_key_from_file(monkeypatch, active_config, tmp_path):
    key_file = tmp_path / "api_key.txt"
    key_file.write_text("test-api-key-from-file\n")

    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
    monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))

    api_key = active_config.get_api_key()
    assert api_key == "test-api-key-from-file"


@pytest.mark.parametrize("content", ["", "   \n"])
def test_get_api_key_from_empty_file_is_none(monkeypatch, active_config, tmp_path, content):
    """An empty/whitespace-only key file is unset (None), like a blank env value."""
    key_file = tmp_path / "api_key.txt"
    key_file.write_text(content)

    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
    monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))

    assert active_config.get_api_key() is None


def test_get_api_key_file_not_found(monkeypatch, active_config, mock_logger):
    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
    monkeypatch.setenv("NEXTDNS_API_KEY_FILE", "/nonexistent/file")

    assert active_config.get_api_key() is None
    mock_logger.error.assert_called_once_with("API key file not found: %s", "/nonexistent/file")


def test_get_api_key_file_error(monkeypatch, active_config, mock_logger):
    """Opening the key file must degrade to unset on any I/O failure (here:
    permissions) - never crash the server or leak the file's contents."""

    def mock_open(*args, **kwargs):
        raise PermissionError("Access denied")

    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
    monkeypatch.setenv("NEXTDNS_API_KEY_FILE", "/some/file")

    with patch("builtins.open", mock_open):
        assert active_config.get_api_key() is None
        mock_logger.error.assert_called_once_with("Failed to read API key file: %s", ANY)


def test_get_api_key_file_unicode_error(monkeypatch, active_config, mock_logger):
    """Binary junk in the key file must fail the same way as any other read
    error: unset key plus one log line, never an unhandled decode crash."""

    def mock_open(*args, **kwargs):
        raise UnicodeDecodeError("utf-8", b"", 0, 1, "invalid start byte")

    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
    monkeypatch.setenv("NEXTDNS_API_KEY_FILE", "/some/file")

    with patch("builtins.open", mock_open):
        assert active_config.get_api_key() is None
        assert mock_logger.error.call_count == 1
        assert "Failed to read API key file" in mock_logger.error.call_args[0][0]


def test_parse_profile_list_empty(active_config):
    assert active_config.parse_profile_list("") is None
    assert active_config.parse_profile_list("  ") is None
    assert active_config.parse_profile_list(",") is None
    assert active_config.parse_profile_list("  ,  ,  ") is None


@pytest.mark.parametrize(
    "input_str,expected",
    [
        ("", None),
        ("  ", None),
        ("ALL", set()),
        ("all", set()),
        ("profile1", {"profile1"}),
        ("profile1,profile2", {"profile1", "profile2"}),
        ("  profile1  ,  profile2  ", {"profile1", "profile2"}),
        ("profile1,,profile2", {"profile1", "profile2"}),
        (",,,", None),
        ("profile1,profile1,profile2", {"profile1", "profile2"}),
    ],
)
def test_parse_profile_list_variants(active_config, input_str, expected):
    assert active_config.parse_profile_list(input_str) == expected


def test_get_api_key_from_env(monkeypatch, active_config):
    monkeypatch.setenv("NEXTDNS_API_KEY", "env-key")
    monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)
    assert active_config.get_api_key() == "env-key"


def test_nextdns_api_base_env_configures_the_server_base_url():
    """The base URL the harness scripts pass as NEXTDNS_API_BASE configures the server.

    Checked in a fresh interpreter with the environment in place - exactly
    what the child MCP process gets when the harness sets the variable in its
    environment. (Reloading the module in-process would rebind class
    identities and poison unrelated tests that hold module references.)
    """
    code = (
        "import os;"
        "os.environ['NEXTDNS_API_BASE'] = 'https://api.example.test/v1/';"
        "import nextdns_mcp.config as c;"
        "print(c.get_api_base())"
    )
    result = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True)
    assert result.stdout.strip() == "https://api.example.test/v1", result.stderr
