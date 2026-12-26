"""Unit tests for in-flight singleflight GET coalescing in ``nextdns_mcp.transport`` (ADR 0010).

SPDX-License-Identifier: MIT
"""

import asyncio
import contextlib
from typing import Any

import httpx
import pytest

from nextdns_mcp import clients, transport
from nextdns_mcp.resources import ServerResources
from tests.unit._serving import serving


def _allow_all_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "false")


def _make_client(handler: Any) -> clients.AccessControlledClient:
    return clients.AccessControlledClient(
        base_url="https://api.nextdns.io",
        headers={"X-Api-Key": "test-key"},
        transport=httpx.MockTransport(handler),
    )


@contextlib.contextmanager
def _owned_client(client: clients.AccessControlledClient) -> Any:
    owner = clients.ApiClientOwner()
    owner._client = client
    with serving(ServerResources(api_client=owner)):
        yield owner


async def test_100_concurrent_identical_gets_issue_one_upstream_request(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_all_env(monkeypatch)
    requests = 0
    release = asyncio.Event()
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        started.set()
        await release.wait()
        return httpx.Response(200, json={"data": [{"id": "example.com"}]})

    client = _make_client(handler)
    try:
        with _owned_client(client):
            tasks = [
                asyncio.create_task(transport.api_request_payload("GET", "/profiles/abc123/allowlist"))
                for _ in range(100)
            ]
            await started.wait()
            await asyncio.sleep(0)
            release.set()
            results = await asyncio.gather(*tasks)
    finally:
        await client.aclose()

    assert requests == 1
    assert all(r == {"data": [{"id": "example.com"}]} for r in results)
    assert transport._IN_FLIGHT_GETS == {}


async def test_sequential_gets_issue_separate_requests_with_no_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_all_env(monkeypatch)
    requests = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(200, json={"data": [{"seq": requests}]})

    client = _make_client(handler)
    try:
        with _owned_client(client):
            first = await transport.api_request_payload("GET", "/profiles/abc123/allowlist")
            second = await transport.api_request_payload("GET", "/profiles/abc123/allowlist")
            third = await transport.api_request_payload("GET", "/profiles/abc123/allowlist")
    finally:
        await client.aclose()

    assert requests == 3
    assert [first["data"][0]["seq"], second["data"][0]["seq"], third["data"][0]["seq"]] == [1, 2, 3]
    assert transport._IN_FLIGHT_GETS == {}


async def test_cancelling_one_caller_does_not_cancel_shared_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_all_env(monkeypatch)
    requests = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        started.set()
        await release.wait()
        return httpx.Response(200, json={"data": {"ok": True}})

    client = _make_client(handler)
    try:
        with _owned_client(client):
            first = asyncio.create_task(transport.api_request_payload("GET", "/profiles/abc123/settings"))
            second = asyncio.create_task(transport.api_request_payload("GET", "/profiles/abc123/settings"))
            await started.wait()
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            release.set()
            result = await second
    finally:
        await client.aclose()

    assert requests == 1
    assert result == {"data": {"ok": True}}
    assert transport._IN_FLIGHT_GETS == {}


async def test_error_propagates_to_all_waiters_and_clears_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_all_env(monkeypatch)
    requests = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        started.set()
        await release.wait()
        if requests == 1:
            return httpx.Response(500, json={"errors": [{"code": "boom"}]})
        return httpx.Response(200, json={"data": {"recovered": True}})

    client = _make_client(handler)
    try:
        with _owned_client(client):
            tasks = [
                asyncio.create_task(transport.api_request_payload("GET", "/profiles/abc123/settings")) for _ in range(5)
            ]
            await started.wait()
            await asyncio.sleep(0)
            release.set()
            results = await asyncio.gather(*tasks)
            assert transport._IN_FLIGHT_GETS == {}
            recovered = await transport.api_request_payload("GET", "/profiles/abc123/settings")
    finally:
        await client.aclose()

    assert requests == 2
    assert all(transport.is_error_payload(r) for r in results)
    assert recovered == {"data": {"recovered": True}}


async def test_distinct_clients_and_query_params_do_not_coalesce(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_all_env(monkeypatch)
    requests: list[tuple[str, str]] = []
    release = asyncio.Event()
    all_started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.headers["X-Api-Key"], str(request.url.query, "utf-8")))
        if len(requests) >= 3:
            all_started.set()
        await release.wait()
        return httpx.Response(200, json={"data": {"ok": True}})

    client_a = clients.AccessControlledClient(
        base_url="https://api.nextdns.io",
        headers={"X-Api-Key": "key-a"},
        transport=httpx.MockTransport(handler),
    )
    client_b = clients.AccessControlledClient(
        base_url="https://api.nextdns.io",
        headers={"X-Api-Key": "key-b"},
        transport=httpx.MockTransport(handler),
    )
    try:
        with _owned_client(client_a):
            t1 = asyncio.create_task(
                transport.api_request_payload("GET", "/profiles/abc123/analytics", params={"b": "2", "a": "1"})
            )
            t2 = asyncio.create_task(
                transport.api_request_payload("GET", "/profiles/abc123/analytics", params={"a": "1", "b": "2"})
            )
            t3 = asyncio.create_task(
                transport.api_request_payload("GET", "/profiles/abc123/analytics", params={"a": "1", "b": "3"})
            )
        with _owned_client(client_b):
            t4 = asyncio.create_task(
                transport.api_request_payload("GET", "/profiles/abc123/analytics", params={"a": "1", "b": "2"})
            )
        await all_started.wait()
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(t1, t2, t3, t4)
    finally:
        await client_a.aclose()
        await client_b.aclose()

    assert len(requests) == 3
    assert transport._IN_FLIGHT_GETS == {}


async def test_non_get_and_get_with_body_do_not_coalesce(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_all_env(monkeypatch)
    requests = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        await asyncio.sleep(0.01)
        return httpx.Response(200, json={"data": {"n": requests}})

    client = _make_client(handler)
    try:
        with _owned_client(client):
            post_results = await asyncio.gather(
                transport.api_request_payload("POST", "/profiles/abc123/denylist", json_body={"id": "a.com"}),
                transport.api_request_payload("POST", "/profiles/abc123/denylist", json_body={"id": "a.com"}),
            )
            body_get_results = await asyncio.gather(
                transport.api_request_payload("GET", "/profiles/abc123/allowlist", json_body={"x": 1}),
                transport.api_request_payload("GET", "/profiles/abc123/allowlist", json_body={"x": 1}),
            )
    finally:
        await client.aclose()

    assert requests == 4
    assert len(post_results) == 2
    assert len(body_get_results) == 2
    assert transport._IN_FLIGHT_GETS == {}


async def test_concurrent_gets_with_different_max_response_bytes_do_not_coalesce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_all_env(monkeypatch)
    requests = 0
    release = asyncio.Event()
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if requests >= 2:
            started.set()
        await release.wait()
        return httpx.Response(200, json={"data": [{"n": requests}]})

    client = _make_client(handler)
    try:
        small_a = asyncio.create_task(transport._singleflight_get(client, "GET", "/profiles", None, 1000))
        small_b = asyncio.create_task(transport._singleflight_get(client, "GET", "/profiles", None, 1000))
        large = asyncio.create_task(transport._singleflight_get(client, "GET", "/profiles", None, 4096))
        await asyncio.wait_for(started.wait(), timeout=2)
        assert requests == 2
        release.set()
        results = await asyncio.gather(small_a, small_b, large)
    finally:
        release.set()
        await client.aclose()

    assert results[0] == results[1]
    assert results[0] != results[2]
    assert transport._IN_FLIGHT_GETS == {}
