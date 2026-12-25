"""Integration tests for AccessControlledClient HTTP interception."""

import copy
import json
import logging
import os
import socket
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from nextdns_mcp import clients as client_module
from nextdns_mcp import transport
from nextdns_mcp.clients import AccessControlledClient, AccessDeniedError, RawProbeTransport
from nextdns_mcp.config import configure_logging
from nextdns_mcp.resources import ServerResources
from nextdns_mcp.tools.logs import redirects as logs_redirects
from tests.unit._serving import serving


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:
    """Clean environment for each test - runs before all tests."""
    for key in list(os.environ.keys()):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key-12345")
    return monkeypatch.setenv


@pytest.fixture(autouse=True)
def owned_api_client() -> Iterator[None]:
    """Bind serving resources around an API-client owner (issue #642).

    Tests here drive ``transport._api_request`` directly, outside any server
    lifespan, so the resources are bound explicitly; the lazy client builds
    from this module's test environment.
    """
    with serving(ServerResources(api_client=client_module.ApiClientOwner())):
        yield


@pytest.fixture
def mock_super_request() -> Any:
    """Mock the parent AsyncClient.request method."""
    with patch.object(httpx.AsyncClient, "request", new_callable=AsyncMock) as mock:
        mock_response = MagicMock(spec=httpx.Response)
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": "success"}
        mock.return_value = mock_response
        yield mock


class TestAccessControlledClientReadAccess:
    """Test read access control in AccessControlledClient."""

    @pytest.mark.asyncio
    async def test_allows_read_when_permitted(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that read requests are allowed when profile is readable."""
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            response = await client.request("GET", "/profiles/abc123/settings")

        mock_super_request.assert_called_once()
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_uppercase_config_allows_lowercase_query(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Regression test for #168: uppercase NEXTDNS_READABLE_PROFILES allows lowercase query."""
        clean_env("NEXTDNS_READABLE_PROFILES", "2F4A9B")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            response = await client.request("GET", "/profiles/2f4a9b/settings")

        mock_super_request.assert_called_once()
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_denies_read_when_not_permitted(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that read requests are denied when profile is not readable."""
        clean_env("NEXTDNS_READABLE_PROFILES", "xyz999")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("GET", "/profiles/abc123/settings")

        mock_super_request.assert_not_called()
        error = exc_info.value
        assert error.code == "read_access_denied"
        assert error.profile_id == "abc123"
        assert "Read access denied for profile: abc123" in str(error)

    @pytest.mark.asyncio
    async def test_allows_list_profiles_without_check(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that /profiles without ID is allowed when reads are permitted (listProfiles)."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            response = await client.request("GET", "/profiles")

        mock_super_request.assert_called_once()
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_denies_list_profiles_when_no_readable_profiles(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Regression test: GET /profiles with readable set unset (deny-all reads) must be denied."""
        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("GET", "/profiles")

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "read_access_denied"
        assert "no profiles are readable" in str(exc_info.value)


class TestAccessControlledClientWriteAccess:
    """Test write access control in AccessControlledClient."""

    @pytest.mark.asyncio
    async def test_allows_write_when_permitted(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that write requests are allowed when profile is writable."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            response = await client.request("PATCH", "/profiles/abc123/settings", json={"name": "Test"})

        mock_super_request.assert_called_once()
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_denies_write_when_not_permitted(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that write requests are denied when profile is not writable."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "xyz999")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("POST", "/profiles/abc123/denylist", json={"id": "example.com"})

        mock_super_request.assert_not_called()
        error = exc_info.value
        assert error.code == "write_access_denied"
        assert error.profile_id == "abc123"
        assert "Write access denied for profile: abc123" in str(error)

    @pytest.mark.asyncio
    async def test_denies_all_writes_in_read_only_mode(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that all write requests are denied in read-only mode."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")
        clean_env("NEXTDNS_READ_ONLY", "true")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("DELETE", "/profiles/abc123")

        mock_super_request.assert_not_called()
        assert "read-only mode" in str(exc_info.value)
        assert exc_info.value.code == "write_access_denied"

    @pytest.mark.asyncio
    async def test_denies_write_on_a_protected_profile_by_name(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """A protected profile names itself as the reason, not the writable list.

        The profile is in NEXTDNS_WRITABLE_PROFILES and the server is not read-only, so
        the two other refusals this path can give are both wrong here: the caller has to
        be told the profile is protected, or it will retry with the same arguments.
        """
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_PROTECTED_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("POST", "/profiles/abc123/denylist", json={"id": "example.com"})

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "write_access_denied"
        assert exc_info.value.profile_id == "abc123"
        assert "profile abc123 is protected (NEXTDNS_PROTECTED_PROFILES)" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_denies_create_profile_when_no_writable_profiles(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that POST /profiles is denied when no profiles are writable (issue #132)."""
        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("POST", "/profiles", json={"name": "New Profile"})

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "write_access_denied"
        assert "no profiles are writable" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_denies_create_profile_in_read_only_mode(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Regression test for issue #132: POST /profiles under NEXTDNS_READ_ONLY=true must be denied."""
        clean_env("NEXTDNS_READ_ONLY", "true")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("POST", "/profiles", json={"name": "New Profile"})

        mock_super_request.assert_not_called()
        assert "read-only mode" in str(exc_info.value)
        assert exc_info.value.code == "write_access_denied"

    @pytest.mark.asyncio
    async def test_allows_create_profile_when_writable_set_allows(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that POST /profiles is allowed when a writable profile set is configured."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            response = await client.request("POST", "/profiles", json={"name": "New Profile"})

        mock_super_request.assert_called_once()
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_denies_create_profile_when_every_writable_profile_is_protected(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """A writable set fully covered by the denylist leaves nowhere to create.

        The decision is the ACL layer's, on the one path every write takes, so
        no generated tool has to read the environment for itself - and the
        request never goes upstream to fail there.
        """
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")
        clean_env("NEXTDNS_PROTECTED_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("POST", "/profiles", json={"name": "New Profile"})

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "invalid_argument"
        assert "no writable profile available" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_allows_create_profile_when_one_writable_profile_is_unprotected(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """One writable, unprotected profile is enough: the refusal is only for an empty field."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123,def456")
        clean_env("NEXTDNS_PROTECTED_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            response = await client.request("POST", "/profiles", json={"name": "New Profile"})

        mock_super_request.assert_called_once()
        assert response.status_code == 200


class TestAccessControlledClientStreaming:
    """Test that stream() enforces the same access control as request()."""

    @pytest.mark.asyncio
    async def test_stream_allows_read_when_permitted(self, clean_env: Callable[[str, str], None]) -> None:
        """Test that streaming is allowed when the profile is readable."""
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123")

        with patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_send:
            mock_send.return_value = httpx.Response(200, content=b"date,time\n2024-01-01,12:00:00\n")
            async with (
                AccessControlledClient(base_url="https://api.nextdns.io") as client,
                client.stream("GET", "/profiles/abc123/logs/download") as response,
            ):
                body = await response.aread()

        mock_send.assert_called_once()
        assert response.status_code == 200
        assert body == b"date,time\n2024-01-01,12:00:00\n"

    @pytest.mark.asyncio
    async def test_stream_denies_read_when_not_permitted(self, clean_env: Callable[[str, str], None]) -> None:
        """Test that streaming is denied (no network request) for unreadable profiles."""
        clean_env("NEXTDNS_READABLE_PROFILES", "xyz999")

        with patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_send:
            async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
                with pytest.raises(AccessDeniedError) as exc_info:
                    async with client.stream("GET", "/profiles/abc123/logs/download"):
                        pass

        mock_send.assert_not_called()
        assert exc_info.value.code == "read_access_denied"

    @pytest.mark.asyncio
    async def test_stream_denies_write_in_read_only_mode(self, clean_env: Callable[[str, str], None]) -> None:
        """Test that streaming a write is denied in read-only mode."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")
        clean_env("NEXTDNS_READ_ONLY", "true")

        with patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_send:
            async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
                with pytest.raises(AccessDeniedError) as exc_info:
                    async with client.stream("DELETE", "/profiles/abc123/logs"):
                        pass

        mock_send.assert_not_called()
        assert exc_info.value.code == "write_access_denied"
        assert "read-only mode" in str(exc_info.value)


class TestAccessControlledClientFailsClosed:
    """Test that the client fails closed (AccessDeniedError) on URLs that bypass the profile ACL.

    Regression tests for issue #131: traversal payloads and absolute URLs used to
    skip the access check entirely because extract_profile_id_from_url returned
    None and None was treated as 'no profile, no check'.
    """

    @pytest.mark.asyncio
    async def test_denies_path_traversal_bypassing_acl(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that traversal payloads are denied even when they point at a denied profile."""
        clean_env("NEXTDNS_READABLE_PROFILES", "allowed123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("GET", "/profiles/allowed123/../../profiles/denied456/settings")

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "access_denied"

    @pytest.mark.asyncio
    async def test_denies_absolute_url_with_profile_path(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that absolute URLs carrying a profile path are denied."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("GET", "https://evil.example/profiles/abc123/settings")

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "access_denied"

    @pytest.mark.asyncio
    async def test_denies_unclassifiable_profiles_path(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that /profiles paths without a safe profile id are denied."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("GET", "/profiles/abc.def/settings")

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "access_denied"

    @pytest.mark.asyncio
    async def test_denies_encoded_newline_profile_bypassing_protected_list(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Regression for issue #747: /profiles/abc123%0a/... escaped the protected-profile denylist.

        httpx decodes the path while parsing, so the segment is "abc123\\n". The
        pattern's ``$`` matched before that trailing newline, the ACL authorized
        the request against an id that no NEXTDNS_PROTECTED_PROFILES entry can
        equal, and the write reached upstream.
        """
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_PROTECTED_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("POST", "/profiles/abc123%0a/settings")

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "access_denied"

    @pytest.mark.asyncio
    async def test_denies_profile_path_with_a_literal_newline(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """A URL httpx cannot parse is an ACL denial, not an unhandled httpx.InvalidURL.

        Before the anchor fix such an id passed input validation, so this reached
        the access-control layer as an INTERNAL_ERROR instead of a refusal.
        """
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("GET", "/profiles/abc123\n/settings")

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "access_denied"

    @pytest.mark.asyncio
    async def test_stream_denies_profile_path_with_a_literal_newline(
        self, clean_env: Callable[[str, str], None]
    ) -> None:
        """The same unparseable URL is refused by stream(), which shares _authorize()."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")

        with patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_send:
            async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
                with pytest.raises(AccessDeniedError) as exc_info:
                    async with client.stream("GET", "/profiles/abc123\n/settings"):
                        pass

        mock_send.assert_not_called()
        assert exc_info.value.code == "access_denied"

    @pytest.mark.asyncio
    async def test_denies_relative_profile_path_when_not_readable(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that a relative profile path without a leading slash is denied when unreadable."""
        clean_env("NEXTDNS_READABLE_PROFILES", "allowed123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("GET", "profiles/denied456/settings")

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "read_access_denied"

    @pytest.mark.asyncio
    async def test_allows_relative_profile_path_when_readable(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that a relative profile path without a leading slash passes when readable."""
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            response = await client.request("GET", "profiles/abc123/settings")

        mock_super_request.assert_called_once()
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_denies_traversal_even_when_all_profiles_readable(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that traversal payloads are denied even when every profile is readable."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("GET", "/profiles/allowed123/../../profiles/denied456/settings")

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "access_denied"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "/./profiles/DEF456/settings",
            "./profiles/DEF456/settings",
            "/profiles/abc123/./settings",
            "/profiles/abc123/%2e%2e/DEF456/settings",
            "/profiles/abc123/..;/DEF456/settings",
            "/profiles/abc123/.../DEF456/settings",
        ],
        ids=["leading-dot", "relative-leading-dot", "inner-dot", "encoded-dotdot", "dotdot-semicolon", "triple-dot"],
    )
    async def test_denies_dot_segment_paths_even_when_all_profiles_readable(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None], url: str
    ) -> None:
        """Dot-segments resolve in httpx after ACL classification (issue #957).

        ``_extract_profile_id_from_path`` normalized ``/./profiles/DEF456`` to
        ``/profiles/DEF456`` and rejected the uppercase id, while
        ``_unmatchable_profile_url`` tested the unnormalized path and fell
        through to the global collection gate.
        """
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("GET", url)

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "access_denied"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "/./profiles/DEF456/settings",
            "./profiles/DEF456/settings",
        ],
        ids=["leading-dot", "relative-leading-dot"],
    )
    async def test_denies_protected_profile_write_via_dot_segment_path(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None], url: str
    ) -> None:
        """A dot-segment path to a protected profile must not reach the collection write gate."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_PROTECTED_PROFILES", "def456")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("PATCH", url, json={"name": "Changed"})

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "access_denied"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "/profiles;x/abc123/settings",
            "/profiles;x/DEF456/settings",
        ],
        ids=["lowercase-id", "uppercase-id"],
    )
    async def test_denies_non_canonical_profiles_prefix(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None], url: str
    ) -> None:
        """A path-parameter suffix on the collection root must not reach the collection gate."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ALL")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            with pytest.raises(AccessDeniedError) as exc_info:
                await client.request("GET", url)

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "access_denied"


class TestAccessControlledClientRequestLogging:
    """Regression tests for issue #139: query-string PII must not be logged at INFO."""

    @pytest.mark.asyncio
    async def test_query_string_not_logged_at_info(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        """INFO request logs must contain only method + path, never the query string."""
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123")

        sensitive_query = "search=secret-search-term&device=secret-device-id&cursor=secret-cursor-token"
        request_url = f"/profiles/abc123/logs?{sensitive_query}"

        with caplog.at_level(logging.DEBUG, logger="nextdns_mcp.clients"):
            async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
                await client.request("GET", request_url)

        info_messages = [record.message for record in caplog.records if record.levelno == logging.INFO]
        joined_info = "".join(info_messages)
        assert "secret-search-term" not in joined_info
        assert "secret-device-id" not in joined_info
        assert "secret-cursor-token" not in joined_info
        for record in caplog.records:
            if record.levelno == logging.INFO:
                assert "?" not in record.message, f"Query string leaked at INFO: {record.message}"

    @pytest.mark.asyncio
    async def test_full_url_logged_at_debug_not_info(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        """The full URL (with query) may only appear at DEBUG level."""
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123")

        sensitive_query = "search=secret-search-term&device=secret-device-id&cursor=secret-cursor-token"
        request_url = f"/profiles/abc123/logs?{sensitive_query}"

        with caplog.at_level(logging.DEBUG, logger="nextdns_mcp.clients"):
            async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
                await client.request("GET", request_url)

        info_messages = [record.message for record in caplog.records if record.levelno == logging.INFO]
        debug_messages = [record.message for record in caplog.records if record.levelno == logging.DEBUG]

        assert any("/profiles/abc123/logs" in msg and "?" not in msg for msg in info_messages)
        assert any(sensitive_query in msg for msg in debug_messages)

    @pytest.mark.asyncio
    async def test_denied_request_query_string_not_logged_at_warning(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        """Fail-closed denial WARNING must name the refusal only, never the request."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")

        sensitive_query = "search=secret-search-term&device=secret-device-id"
        request_url = f"/profiles/abc.def/logs?{sensitive_query}"

        with caplog.at_level(logging.DEBUG, logger="nextdns_mcp.clients"):
            async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
                with pytest.raises(AccessDeniedError) as exc_info:
                    await client.request("GET", request_url)

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "access_denied"
        assert str(exc_info.value) == f"Forbidden URL: {request_url}"
        warning_messages = [record.message for record in caplog.records if record.levelno == logging.WARNING]
        assert warning_messages
        assert any("could not be classified against the profile ACL" in msg for msg in warning_messages)
        for msg in warning_messages:
            assert "secret-search-term" not in msg
            assert "secret-device-id" not in msg
            assert "?" not in msg, f"Query string leaked at WARNING: {msg}"
            assert "/profiles" not in msg, f"Request path leaked at WARNING: {msg}"
            assert "method=" not in msg, f"HTTP method leaked at WARNING: {msg}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "env", "expected_code"),
        [
            ("GET", {"NEXTDNS_READABLE_PROFILES": ""}, "read_access_denied"),
            ("POST", {"NEXTDNS_READ_ONLY": "true"}, "write_access_denied"),
            ("POST", {"NEXTDNS_WRITABLE_PROFILES": ""}, "write_access_denied"),
        ],
        ids=["collection-read-deny-all", "collection-write-read-only", "collection-write-none-writable"],
    )
    async def test_collection_denial_query_string_not_logged_at_warning(
        self,
        mock_super_request: Any,
        clean_env: Callable[[str, str], None],
        caplog: pytest.LogCaptureFixture,
        method: str,
        env: dict[str, str],
        expected_code: str,
    ) -> None:
        """Collection-denial WARNINGs must name the refusal without any request metadata."""
        for key, value in env.items():
            clean_env(key, value)

        request_url = "/profiles?search=secret-search-term&device=secret-device-id"

        with caplog.at_level(logging.DEBUG, logger="nextdns_mcp.clients"):
            async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
                with pytest.raises(AccessDeniedError) as exc_info:
                    await client.request(method, request_url)

        mock_super_request.assert_not_called()
        assert exc_info.value.code == expected_code
        warning_messages = [record.message for record in caplog.records if record.levelno == logging.WARNING]
        assert warning_messages
        for msg in warning_messages:
            assert "secret-search-term" not in msg
            assert "secret-device-id" not in msg
            assert "?" not in msg, f"Query string leaked at WARNING: {msg}"
            assert "/profiles" not in msg, f"Request path leaked at WARNING: {msg}"
            assert "method=" not in msg, f"HTTP method leaked at WARNING: {msg}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raised",
        [
            AccessDeniedError("denied"),
            httpx.ConnectError("connection refused"),
            RuntimeError("boom"),
        ],
        ids=["access-denied", "http-error", "unexpected-error"],
    )
    async def test_api_request_error_query_string_not_logged(
        self,
        clean_env: Callable[[str, str], None],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        raised: Exception,
    ) -> None:
        """_api_request's warning/error wrapper must log method + path, never the query string.

        Every failure is raised - ACL denials as ``AccessDeniedError`` and other
        failures as typed ``NextDNSError`` subclasses (issue #181). Either way
        the redaction contract of the log record is what this asserts.
        """
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        monkeypatch.setattr(AccessControlledClient, "stream", MagicMock(side_effect=raised))

        from nextdns_mcp.errors import NextDNSError

        expected = AccessDeniedError if isinstance(raised, AccessDeniedError) else NextDNSError
        with (
            caplog.at_level(logging.DEBUG, logger="nextdns_mcp.transport"),
            pytest.raises(expected),
        ):
            await transport._api_request("GET", "/profiles/abc123/logs?search=secret-search-term")

        log_messages = [record.message for record in caplog.records if record.levelno >= logging.WARNING]
        assert log_messages
        for msg in log_messages:
            assert "secret-search-term" not in msg
            assert "?" not in msg, f"Query string leaked in error log: {msg}"
        assert any("/profiles/abc123/logs" in msg for msg in log_messages)

    @pytest.mark.asyncio
    async def test_denied_api_request_raises_but_payload_verbatim_and_log_redacted(
        self, clean_env: Callable[[str, str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        """The payload keeps the full URL; only the log record loses the query string."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        request_url = "/profiles/abc.def/logs?search=secret-search-term"

        with caplog.at_level(logging.DEBUG, logger="nextdns_mcp.transport"):
            with pytest.raises(AccessDeniedError) as exc_info:
                await transport._api_request("GET", request_url)
            payload = await transport.api_request_payload("GET", request_url)

        assert exc_info.value.code == "access_denied"
        assert payload["code"] == "access_denied"
        assert payload["error"] == f"Forbidden URL: {request_url}"
        warning_messages = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
        assert warning_messages
        for msg in warning_messages:
            assert "secret-search-term" not in msg
            assert "?" not in msg, f"Query string leaked at WARNING: {msg}"
        assert any("/profiles/abc.def/logs" in msg for msg in warning_messages)

    @pytest.mark.asyncio
    async def test_api_request_denial_raises_typed_error_and_payload_translates_it(
        self, clean_env: Callable[[str, str], None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One ACL denial: _api_request raises it, api_request_payload keeps the payload."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        message = "Read access denied for profile: abc123"
        denial = AccessDeniedError(message, code="read_access_denied", profile_id="abc123")
        monkeypatch.setattr(AccessControlledClient, "stream", MagicMock(side_effect=denial))

        with pytest.raises(AccessDeniedError) as exc_info:
            await transport._api_request("GET", "/profiles/abc123/logs")
        assert exc_info.value is denial
        assert exc_info.value.message == message
        assert exc_info.value.code == "read_access_denied"
        assert exc_info.value.profile_id == "abc123"

        payload = await transport.api_request_payload("GET", "/profiles/abc123/logs")
        assert payload == {
            "error": message,
            "code": "read_access_denied",
            "status_code": 403,
            "profile_id": "abc123",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [401, 429, 503], ids=["unauthorized", "rate-limited", "server-error"])
    async def test_api_request_status_error_hides_the_merged_query_string(
        self,
        clean_env: Callable[[str, str], None],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        status_code: int,
    ) -> None:
        """httpx status errors carry the merged request URL, so they must not be logged verbatim.

        The status error is surfaced as the typed exception matching the status
        (issue #181); the redaction of the log record is unchanged.
        """
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        params = {"search": "secret-search-term", "device": "secret-device-id"}
        request = httpx.Request("GET", "https://api.nextdns.io/profiles/abc123/logs", params=params)
        try:
            httpx.Response(status_code, request=request).raise_for_status()
        except httpx.HTTPStatusError as status_error:
            assert "secret-search-term" in str(status_error)
            monkeypatch.setattr(AccessControlledClient, "stream", MagicMock(side_effect=status_error))
        else:
            pytest.fail(f"{status_code} did not raise")

        from nextdns_mcp.errors import NextDNSAuthError, NextDNSRateLimitError, NextDNSServerError

        expected_error = {
            401: NextDNSAuthError,
            429: NextDNSRateLimitError,
            503: NextDNSServerError,
        }[status_code]

        with (
            caplog.at_level(logging.DEBUG, logger="nextdns_mcp.transport"),
            pytest.raises(expected_error) as raised_info,
        ):
            await transport._api_request("GET", "/profiles/abc123/logs", params=params)

        assert raised_info.value.status_code == status_code
        log_messages = [record.message for record in caplog.records if record.levelno >= logging.WARNING]
        assert log_messages
        for msg in log_messages:
            assert "secret-search-term" not in msg
            assert "secret-device-id" not in msg
            assert "?" not in msg, f"Query string leaked in error log: {msg}"
        assert any("/profiles/abc123/logs" in msg and str(status_code) in msg for msg in log_messages)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "env", "request_url"),
        [
            ("GET", {}, "https://evil.example.com/profiles?search=secret-search-term"),
            ("GET", {"NEXTDNS_READABLE_PROFILES": "zzz999"}, "/profiles/abc123/logs?search=secret-search-term"),
        ],
        ids=["destination-blocked", "profile-read-denied"],
    )
    async def test_acl_denial_paths_hide_the_query_string(
        self,
        mock_super_request: Any,
        clean_env: Callable[[str, str], None],
        caplog: pytest.LogCaptureFixture,
        method: str,
        env: dict[str, str],
        request_url: str,
    ) -> None:
        """The remaining ACL denial paths must not hand the query string to a logger."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        for key, value in env.items():
            clean_env(key, value)

        with caplog.at_level(logging.DEBUG):
            async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
                with pytest.raises(AccessDeniedError):
                    await client.request(method, request_url)

        mock_super_request.assert_not_called()
        messages = [record.message for record in caplog.records if record.levelno >= logging.WARNING]
        assert messages, "the denial must be reported at WARNING or above"
        for msg in messages:
            assert "secret-search-term" not in msg
            assert "?" not in msg, f"Query string leaked at WARNING or above: {msg}"
            assert "method=" not in msg, f"HTTP method leaked at WARNING or above: {msg}"
            assert "url=" not in msg, f"Request URL leaked at WARNING or above: {msg}"
            assert "/profiles" not in msg, f"Request path leaked at WARNING or above: {msg}"


class TestAccessControlledClientStreamLogging:
    """Regression tests for issue #249: stream() must not log query-string PII at INFO."""

    @pytest.mark.asyncio
    async def test_stream_query_string_not_logged_at_info(
        self, clean_env: Callable[[str, str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        """INFO stream logs must contain only method + path, never the query string."""
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123")

        sensitive_query = "search=secret-search-term&device=secret-device-id&cursor=secret-cursor-token"
        stream_url = f"/profiles/abc123/logs/download?{sensitive_query}"

        with (
            caplog.at_level(logging.DEBUG, logger="nextdns_mcp.clients"),
            patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_send,
        ):
            mock_send.return_value = httpx.Response(200, content=b"date,time\n")
            async with (
                AccessControlledClient(base_url="https://api.nextdns.io") as client,
                client.stream("GET", stream_url) as response,
            ):
                await response.aread()

        assert response.status_code == 200
        joined_info = "".join(record.message for record in caplog.records if record.levelno == logging.INFO)
        assert "secret-search-term" not in joined_info
        assert "secret-device-id" not in joined_info
        assert "secret-cursor-token" not in joined_info
        for record in caplog.records:
            if record.levelno == logging.INFO:
                assert "?" not in record.message, f"Query string leaked at INFO: {record.message}"

    @pytest.mark.asyncio
    async def test_stream_logs_requested_path_at_info(
        self, clean_env: Callable[[str, str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        """The streamed path is still reported at INFO, stripped of the query."""
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123")

        stream_url = "/profiles/abc123/logs/download?search=secret-search-term"

        with (
            caplog.at_level(logging.DEBUG, logger="nextdns_mcp.clients"),
            patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_send,
        ):
            mock_send.return_value = httpx.Response(200, content=b"date,time\n")
            async with (
                AccessControlledClient(base_url="https://api.nextdns.io") as client,
                client.stream("GET", stream_url) as response,
            ):
                await response.aread()

        info_messages = [record.message for record in caplog.records if record.levelno == logging.INFO]
        assert any("GET /profiles/abc123/logs/download" in msg for msg in info_messages)


class TestRefusalPathsVisibleServerSide:
    """WORK-250: every ACL refusal is visible in the server log, not only in the caller's error.

    Independent of the opt-in JSONL call log, a denial must leave a WARNING record
    on the server logger that identifies the refusal by the applicable safe
    profile id or blocked hostname, while the caller-facing typed error is
    preserved. Record metadata is limited to that identifier — no HTTP method,
    request path, or query string (WORK-250 PM-verification scope, AGENT.md).
    """

    @pytest.mark.asyncio
    async def test_read_denial_warns_naming_the_profile(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        """A per-profile read denial is a server-visible WARNING naming the profile id."""
        clean_env("NEXTDNS_READABLE_PROFILES", "xyz999")

        with caplog.at_level(logging.INFO, logger="nextdns_mcp.clients"):
            async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
                with pytest.raises(AccessDeniedError) as exc_info:
                    await client.request("GET", "/profiles/abc123/logs?search=secret-search-term")

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "read_access_denied"
        assert "Read access denied for profile: abc123" in str(exc_info.value)
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert any("Read access denied for profile: abc123" in msg for msg in warnings)
        for msg in warnings:
            assert "?" not in msg, f"Query string leaked at WARNING: {msg}"
            assert "secret-search-term" not in msg
            assert "method=" not in msg, f"HTTP method leaked at WARNING: {msg}"
            assert "url=" not in msg, f"Request URL leaked at WARNING: {msg}"
            assert "/profiles" not in msg, f"Request path leaked at WARNING: {msg}"

    @pytest.mark.asyncio
    async def test_write_denial_warns_naming_the_profile(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        """A per-profile write denial is a server-visible WARNING naming the profile id."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_READ_ONLY", "true")

        with caplog.at_level(logging.INFO, logger="nextdns_mcp.clients"):
            async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
                with pytest.raises(AccessDeniedError) as exc_info:
                    await client.request("PATCH", "/profiles/abc123/settings?dry=1", json={"name": "Test"})

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "write_access_denied"
        assert "server is in read-only mode" in str(exc_info.value)
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert any("Write operation denied: server is in read-only mode" in msg for msg in warnings)
        for msg in warnings:
            assert "?" not in msg, f"Query string leaked at WARNING: {msg}"
            assert "method=" not in msg, f"HTTP method leaked at WARNING: {msg}"
            assert "url=" not in msg, f"Request URL leaked at WARNING: {msg}"

    @pytest.mark.asyncio
    async def test_blocked_destination_warns_naming_the_host(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        """A blocked non-NextDNS destination is a server-visible WARNING naming the host only."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")

        with caplog.at_level(logging.INFO, logger="nextdns_mcp.clients"):
            async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
                with pytest.raises(AccessDeniedError) as exc_info:
                    await client.request("GET", "https://evil.example/steal?cursor=secret-cursor-token")

        mock_super_request.assert_not_called()
        assert exc_info.value.code == "access_denied"
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert any("Blocked request to non-NextDNS host: evil.example" in msg for msg in warnings)
        for msg in warnings:
            assert "?" not in msg, f"Query string leaked at WARNING: {msg}"
            assert "secret-cursor-token" not in msg
            assert "method=" not in msg, f"HTTP method leaked at WARNING: {msg}"
            assert "steal" not in msg, f"Request path leaked at WARNING: {msg}"


class TestLibraryLoggerRedaction:
    """The library loggers must not print request URLs at INFO (issue #263)."""

    @pytest.fixture
    def configured_logging(self) -> Iterator[None]:
        root = logging.getLogger()
        saved = (root.level, {name: logging.getLogger(name).level for name in ("httpx", "httpcore")})
        configure_logging()
        yield
        root.setLevel(saved[0])
        for name, level in saved[1].items():
            logging.getLogger(name).setLevel(level)

    @pytest.mark.asyncio
    async def test_client_request_query_string_never_reaches_the_log(
        self, configured_logging: None, clean_env: Callable[[str, str], None], caplog: pytest.LogCaptureFixture
    ) -> None:
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True})

        with caplog.at_level(logging.INFO):
            async with AccessControlledClient(
                base_url="https://api.nextdns.io", transport=httpx.MockTransport(handler)
            ) as client:
                response = await client.get("/profiles/abc123/logs", params={"search": "secret-search-term"})

        assert response.status_code == 200
        messages = [record.getMessage() for record in caplog.records]
        assert "HTTP Request: GET /profiles/abc123/logs" in messages
        for msg in messages:
            assert "secret-search-term" not in msg, f"Query string leaked into the log: {msg}"

    @pytest.mark.asyncio
    async def test_presigned_download_url_never_reaches_the_log(
        self, configured_logging: None, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        signed_url = (
            "https://cdn.example.com/profiles/abc123/logs.csv?X-Amz-Credential=AKIAEXAMPLE"
            "&X-Amz-Signature=deadbeef&X-Amz-Expires=1"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"date,time\n", headers={"content-type": "text/csv"})

        real_async_client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda *args, **kwargs: real_async_client(transport=httpx.MockTransport(handler)),
        )

        # The SSRF guard fails closed on resolution failure, and
        # ``cdn.example.com`` is not a resolvable name; stub the lookup to the
        # public address the URL names so the guard vets it as a real hop.
        def fake_getaddrinfo(host: str, port: Any, **kwargs: Any) -> list[Any]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

        path = str(tmp_path / "download.csv")
        with (
            caplog.at_level(logging.INFO),
            # The redirect chain resolves its unauthenticated pool from the
            # serving server's resources; this direct caller binds one.
            serving(ServerResources(redirect_client_owner=logs_redirects.RedirectClientOwner())),
        ):
            result = await logs_redirects._follow_redirects_to_tempfile(httpx.URL(signed_url), path)

        assert result["content_type"] == "text/csv"
        assert result["row_count"] == 1
        for record in caplog.records:
            msg = record.getMessage()
            assert "X-Amz-Signature" not in msg, f"Pre-signed URL leaked into the log: {msg}"
            assert "deadbeef" not in msg, f"Pre-signed URL leaked into the log: {msg}"


class TestAccessDeniedError:
    """The typed ACL denial exception raised instead of a synthetic 403 (issue #178)."""

    def test_carries_reason_code_and_profile(self):
        err = AccessDeniedError(
            "Write operation denied: server is in read-only mode", code="write_access_denied", profile_id="abc123"
        )
        assert str(err) == "Write operation denied: server is in read-only mode"
        assert err.code == "write_access_denied"
        assert err.profile_id == "abc123"

    def test_defaults(self):
        err = AccessDeniedError("denied")
        assert str(err) == "denied"
        assert err.code == "access_denied"
        assert err.profile_id == ""

    def test_is_not_an_httpx_error(self):
        assert not isinstance(AccessDeniedError("denied"), httpx.HTTPError)

    @pytest.mark.asyncio
    async def test_genuine_upstream_403_keeps_http_path(self, mock_super_request: Any, clean_env) -> None:
        """A real upstream 403 raises httpx.HTTPStatusError, not AccessDeniedError."""
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        mock_super_request.return_value = httpx.Response(
            403,
            json={"error": "upstream says no"},
            request=httpx.Request("GET", "https://api.nextdns.io/profiles/abc123/settings"),
        )

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            response = await client.request("GET", "/profiles/abc123/settings")
            with pytest.raises(httpx.HTTPStatusError):
                response.raise_for_status()

        mock_super_request.assert_called_once()


class TestAccessControlledClientMethods:
    """Test different HTTP methods."""

    @pytest.mark.asyncio
    async def test_put_is_write_operation(self, mock_super_request: Any, clean_env: Callable[[str, str], None]) -> None:
        """Test that PUT is treated as a write operation."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            response = await client.request("PUT", "/profiles/abc123/denylist", json=[])

        mock_super_request.assert_called_once()
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_patch_is_write_operation(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that PATCH is treated as a write operation."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            response = await client.request("PATCH", "/profiles/abc123/settings", json={"name": "Test"})

        mock_super_request.assert_called_once()
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_delete_is_write_operation(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Test that DELETE is treated as a write operation."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            response = await client.request("DELETE", "/profiles/abc123")

        mock_super_request.assert_called_once()
        assert response.status_code == 200


class TestAccessControlledClientBodyPassthrough:
    """Regression tests for issue #145.

    The client must NOT blindly coerce string values in JSON request bodies:
    a profile name like ``"12345"`` or a password like ``"0012"`` would be
    corrupted into numbers, and ``"true"`` into a boolean, causing upstream
    400s. Schema-aware coercion already happens in
    StripExtraFieldsMiddleware, so bodies pass through unchanged.
    """

    @pytest.mark.asyncio
    async def test_numeric_string_body_values_unchanged(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Numeric-looking strings (names, passwords) must not become numbers."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            await client.request("PATCH", "/profiles/abc123", json={"name": "12345"})
            await client.request("POST", "/profiles/abc123/denylist", json={"password": "0012"})

        assert mock_super_request.call_args_list[0].kwargs["json"] == {"name": "12345"}
        assert isinstance(mock_super_request.call_args_list[0].kwargs["json"]["name"], str)
        assert mock_super_request.call_args_list[1].kwargs["json"] == {"password": "0012"}
        assert isinstance(mock_super_request.call_args_list[1].kwargs["json"]["password"], str)

    @pytest.mark.asyncio
    async def test_boolean_string_body_values_unchanged(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """A string like ``"true"`` in a body must not become a boolean."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            await client.request("PATCH", "/profiles/abc123/settings", json={"web3": "true"})

        body = mock_super_request.call_args.kwargs["json"]
        assert body == {"web3": "true"}
        assert isinstance(body["web3"], str)

    @pytest.mark.asyncio
    async def test_native_typed_body_values_unchanged(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Properly typed values must pass through as-is."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            await client.request("PUT", "/profiles/abc123/denylist", json=[{"id": "example.com", "blocked": True}])

        body = mock_super_request.call_args.kwargs["json"]
        assert body == [{"id": "example.com", "blocked": True}]
        assert isinstance(body[0]["blocked"], bool)


class TestAccessControlledClientCallerPayloadIsolation:
    """Regression tests for issue #180.

    ``request()`` must never rewrite the payload a caller still holds. A caller
    that reuses one payload dict across requests (retry logic, wrappers, tests)
    must see the same data afterwards that it passed in, and each request must
    carry exactly that data on the wire. The client previously replaced
    ``kwargs["json"]`` in place, so the body the caller kept could drift away
    from the body that was sent; that path was removed in PR #208 (pass JSON
    request bodies without type coercion), and these tests pin the invariant
    it left behind.
    """

    @pytest.fixture
    def payload(self) -> dict[str, Any]:
        """A payload whose values a naive type coercion would corrupt."""
        return {
            "name": "12345",
            "password": "0012",
            "web3": "true",
            "denylist": [{"id": "example.com", "blocked": "true"}],
        }

    @pytest.mark.asyncio
    async def test_caller_payload_dict_not_mutated(
        self,
        mock_super_request: Any,
        clean_env: Callable[[str, str], None],
        payload: dict[str, Any],
    ) -> None:
        """The caller's own payload dict is unchanged after the request."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")
        before = copy.deepcopy(payload)

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            await client.request("PATCH", "/profiles/abc123", json=payload)

        assert payload == before
        assert mock_super_request.call_args.kwargs["json"] == before

    @pytest.mark.asyncio
    async def test_reused_payload_sends_identical_body_twice(
        self,
        mock_super_request: Any,
        clean_env: Callable[[str, str], None],
        payload: dict[str, Any],
    ) -> None:
        """Reusing one payload for a retry sends the same body both times."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")
        before = copy.deepcopy(payload)

        async with AccessControlledClient(base_url="https://api.nextdns.io") as client:
            await client.request("PATCH", "/profiles/abc123", json=payload)
            await client.request("PATCH", "/profiles/abc123", json=payload)

        first_body = mock_super_request.call_args_list[0].kwargs["json"]
        second_body = mock_super_request.call_args_list[1].kwargs["json"]
        assert first_body == before
        assert second_body == before
        assert payload == before

    @pytest.mark.asyncio
    async def test_wire_body_equals_caller_payload_over_real_send_path(
        self,
        clean_env: Callable[[str, str], None],
        payload: dict[str, Any],
    ) -> None:
        """The bytes httpx serializes onto the wire equal the caller's payload.

        Unlike the tests above this exercises the real send path (no mocked
        ``super().request``), so it proves the invariant on the actual HTTP
        body rather than on forwarded keyword arguments.
        """
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")
        before = copy.deepcopy(payload)
        wire_bodies: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            wire_bodies.append(request.content)
            return httpx.Response(200, json={"data": "success"})

        async with AccessControlledClient(
            base_url="https://api.nextdns.io",
            transport=httpx.MockTransport(handler),
        ) as client:
            await client.request("PATCH", "/profiles/abc123", json=payload)
            await client.request("PATCH", "/profiles/abc123", json=payload)

        assert len(wire_bodies) == 2
        assert [json.loads(body) for body in wire_bodies] == [before, before]
        assert payload == before


class TestRawProbeTransportSkipsTheProfileAcl:
    """The raw probe transport bypasses access control for server-level probes."""

    @pytest.mark.asyncio
    async def test_probe_request_bypasses_read_denial(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """A deny-all readable-profile config must not block a raw probe."""
        clean_env("NEXTDNS_READABLE_PROFILES", "")

        async with RawProbeTransport(base_url="https://api.nextdns.io") as raw:
            response = await raw.request("GET", "/profiles")

        mock_super_request.assert_called_once()
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_probe_request_bypasses_write_denial(
        self, mock_super_request: Any, clean_env: Callable[[str, str], None]
    ) -> None:
        """Read-only mode must not block a raw probe either."""
        clean_env("NEXTDNS_READ_ONLY", "true")

        async with RawProbeTransport(base_url="https://api.nextdns.io") as raw:
            response = await raw.request("GET", "/profiles/abc123/settings")

        mock_super_request.assert_called_once()
        assert response.status_code == 200


class TestCompositionStructure:
    """Structural invariants of the composition refactor (issue #639).

    The ACL invariant lives in one narrowing subclass no longer: the class
    that enforces the profile ACL must not be an httpx.AsyncClient subclass
    (which leaks inherited transport methods past the door) and must expose
    no general-purpose raw request method.
    """

    def test_is_not_an_httpx_async_client_subclass(self):
        assert not issubclass(AccessControlledClient, httpx.AsyncClient)

    def test_exposes_no_raw_request_doorway(self):
        assert not hasattr(AccessControlledClient, "raw_request")

    def test_raw_probe_transport_is_not_an_httpx_subclass_either(self):
        """The probe's bypass lives on its own class, off the ACL class."""
        assert not issubclass(RawProbeTransport, httpx.AsyncClient)
        assert not issubclass(RawProbeTransport, AccessControlledClient)
