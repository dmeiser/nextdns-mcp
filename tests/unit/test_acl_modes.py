"""Dynamic vs frozen ACL modes and embedded multi-server isolation (ADR 0004 §4, ADR 0010 §4)."""

from collections.abc import Generator
from contextlib import contextmanager
from types import MappingProxyType
from typing import Any, ClassVar, cast

import httpx
import pytest
from fastmcp import Client
from fastmcp.server.dependencies import fastmcp_request_ctx

from nextdns_mcp.apps.generative.provider import PrefabGenerativeUI
from nextdns_mcp.apps.generative.validator import MAX_CODE_BYTES
from nextdns_mcp.clients import AccessControlledClient
from nextdns_mcp.config import ServerConfig
from nextdns_mcp.errors import ConfigurationError, ErrorCode
from nextdns_mcp.profile_access import parse_profile_access_control
from nextdns_mcp.resources import RESOURCES_LIFESPAN_KEY, ServerResources, server_resources
from nextdns_mcp.server import build_mcp_server
from nextdns_mcp.spec.loader import spec_routes
from nextdns_mcp.spec.tools import SpecApiTool
from nextdns_mcp.tools import doh as doh_module

BASE_ACL = {
    "NEXTDNS_READ_ONLY": "false",
    "NEXTDNS_READABLE_PROFILES": "ALL",
    "NEXTDNS_WRITABLE_PROFILES": "ALL",
    "NEXTDNS_PROTECTED_PROFILES": "",
}


@contextmanager
def _request_channel(resources: ServerResources) -> Generator[Any]:
    class _Bound:
        lifespan_context: ClassVar[dict[str, Any]] = {RESOURCES_LIFESPAN_KEY: resources}

    token = fastmcp_request_ctx.set(_Bound())  # type: ignore[arg-type]
    try:
        yield
    finally:
        fastmcp_request_ctx.reset(token)


@pytest.fixture
def mock_api_http(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    calls: list[httpx.Request] = []
    real_async_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        profile_id = request.url.path.split("/")[2] if "/profiles/" in request.url.path else ""
        return httpx.Response(200, json={"data": {"id": profile_id}})

    def make_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    return {"calls": calls}


async def test_two_embedded_servers_never_cross_contaminate_acls_or_clients(
    mock_api_http: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "false")
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")

    mapping_a = {
        **BASE_ACL,
        "NEXTDNS_API_KEY": "key-server-a",
        "NEXTDNS_READABLE_PROFILES": "aaa111",
        "NEXTDNS_WRITABLE_PROFILES": "aaa111",
        "NEXTDNS_TOOL_SEARCH": "off",
    }
    mapping_b = {
        **BASE_ACL,
        "NEXTDNS_API_KEY": "key-server-b",
        "NEXTDNS_READ_ONLY": "true",
        "NEXTDNS_READABLE_PROFILES": "bbb222",
        "NEXTDNS_WRITABLE_PROFILES": "bbb222",
        "NEXTDNS_TOOL_SEARCH": "off",
    }
    server_a = build_mcp_server(ServerConfig(mapping_a))
    server_b = build_mcp_server(ServerConfig(mapping_b))
    res_a = server_resources(server_a)
    res_b = server_resources(server_b)
    assert res_a.config.dynamic_acl is False and res_b.config.dynamic_acl is False
    assert res_a.api_client is not res_b.api_client

    async with Client(server_a) as client_a, Client(server_b) as client_b:
        a_read = await client_a.call_tool("getProfile", {"profile_id": "aaa111"}, raise_on_error=False)
        assert not a_read.is_error, a_read.structured_content

        a_cross = await client_a.call_tool("getProfile", {"profile_id": "bbb222"}, raise_on_error=False)
        assert a_cross.is_error and a_cross.structured_content["code"] == ErrorCode.READ_ACCESS_DENIED

        b_read = await client_b.call_tool("getProfile", {"profile_id": "bbb222"}, raise_on_error=False)
        assert not b_read.is_error, b_read.structured_content

        b_cross = await client_b.call_tool("getProfile", {"profile_id": "aaa111"}, raise_on_error=False)
        assert b_cross.is_error and b_cross.structured_content["code"] == ErrorCode.READ_ACCESS_DENIED

        b_write = await client_b.call_tool(
            "addToDenylist", {"profile_id": "bbb222", "id": "example.com"}, raise_on_error=False
        )
        assert b_write.is_error and b_write.structured_content["code"] == ErrorCode.WRITE_ACCESS_DENIED

        a_write = await client_a.call_tool(
            "addToDenylist", {"profile_id": "aaa111", "id": "example.com"}, raise_on_error=False
        )
        assert not a_write.is_error, a_write.structured_content

        # Process environment ACL flips must not alter either embedded server's frozen ACL.
        monkeypatch.setenv("NEXTDNS_READ_ONLY", "false")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "bbb222")
        b_cross_again = await client_b.call_tool("getProfile", {"profile_id": "aaa111"}, raise_on_error=False)
        assert b_cross_again.is_error and b_cross_again.structured_content["code"] == ErrorCode.READ_ACCESS_DENIED
        b_write_again = await client_b.call_tool(
            "addToDenylist", {"profile_id": "bbb222", "id": "example.com"}, raise_on_error=False
        )
        assert b_write_again.is_error and b_write_again.structured_content["code"] == ErrorCode.WRITE_ACCESS_DENIED

        calls: list[httpx.Request] = mock_api_http["calls"]
        key_by_profile = {
            (req.url.path.split("/")[2], req.headers.get("x-api-key"))
            for req in calls
            if req.url.path.startswith("/profiles/") and len(req.url.path.split("/")) > 2
        }
        assert ("aaa111", "key-server-a") in key_by_profile
        assert ("bbb222", "key-server-b") in key_by_profile
        assert ("aaa111", "key-server-b") not in key_by_profile
        assert ("bbb222", "key-server-a") not in key_by_profile

    assert res_a.api_client._client is None or res_a.api_client._client.is_closed
    assert res_b.api_client._client is None or res_b.api_client._client.is_closed


async def test_from_env_server_reloads_acl_env_changes_on_next_request(
    mock_api_http: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEXTDNS_API_KEY", "key-dynamic")
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "false")
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "abc123")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "abc123")
    monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")

    config = ServerConfig.from_env()
    assert config.dynamic_acl is True
    server = build_mcp_server(config)

    async with Client(server) as client:
        first = await client.call_tool("getProfile", {"profile_id": "abc123"}, raise_on_error=False)
        assert not first.is_error, first.structured_content

        monkeypatch.setenv("NEXTDNS_READ_ONLY", "true")
        denied_write = await client.call_tool(
            "addToDenylist", {"profile_id": "abc123", "id": "example.com"}, raise_on_error=False
        )
        assert denied_write.is_error and denied_write.structured_content["code"] == ErrorCode.WRITE_ACCESS_DENIED

        monkeypatch.setenv("NEXTDNS_READ_ONLY", "false")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "other1")
        monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "other1")
        denied_read = await client.call_tool("getProfile", {"profile_id": "abc123"}, raise_on_error=False)
        assert denied_read.is_error and denied_read.structured_content["code"] == ErrorCode.READ_ACCESS_DENIED

        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        allowed_again = await client.call_tool("getProfile", {"profile_id": "other1"}, raise_on_error=False)
        assert not allowed_again.is_error, allowed_again.structured_content


def test_server_config_defensive_copy_and_acl_parser_cache() -> None:
    mapping = {**BASE_ACL, "NEXTDNS_READABLE_PROFILES": "abc123", "NEXTDNS_WRITABLE_PROFILES": "abc123"}
    config = ServerConfig(mapping)
    assert isinstance(config._environ, MappingProxyType)
    mapping["NEXTDNS_READABLE_PROFILES"] = "zzz999"
    assert config.resolve_access_control().can_read("abc123") is True
    assert config.resolve_access_control().can_read("zzz999") is False
    with pytest.raises(TypeError):
        config._environ["NEXTDNS_READ_ONLY"] = "true"  # type: ignore[index]

    frozen = config.resolve_access_control()
    assert config.resolve_access_control() is frozen

    cached_one = parse_profile_access_control("false", "abc123", "abc123", "")
    cached_two = parse_profile_access_control("false", "abc123", "abc123", "")
    assert cached_one is cached_two
    assert parse_profile_access_control("true", "abc123", "abc123", "") is not cached_one

    with pytest.raises(ConfigurationError, match="Invalid NEXTDNS_READ_ONLY"):
        parse_profile_access_control("not-a-bool", "", "", "")


def test_frozen_acl_never_touches_process_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    config = ServerConfig({**BASE_ACL, "NEXTDNS_READABLE_PROFILES": "abc123"})
    calls = 0
    import nextdns_mcp.profile_access as pa

    real = pa.parse_profile_access_control

    def spy(*args: str) -> Any:
        nonlocal calls
        calls += 1
        return real(*args)

    monkeypatch.setattr(pa, "parse_profile_access_control", spy)
    for _ in range(5):
        assert config.resolve_access_control().can_read("abc123") is True
    assert calls == 0


class _FakeDohStreamCM:
    async def __aenter__(self) -> httpx.Response:
        return httpx.Response(
            200,
            json={"Status": 0, "Answer": []},
            request=httpx.Request("GET", "https://dns.nextdns.io/dns-query"),
        )

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeDohHttpClient:
    def stream(self, *args: Any, **kwargs: Any) -> _FakeDohStreamCM:
        return _FakeDohStreamCM()

    async def aclose(self) -> None:
        return None


async def test_doh_lookup_uses_serving_server_acl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setattr(doh_module.DohClientOwner, "get", lambda self: _FakeDohHttpClient())

    embedded = ServerConfig({**BASE_ACL, "NEXTDNS_READABLE_PROFILES": "onlya1", "NEXTDNS_WRITABLE_PROFILES": "onlya1"})
    # The DoH client is owned on the serving resources now (the test's patch
    # of ``DohClientOwner.get`` supplies the fake); the ACL snapshot rides
    # along on the same binding.
    resources = ServerResources(config=embedded, doh_client_owner=doh_module.DohClientOwner())
    try:
        with _request_channel(resources):
            allowed = await doh_module.dohLookup("example.com", "onlya1", "A")
            assert "data" in allowed, allowed
            denied = await doh_module.dohLookup("example.com", "otherb", "A")
            assert denied["code"] == ErrorCode.READ_ACCESS_DENIED
    finally:
        await resources.aclose()

    # Outside any served request the DoH gate falls back to process ACL env.
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "envpro")
    with _request_channel(ServerResources(doh_client_owner=doh_module.DohClientOwner())):
        env_allowed = await doh_module.dohLookup("example.com", "envpro", "A")
        assert "data" in env_allowed
        env_denied = await doh_module.dohLookup("example.com", "onlya1", "A")
        assert env_denied["code"] == ErrorCode.READ_ACCESS_DENIED


async def test_generate_ui_uses_serving_server_read_only_acl(monkeypatch: pytest.MonkeyPatch) -> None:
    read_only_config = ServerConfig({**BASE_ACL, "NEXTDNS_READ_ONLY": "true"})
    resources = ServerResources(config=read_only_config)
    try:
        with _request_channel(resources):
            monkeypatch.setenv("NEXTDNS_READ_ONLY", "off")
            tool = cast(Any, PrefabGenerativeUI()._tools[0])
            refusal = await tool.fn(code="app = PrefabApp(view=Label(text='hi'))")
            assert refusal.is_error is True
            assert (refusal.structured_content or {})["code"] == ErrorCode.WRITE_ACCESS_DENIED

        # Writable frozen ACL passes the read-only gate and reaches argument validation.
        writable_resources = ServerResources(config=ServerConfig({**BASE_ACL, "NEXTDNS_READ_ONLY": "off"}))
        try:
            with _request_channel(writable_resources):
                tool = cast(Any, PrefabGenerativeUI()._tools[0])
                oversized = "a" * (MAX_CODE_BYTES + 1)
                bad_args = await tool.fn(code=oversized)
            assert bad_args.is_error is True
            assert (bad_args.structured_content or {})["code"] == ErrorCode.INVALID_ARGUMENT
        finally:
            await writable_resources.aclose()
    finally:
        await resources.aclose()


async def test_spec_tool_request_byte_cap_uses_serving_server_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXTDNS_REQUEST_MAX_BYTES", "100000")
    capped_config = ServerConfig({**BASE_ACL, "NEXTDNS_REQUEST_MAX_BYTES": "128", "NEXTDNS_API_KEY": "k"})
    resources = ServerResources(config=capped_config)
    route = next(r for r in spec_routes() if r.operation_id == "addToDenylist")
    tool = SpecApiTool(route)
    try:
        with _request_channel(resources):
            refusal = await tool.run({"profile_id": "abc123", "id": "x" * 200})
        assert refusal.is_error is True
        assert (refusal.structured_content or {})["max_request_bytes"] == 128
    finally:
        await resources.aclose()


def test_access_controlled_client_custom_acl_resolver_used_per_request() -> None:
    snapshots = iter(
        [
            parse_profile_access_control("false", "abc123", "", ""),
            parse_profile_access_control("true", "abc123", "abc123", ""),
        ]
    )
    client = AccessControlledClient(
        base_url="https://api.nextdns.io",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": {}})),
        acl_resolver=lambda: next(snapshots),
    )
    import asyncio

    async def run() -> tuple[int, Exception | None]:
        first = await client.request("GET", "/profiles/abc123/settings")
        try:
            await client.request("PUT", "/profiles/abc123/settings", json={"name": "x"})
            second: Exception | None = None
        except Exception as exc:
            second = exc
        await client.aclose()
        return first.status_code, second

    status, error = asyncio.run(run())
    assert status == 200
    assert isinstance(error, Exception) and "read-only" in str(error)
