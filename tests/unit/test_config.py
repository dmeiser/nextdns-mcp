"""Unit tests for configuration and API key loading."""

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest


class TestGetApiKey:
    """Test the get_api_key() function."""

    def test_get_api_key_from_env_var(self, monkeypatch, mock_api_key):
        """Test loading API key from environment variable."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)

        from nextdns_mcp.config import get_api_key

        result = get_api_key()
        assert result == mock_api_key

    def test_get_api_key_from_file(self, monkeypatch, temp_api_key_file, mock_api_key):
        """Test loading API key from Docker secret file."""
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(temp_api_key_file))

        from nextdns_mcp.config import get_api_key

        result = get_api_key()
        assert result == mock_api_key

    def test_get_api_key_env_var_takes_precedence(self, monkeypatch, temp_api_key_file):
        """Test that environment variable takes precedence over file."""
        env_key = "env_api_key"
        monkeypatch.setenv("NEXTDNS_API_KEY", env_key)
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(temp_api_key_file))

        from nextdns_mcp.config import get_api_key

        result = get_api_key()
        assert result == env_key

    def test_get_api_key_whitespace_env_falls_back_to_file(self, monkeypatch, temp_api_key_file, mock_api_key):
        """A whitespace-only environment key is not a configured key."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "   ")
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(temp_api_key_file))

        from nextdns_mcp.config import get_api_key

        assert get_api_key() == mock_api_key

    def test_get_api_key_padded_env_key_takes_precedence(self, monkeypatch, temp_api_key_file):
        """A padded nonblank environment key is stripped and still wins over the file."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "  env_api_key  ")
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(temp_api_key_file))

        from nextdns_mcp.config import get_api_key

        assert get_api_key() == "env_api_key"

    def test_get_api_key_file_not_found(self, monkeypatch, caplog):
        """Test handling of missing API key file."""
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", "/nonexistent/file.txt")

        from nextdns_mcp.config import get_api_key

        result = get_api_key()
        assert result is None

        assert "API key file not found" in caplog.text

    def test_get_api_key_file_read_error(self, monkeypatch, caplog):
        """Test handling of file read errors."""
        with tempfile.TemporaryDirectory() as tmpdir:
            monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
            monkeypatch.setenv("NEXTDNS_API_KEY_FILE", tmpdir)

            from nextdns_mcp.config import get_api_key

            result = get_api_key()
            assert result is None

            assert "Failed to read API key file" in caplog.text

    def test_get_api_key_none_when_not_set(self, monkeypatch):
        """Test that None is returned when no API key is configured."""
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)

        from nextdns_mcp.config import get_api_key

        result = get_api_key()
        assert result is None

    def test_get_api_key_strips_whitespace(self, monkeypatch):
        """Test that API key from file has whitespace stripped."""
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
            f.write("  test_key_with_spaces  \n")
            temp_path = f.name

        try:
            monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
            monkeypatch.setenv("NEXTDNS_API_KEY_FILE", temp_path)

            from nextdns_mcp.config import get_api_key

            result = get_api_key()
            assert result == "test_key_with_spaces"
        finally:
            Path(temp_path).unlink(missing_ok=True)


class TestEnvironmentConfiguration:
    """Test environment variable configuration."""

    def test_default_timeout_value(self, monkeypatch):
        """Test default timeout is 30 seconds."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "dummy_key")
        monkeypatch.delenv("NEXTDNS_HTTP_TIMEOUT", raising=False)

        import sys

        if "nextdns_mcp.config" in sys.modules:
            del sys.modules["nextdns_mcp.config"]

        from nextdns_mcp import config

        assert config.get_http_timeout() == 30.0

    def test_custom_timeout_value(self, monkeypatch):
        """Test custom timeout can be set."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "dummy_key")
        monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "60")

        with patch.dict("os.environ", {"NEXTDNS_API_KEY": "dummy_key", "NEXTDNS_HTTP_TIMEOUT": "60"}, clear=True):
            import importlib
            import sys

            if "nextdns_mcp.config" in sys.modules:
                del sys.modules["nextdns_mcp.config"]

            import nextdns_mcp.config

            importlib.reload(nextdns_mcp.config)
            assert nextdns_mcp.config.get_http_timeout() == 60.0

    def test_base_url_is_correct(self, monkeypatch, mock_api_key):
        """Test that the base URL defaults to the production API."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        monkeypatch.delenv("NEXTDNS_API_BASE", raising=False)

        from nextdns_mcp import config

        assert config.get_api_base() == "https://api.nextdns.io"

    def test_base_url_override_normalizes_trailing_slash(self, monkeypatch, mock_api_key):
        """NEXTDNS_API_BASE overrides the default and is normalized."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        monkeypatch.setenv("NEXTDNS_API_BASE", "https://api.example.test/v1/")

        from nextdns_mcp import config

        assert config.get_api_base() == "https://api.example.test/v1"


class TestGenerativeUIConfig:
    """Test is_generative_ui_enabled() function."""

    def test_default_is_disabled(self, monkeypatch):
        monkeypatch.delenv("NEXTDNS_GENERATIVE_UI", raising=False)
        from nextdns_mcp.config import is_generative_ui_enabled

        assert is_generative_ui_enabled() is False

    def test_disabled_values(self, monkeypatch):
        from nextdns_mcp.config import is_generative_ui_enabled

        for val in ("false", "0", "off", "no", "FALSE", "Off"):
            monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", val)
            assert is_generative_ui_enabled() is False

    def test_enabled_values(self, monkeypatch):
        from nextdns_mcp.config import is_generative_ui_enabled

        for val in ("true", "1", "on", "yes", "ON"):
            monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", val)
            assert is_generative_ui_enabled() is True

    def test_unrecognized_token_raises(self, monkeypatch):
        from nextdns_mcp.config import ConfigurationError, is_generative_ui_enabled

        for val in ("tru", "ture", "anything-else"):
            monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", val)
            with pytest.raises(ConfigurationError, match="Invalid NEXTDNS_GENERATIVE_UI"):
                is_generative_ui_enabled()

    def test_post_startup_typo_raises_on_env_and_snapshot(self, monkeypatch):
        from nextdns_mcp.config import ConfigurationError, ServerConfig, is_generative_ui_enabled

        monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "on")
        assert is_generative_ui_enabled() is True
        assert ServerConfig.from_env().generative_ui_enabled is True

        monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "ture")
        with pytest.raises(ConfigurationError, match="Invalid NEXTDNS_GENERATIVE_UI"):
            is_generative_ui_enabled()
        with pytest.raises(ConfigurationError, match="Invalid NEXTDNS_GENERATIVE_UI"):
            _ = ServerConfig.from_env().generative_ui_enabled
