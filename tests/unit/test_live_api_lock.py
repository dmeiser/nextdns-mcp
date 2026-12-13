"""Unit tests for the cross-ref live-API E2E lease lock."""

from __future__ import annotations

import json
import random
from unittest.mock import MagicMock

import httpx
import pytest

from scripts.live_api_lock import LOCK_TTL_SECONDS, LockClient, acquire, is_expired, release


class FakeClock:
    """Mutable clock; sleep advances time so acquire loops make progress."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class FakeRepo:
    """In-memory GitHub git database (one lock ref + one tag object)."""

    def __init__(self, clock: FakeClock, run_id: str = "999", acquired_at: float | None = None) -> None:
        self.clock = clock
        self.exists = acquired_at is not None
        self.run_id = run_id
        self.acquired_at = clock.now() if acquired_at is None else acquired_at
        self.deleted = 0
        self.tag_sha = "tagsha1"
        self._pending_message = "{}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/git/ref/locks/nextdns-live-api"):
            if not self.exists:
                return httpx.Response(404)
            return httpx.Response(200, json={"object": {"sha": self.tag_sha, "type": "tag"}})
        if request.method == "GET" and path.endswith(f"/git/tags/{self.tag_sha}"):
            message = json.dumps({"run_id": self.run_id, "acquired_at": self.acquired_at})
            return httpx.Response(200, json={"message": message})
        if request.method == "POST" and path.endswith("/git/tags"):
            body = json.loads(request.content.decode("utf-8"))
            self._pending_message = body.get("message", "{}")
            return httpx.Response(201, json={"sha": self.tag_sha})
        if request.method == "POST" and path.endswith("/git/refs"):
            if self.exists:
                return httpx.Response(422)
            body = json.loads(request.content.decode("utf-8"))
            assert body["ref"] == "refs/locks/nextdns-live-api"
            self.exists = True
            payload = json.loads(getattr(self, "_pending_message", "{}"))
            self.run_id = payload.get("run_id", self.run_id)
            self.acquired_at = float(payload.get("acquired_at", self.acquired_at))
            return httpx.Response(201, json={"ref": body["ref"]})
        if request.method == "DELETE" and path.endswith("/git/refs/locks/nextdns-live-api"):
            self.exists = False
            self.deleted += 1
            return httpx.Response(204)
        return httpx.Response(404, json={"message": f"unhandled {request.method} {path}"})


def make_client(clock: FakeClock, repo: FakeRepo) -> LockClient:
    return LockClient(
        api_url="https://api.github.com",
        repository="dmeiser/nextdns-mcp",
        token="test-token",
        transport=httpx.MockTransport(repo.handler),
    )


def test_expired_and_unknown_leases():
    now = 2_000_000.0
    assert is_expired({"acquired_at": 0.0}, now, 3600.0) is True
    assert is_expired({"acquired_at": now - 3601.0}, now, 3600.0) is True
    assert is_expired({"acquired_at": now - 10.0}, now, 3600.0) is False


def test_acquire_free_lock():
    clock = FakeClock()
    repo = FakeRepo(clock, acquired_at=None)
    repo.exists = False
    client = make_client(clock, repo)
    acquire(
        client, "111", "deadbeef", wait_timeout_seconds=10.0, sleep=clock.sleep, now=clock.now, rng=random.Random(0)
    )
    assert repo.exists is True
    assert client.read() is not None


def test_acquire_waits_for_active_lock_then_takes_it():
    clock = FakeClock()
    repo = FakeRepo(clock, run_id="999", acquired_at=clock.now())
    client = make_client(clock, repo)
    # Release the "other" owner's lock after the first poll so acquire can proceed.
    original_handler = repo.handler

    def releasing_handler(request: httpx.Request) -> httpx.Response:
        response = original_handler(request)
        if request.method == "GET" and request.url.path.endswith("/git/ref/locks/nextdns-live-api"):
            repo.exists = False
        return response

    client = LockClient(
        api_url="https://api.github.com",
        repository="dmeiser/nextdns-mcp",
        token="test-token",
        transport=httpx.MockTransport(releasing_handler),
    )
    acquire(
        client,
        "111",
        "deadbeef",
        wait_timeout_seconds=60.0,
        poll_seconds=1.0,
        sleep=clock.sleep,
        now=clock.now,
        rng=random.Random(0),
    )
    assert repo.exists is True


def test_acquire_expires_stale_lock():
    clock = FakeClock()
    repo = FakeRepo(clock, run_id="999", acquired_at=clock.now() - LOCK_TTL_SECONDS - 1)
    client = make_client(clock, repo)
    acquire(
        client, "111", "deadbeef", wait_timeout_seconds=10.0, sleep=clock.sleep, now=clock.now, rng=random.Random(0)
    )
    assert repo.exists is True
    assert repo.deleted >= 1


def test_acquire_times_out_holding_leased_lock():
    clock = FakeClock()
    repo = FakeRepo(clock, run_id="999", acquired_at=clock.now())
    client = make_client(clock, repo)
    with pytest.raises(TimeoutError, match="timed out waiting for live-API lock held by run 999"):
        acquire(
            client,
            "111",
            "deadbeef",
            wait_timeout_seconds=0.0,
            poll_seconds=1.0,
            sleep=clock.sleep,
            now=clock.now,
            rng=random.Random(0),
        )


def test_release_deletes_only_own_lock():
    clock = FakeClock()
    repo = FakeRepo(clock, run_id="111", acquired_at=clock.now())
    client = make_client(clock, repo)
    release(client, "999")
    assert repo.exists is True
    release(client, "111")
    assert repo.exists is False
    assert repo.deleted == 1


def test_release_with_no_lock_is_noop():
    clock = FakeClock()
    repo = FakeRepo(clock, acquired_at=None)
    repo.exists = False
    client = make_client(clock, repo)
    release(client, "111")
    assert repo.deleted == 0


def test_read_handles_http_errors_and_unverifiable_tag():
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/git/ref/locks/nextdns-live-api"):
            return httpx.Response(200, json={"object": {"sha": "abc"}})
        return httpx.Response(500)

    client = LockClient("https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(respond))
    assert client.read() == {"tag_sha": "abc", "run_id": "unknown", "acquired_at": 0.0}

    def bad_ref(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    with pytest.raises(RuntimeError, match="failed to read live-API lock: HTTP 500"):
        LockClient(
            "https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(bad_ref)
        ).read()

    def bad_message(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/git/ref/locks/nextdns-live-api"):
            return httpx.Response(200, json={"object": {"sha": "abc"}})
        return httpx.Response(200, json={"message": "{not-json"})

    client = LockClient(
        "https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(bad_message)
    )
    assert client.read() == {"tag_sha": "abc", "run_id": "unknown", "acquired_at": 0.0}


def test_create_and_delete_surface_api_failures():
    def fail_tag(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    with pytest.raises(RuntimeError, match="failed to create live-API lock tag: HTTP 403"):
        LockClient(
            "https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(fail_tag)
        ).create("1", "sha", 1.0)

    def contested_ref(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/git/tags"):
            return httpx.Response(201, json={"sha": "t"})
        return httpx.Response(422)

    assert (
        LockClient(
            "https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(contested_ref)
        ).create("1", "sha", 1.0)
        is False
    )

    def fail_ref(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/git/tags"):
            return httpx.Response(201, json={"sha": "t"})
        return httpx.Response(403)

    with pytest.raises(RuntimeError, match="failed to create live-API lock ref: HTTP 403"):
        LockClient(
            "https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(fail_ref)
        ).create("1", "sha", 1.0)

    def fail_delete(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    with pytest.raises(RuntimeError, match="failed to delete live-API lock: HTTP 500"):
        LockClient(
            "https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(fail_delete)
        ).delete()


def test_main_cli_paths(monkeypatch, tmp_path):
    from scripts import live_api_lock

    for name in ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_SHA"):
        monkeypatch.delenv(name, raising=False)
    assert live_api_lock.main(["acquire"]) == 2

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "dmeiser/nextdns-mcp")
    monkeypatch.setenv("GITHUB_RUN_ID", "111")
    assert live_api_lock.main(["acquire"]) == 2

    calls: list[tuple[str, str]] = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(live_api_lock, "LockClient", lambda **kw: object())
        mp.setattr(live_api_lock, "acquire", lambda client, run_id, sha: calls.append(("acquire", run_id)))
        mp.setattr(live_api_lock, "release", lambda client, run_id: calls.append(("release", run_id)))
        assert live_api_lock.main(["acquire", "--sha", "deadbeef"]) == 0
        assert live_api_lock.main(["release"]) == 0
    assert calls == [("acquire", "111"), ("release", "111")]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(live_api_lock, "LockClient", lambda **kw: object())
        mp.setattr(live_api_lock, "release", MagicMock(side_effect=RuntimeError("boom")))
        assert live_api_lock.main(["release"]) == 1
