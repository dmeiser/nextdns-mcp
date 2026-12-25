"""Behavioral tests that feed the conftest fixtures into application code.

These replace fixture-introspection asserts (path exists, value is not None)
with assertions on observable behavior: each fixture drives a real code path -
config key loading, profile access gates, DoH response parsing - so a
regression in that behavior fails the test instead of the suite merely
confirming a fixture returned a value.
"""

from pathlib import Path
from typing import Any

import httpx
import pytest

from nextdns_mcp import config
from nextdns_mcp.resources import ServerResources
from nextdns_mcp.tools import doh as doh_module
from tests.unit._serving import serving


def _allow_all_access() -> config.ProfileAccessControl:
    """An open read/write snapshot, matching the suite's default gate."""
    return config.ProfileAccessControl(read_only=False, readable=frozenset(), writable=frozenset())


def test_api_key_file_fixture_loads_through_config(monkeypatch: pytest.MonkeyPatch, temp_api_key_file: Path) -> None:
    """The temp key file must be readable via the Docker-secret env path."""
    monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(temp_api_key_file))
    assert config.get_api_key() == "test_api_key_12345"

    monkeypatch.setenv("NEXTDNS_API_KEY_FILE", f"{temp_api_key_file}.missing")
    assert config.get_api_key() is None


def test_env_api_key_fixture_and_profiles_drive_access_gate(
    set_env_api_key: str, mock_profile_id: str, mock_profiles_response: dict[str, Any]
) -> None:
    """set_env_api_key must reach the config layer, and the profile ids from
    mock_profiles_response must be honored by the read gate."""
    assert config.get_api_key() == "test_api_key_12345"

    listed_ids = {p["id"] for p in mock_profiles_response["data"]}
    assert mock_profile_id in listed_ids

    allow_one = config.ProfileAccessControl(read_only=False, readable=frozenset({mock_profile_id}), writable=None)
    assert allow_one.can_read(mock_profile_id) is True
    other_id = next(pid for pid in listed_ids if pid != mock_profile_id)
    assert allow_one.can_read(other_id) is False


async def test_doh_response_fixture_drives_lookup(
    mock_profile_id: str, mock_doh_response: dict[str, Any], mock_nextdns_base_url: str
) -> None:
    """A fixture DoH answer must survive doh_lookup's parsing and metadata
    mapping - these assertions fail if the status-code mapping or the answer
    shape regress."""
    sent_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_requests.append(request)
        return httpx.Response(200, json=mock_doh_response)

    transport = httpx.MockTransport(handler)
    doh_url = f"{mock_nextdns_base_url}/{mock_profile_id}/dns-query"
    async with httpx.AsyncClient(transport=transport) as client:
        with serving(ServerResources(doh_client_owner=doh_module.DohClientOwner(client=client))):
            result = await doh_module.doh_lookup(doh_url, "google.com", "A", mock_profile_id, _allow_all_access())

    assert result["data"] == mock_doh_response
    metadata = result["_metadata"]
    assert metadata["profile_id"] == mock_profile_id
    assert metadata["query_domain"] == "google.com"
    assert metadata["query_type"] == "A"
    assert metadata["status_description"] == "NOERROR - Success"
    assert metadata["doh_endpoint"] == f"{doh_url}?name=google.com&type=A"

    (sent,) = sent_requests
    assert str(sent.url.copy_with(query=None)) == doh_url
    assert dict(sent.url.params) == {"name": "google.com", "type": "A"}
    assert sent.headers["accept"] == "application/dns-json"
