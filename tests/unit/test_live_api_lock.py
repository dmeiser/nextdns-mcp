"""Unit tests for the cross-ref live-API E2E lease lock."""

from __future__ import annotations

import json
import random
from unittest.mock import MagicMock

import httpx
import pytest

from scripts import live_api_lock
from scripts.live_api_lock import (
    LOCK_TTL_SECONDS,
    LockClient,
    LockFatalError,
    TransientLockError,
    acquire,
    heartbeat,
    is_expired,
    release,
)


class FakeClock:
    """Mutable clock; sleep advances time so acquire loops make progress."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class FakeRepo:
    """In-memory GitHub git database (one lock ref + tag objects)."""

    def __init__(self, clock: FakeClock, run_id: str = "999", acquired_at: float | None = None) -> None:
        self.clock = clock
        self.exists = acquired_at is not None
        self.run_id = run_id
        self.acquired_at = clock.now() if acquired_at is None else acquired_at
        self.deleted = 0
        self.renewed = 0
        self._next_sha = 1
        self._pending_message = "{}"

    @property
    def tag_sha(self) -> str:
        return f"tag-{self._next_sha}"

    def _create_tag(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        self._pending_message = body.get("message", "{}")
        self._next_sha += 1
        return httpx.Response(201, json={"sha": self.tag_sha})

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/git/ref/locks/nextdns-live-api"):
            if not self.exists:
                return httpx.Response(404)
            return httpx.Response(200, json={"object": {"sha": self.tag_sha, "type": "tag"}})
        if request.method == "GET" and "/git/tags/tag-" in path:
            message = json.dumps({"run_id": self.run_id, "acquired_at": self.acquired_at})
            return httpx.Response(200, json={"message": message})
        if request.method == "POST" and path.endswith("/git/tags"):
            return self._create_tag(request)
        if request.method == "POST" and path.endswith("/git/refs"):
            if self.exists:
                return httpx.Response(422, json={"message": "Reference already exists"})
            body = json.loads(request.content.decode("utf-8"))
            assert body["ref"] == "refs/locks/nextdns-live-api"
            self.exists = True
            payload = json.loads(self._pending_message)
            self.run_id = payload.get("run_id", self.run_id)
            self.acquired_at = float(payload.get("acquired_at", self.acquired_at))
            return httpx.Response(201, json={"ref": body["ref"]})
        if request.method == "PATCH" and path.endswith("/git/refs/locks/nextdns-live-api"):
            payload = json.loads(self._pending_message)
            self.acquired_at = float(payload["acquired_at"])
            self.renewed += 1
            return httpx.Response(200, json={"object": {"sha": self.tag_sha}})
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


def test_expired_leases():
    now = 2_000_000.0
    assert is_expired({"acquired_at": now - 901.0}, now, 900.0) is True
    assert is_expired({"acquired_at": now - 10.0}, now, 900.0) is False


def test_acquire_free_lock():
    clock = FakeClock()
    repo = FakeRepo(clock)
    repo.exists = False
    client = make_client(clock, repo)
    acquire(
        client, "111", "deadbeef", wait_timeout_seconds=10.0, sleep=clock.sleep, now=clock.now, rng=random.Random(0)
    )
    assert repo.exists is True
    assert client.read()["run_id"] == "111"


def test_acquire_waits_for_active_lock_then_takes_it():
    clock = FakeClock()
    repo = FakeRepo(clock, run_id="999", acquired_at=clock.now())
    original_handler = repo.handler
    state = {"released": False}

    def releasing_handler(request: httpx.Request) -> httpx.Response:
        response = original_handler(request)
        if (
            request.method == "GET"
            and request.url.path.endswith("/git/ref/locks/nextdns-live-api")
            and not state["released"]
        ):
            state["released"] = True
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
    assert repo.run_id == "111"


def test_acquire_expires_stale_lock_with_conditional_delete():
    clock = FakeClock()
    repo = FakeRepo(clock, run_id="999", acquired_at=clock.now() - LOCK_TTL_SECONDS - 1)
    client = make_client(clock, repo)
    acquire(
        client, "111", "deadbeef", wait_timeout_seconds=10.0, sleep=clock.sleep, now=clock.now, rng=random.Random(0)
    )
    assert repo.exists is True
    assert repo.run_id == "111"
    assert repo.deleted >= 1


def test_conditional_delete_skips_a_replaced_ref():
    clock = FakeClock()
    repo = FakeRepo(clock, run_id="999", acquired_at=clock.now())
    client = make_client(clock, repo)
    client.delete(expected_sha="tag-old")
    assert repo.exists is True
    assert repo.deleted == 0


def test_acquire_reclaims_prior_attempt_of_same_run():
    clock = FakeClock()
    repo = FakeRepo(clock, run_id="111", acquired_at=clock.now())
    client = make_client(clock, repo)
    acquire(client, "111", "deadbeef", wait_timeout_seconds=0.0, sleep=clock.sleep, now=clock.now, rng=random.Random(0))
    assert repo.exists is True
    assert repo.deleted == 1


def test_acquire_retries_transient_500_and_transport_errors():
    clock = FakeClock()
    repo = FakeRepo(clock)
    repo.exists = False
    real_handler = repo.handler
    calls = {"count": 0}

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(503)
        if calls["count"] == 2:
            raise httpx.ConnectError("connection reset", request=request)
        return real_handler(request)

    client = LockClient(
        api_url="https://api.github.com",
        repository="dmeiser/nextdns-mcp",
        token="test-token",
        transport=httpx.MockTransport(flaky_handler),
    )
    acquire(client, "111", "deadbeef", sleep=clock.sleep, now=clock.now, rng=random.Random(0))
    assert repo.exists is True
    assert calls["count"] >= 4


def test_read_never_fabricates_stale_lease_on_tag_error_or_bad_json():
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/git/ref/locks/nextdns-live-api"):
            return httpx.Response(200, json={"object": {"sha": "abc"}})
        return httpx.Response(503)

    client = LockClient("https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(respond))
    with pytest.raises(TransientLockError, match="read live-API lock tag failed: HTTP 503"):
        client.read()

    def bad_message(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/git/ref/locks/nextdns-live-api"):
            return httpx.Response(200, json={"object": {"sha": "abc"}})
        return httpx.Response(200, json={"message": "{not-json"})

    client = LockClient(
        "https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(bad_message)
    )
    with pytest.raises(LockFatalError, match="unparseable live-API lock tag abc"):
        client.read()


def test_create_distinguishes_contention_from_validation_error():
    def contested(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/git/tags"):
            return httpx.Response(201, json={"sha": "t"})
        return httpx.Response(422, json={"message": "Reference already exists"})

    client = LockClient(
        "https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(contested)
    )
    assert client.create("1", "sha", 1.0) is False

    def invalid_ref(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/git/tags"):
            return httpx.Response(201, json={"sha": "t"})
        return httpx.Response(422, json={"message": "Object does not exist"})

    client = LockClient(
        "https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(invalid_ref)
    )
    with pytest.raises(LockFatalError, match="create live-API lock ref failed: HTTP 422"):
        client.create("1", "sha", 1.0)


def test_fatal_api_error_fails_fast_and_held_lock_times_out():
    def forbidden(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400)

    client = LockClient(
        "https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(forbidden)
    )
    with pytest.raises(LockFatalError):
        acquire(client, "111", "sha")

    clock = FakeClock()
    repo = FakeRepo(clock, run_id="999", acquired_at=clock.now())
    with pytest.raises(TimeoutError, match="timed out waiting for live-API lock held by run 999"):
        acquire(
            make_client(clock, repo),
            "111",
            "sha",
            wait_timeout_seconds=0.0,
            poll_seconds=1.0,
            sleep=clock.sleep,
            now=clock.now,
            rng=random.Random(0),
        )


def _no_sleep(monkeypatch) -> None:
    monkeypatch.setattr(live_api_lock.time, "sleep", lambda _s: None)


def test_heartbeat_renews_across_transient_errors_and_stops_when_lost(tmp_path, monkeypatch):
    pid_file = tmp_path / "lock.pid"
    reads = iter(
        [
            {"tag_sha": "t1", "run_id": "111", "acquired_at": 1.0},
            TransientLockError("boom"),
            {"tag_sha": "t1", "run_id": "999", "acquired_at": 1.0},
        ]
    )
    client = MagicMock()
    renew_calls: list[tuple[str, str]] = []

    def fake_read() -> dict[str, object]:
        value = next(reads)
        if isinstance(value, Exception):
            raise value
        return value

    client.read.side_effect = fake_read
    client.renew.side_effect = lambda run_id, sha, t: renew_calls.append((run_id, sha))
    _no_sleep(monkeypatch)
    heartbeat(client, "111", "sha", str(pid_file))
    assert pid_file.read_text(encoding="utf-8").isdigit()
    assert renew_calls == [("111", "sha")]


def test_heartbeat_fatal_error_stops_loop(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    client = MagicMock()
    client.read.side_effect = LockFatalError("boom")
    heartbeat(client, "111", "sha", str(tmp_path / "hb.pid"))


def test_release_is_owner_scoped_and_best_effort():
    clock = FakeClock()
    repo = FakeRepo(clock, run_id="111", acquired_at=clock.now())
    client = make_client(clock, repo)
    release(client, "999")
    assert repo.exists is True
    release(client, "111")
    assert repo.exists is False
    assert repo.deleted == 1

    repo.exists = False
    release(client, "111")
    assert repo.deleted == 1

    def flaky(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    release(
        LockClient("https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(flaky)), "111"
    )


def test_main_cli_paths(monkeypatch, tmp_path):
    for name in ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_SHA"):
        monkeypatch.delenv(name, raising=False)
    assert live_api_lock.main(["acquire"]) == 2
    assert live_api_lock.main(["release"]) == 0

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "dmeiser/nextdns-mcp")
    monkeypatch.setenv("GITHUB_RUN_ID", "111")
    assert live_api_lock.main(["acquire"]) == 2
    assert live_api_lock.main(["heartbeat"]) == 2

    calls: list[tuple[str, str]] = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(live_api_lock, "LockClient", lambda **kw: object())
        mp.setattr(live_api_lock, "acquire", lambda client, run_id, sha: calls.append(("acquire", run_id)))
        mp.setattr(live_api_lock, "release", lambda client, run_id: calls.append(("release", run_id)))
        mp.setattr(live_api_lock, "heartbeat", lambda client, run_id, sha, pid: calls.append(("heartbeat", run_id)))
        assert live_api_lock.main(["acquire", "--sha", "deadbeef"]) == 0
        assert live_api_lock.main(["release"]) == 0
        assert live_api_lock.main(["heartbeat", "--sha", "deadbeef", "--pid-file", str(tmp_path / "p")]) == 0
    assert calls == [("acquire", "111"), ("release", "111"), ("heartbeat", "111")]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(live_api_lock, "LockClient", lambda **kw: object())
        mp.setattr(live_api_lock, "release", MagicMock(side_effect=LockFatalError("boom")))
        assert live_api_lock.main(["release"]) == 1


def test_make_tag_and_renew_surface_api_failures():
    def bad_tag(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400)

    client = LockClient("https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(bad_tag))
    with pytest.raises(LockFatalError, match="create live-API lock tag failed: HTTP 400"):
        client.create("1", "sha", 1.0)

    def bad_patch(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/git/tags"):
            return httpx.Response(201, json={"sha": "t1"})
        return httpx.Response(404)

    client = LockClient(
        "https://api.github.com", "dmeiser/nextdns-mcp", "tok", transport=httpx.MockTransport(bad_patch)
    )
    with pytest.raises(LockFatalError, match="renew live-API lock failed: HTTP 404"):
        client.renew("1", "sha", 1.0)


def test_renew_updates_lease_and_delete_surfaces_errors():
    clock = FakeClock()
    repo = FakeRepo(clock, run_id="111", acquired_at=clock.now())
    client = make_client(clock, repo)
    client.renew("111", "sha", clock.now() + 100)
    assert repo.renewed == 1
    assert repo.acquired_at == clock.now() + 100

    def failing_delete(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(500)
        return repo.handler(request)

    failing = LockClient(
        api_url="https://api.github.com",
        repository="dmeiser/nextdns-mcp",
        token="tok",
        transport=httpx.MockTransport(failing_delete),
    )
    with pytest.raises(TransientLockError, match="delete live-API lock failed: HTTP 500"):
        failing.delete()


def test_poll_acquire_reports_unknown_when_create_is_contested(monkeypatch):
    clock = FakeClock()
    repo = FakeRepo(clock)
    repo.exists = False
    client = make_client(clock, repo)
    monkeypatch.setattr(LockClient, "create", lambda self, *a: False)
    assert live_api_lock._poll_acquire(client, "111", "sha", clock.now(), 900.0) == {"run_id": "unknown"}


def test_verify_owned_returns_unknown_when_ref_vanishes():
    clock = FakeClock()
    repo = FakeRepo(clock)
    repo.exists = False
    client = make_client(clock, repo)
    client.create("999", "sha", clock.now())
    repo.exists = False
    assert live_api_lock._verify_owned(client, "111") == {"run_id": "unknown"}


def test_heartbeat_without_pid_file_still_renews(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    client = MagicMock()
    client.read.side_effect = [
        {"tag_sha": "t1", "run_id": "111", "acquired_at": 1.0},
        {"tag_sha": "t1", "run_id": "999", "acquired_at": 1.0},
    ]
    heartbeat(client, "111", "sha", "")
    assert client.renew.call_count == 1
