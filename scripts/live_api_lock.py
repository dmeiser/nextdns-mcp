#!/usr/bin/env python3
"""Cross-ref lease lock for the shared NextDNS live-API container E2E suite.

SPDX-License-Identifier: MIT

GitHub concurrency groups hold one pending run per group, so a repo-wide group
supersedes another ref's pending required check (WORK-381). Creating a git ref
is atomic create-if-absent: a ref under ``refs/locks/`` is neither a branch nor
a tag push trigger, and the tag object behind it carries the owner run id and
heartbeat time so a crashed run's lease expires after ``LOCK_TTL_SECONDS``.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from dataclasses import dataclass
from typing import Any

import httpx

LOCK_REF = "refs/locks/nextdns-live-api"
LOCK_TAG = "nextdns-live-api-lock"
LOCK_TTL_SECONDS = 900.0
LOCK_HEARTBEAT_SECONDS = 240.0
LOCK_WAIT_TIMEOUT_SECONDS = 3600.0
LOCK_POLL_SECONDS = 15.0


class LockFatalError(RuntimeError):
    """A non-retryable GitHub API failure (bad credentials, permissions, or input)."""


class TransientLockError(RuntimeError):
    """A retryable GitHub API or network failure (5xx, rate limit, or dropped connection)."""


def _http_error(response: httpx.Response, action: str) -> RuntimeError:
    """Classify a failed GitHub API response so callers never mistake a 5xx for a stale lock."""
    retryable = response.status_code in (403, 429) or response.status_code >= 500
    cls = TransientLockError if retryable else LockFatalError
    return cls(f"{action} failed: HTTP {response.status_code}")


@dataclass(frozen=True)
class LockClient:
    """GitHub Git Refs/Tags API client for the live-API lease."""

    api_url: str
    repository: str
    token: str
    ref_name: str = LOCK_REF
    transport: httpx.BaseTransport | None = None

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        url = f"{self.api_url.rstrip('/')}/repos/{self.repository}{path}"
        try:
            with httpx.Client(timeout=30.0, transport=self.transport) as client:
                return client.request(method, url, headers=headers, **kwargs)
        except httpx.TransportError as exc:
            raise TransientLockError(f"{method} {path} transport error: {exc.__class__.__name__}") from exc

    def read(self) -> dict[str, Any] | None:
        """Return the active lease (tag_sha, run_id, acquired_at), or None when absent.

        Any tag-fetch or parse failure raises rather than fabricating an expired
        lease, so a transient GitHub hiccup can never trigger a false takeover.
        """
        ref = self._request("GET", f"/git/ref/{self.ref_name.removeprefix('refs/')}")
        if ref.status_code == 404:
            return None
        if ref.status_code != 200:
            raise _http_error(ref, "read live-API lock")
        tag_sha = ref.json()["object"]["sha"]
        tag = self._request("GET", f"/git/tags/{tag_sha}")
        if tag.status_code != 200:
            raise _http_error(tag, "read live-API lock tag")
        try:
            message = json.loads(tag.json().get("message", ""))
            acquired_at = float(message["acquired_at"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise LockFatalError(f"unparseable live-API lock tag {tag_sha}") from exc
        return {
            "tag_sha": tag_sha,
            "run_id": str(message.get("run_id", "unknown")),
            "acquired_at": acquired_at,
        }

    def _make_tag(self, run_id: str, target_sha: str, now: float) -> str:
        message = json.dumps({"run_id": run_id, "acquired_at": now})
        tag = self._request(
            "POST",
            "/git/tags",
            json={"tag": LOCK_TAG, "message": message, "object": target_sha, "type": "commit"},
        )
        if tag.status_code not in (200, 201):
            raise _http_error(tag, "create live-API lock tag")
        return str(tag.json()["sha"])

    def create(self, run_id: str, target_sha: str, now: float) -> bool:
        """Atomically claim the lock ref; False when another run already holds it."""
        tag_sha = self._make_tag(run_id, target_sha, now)
        created = self._request("POST", "/git/refs", json={"ref": self.ref_name, "sha": tag_sha})
        if created.status_code in (200, 201):
            return True
        if created.status_code == 422 and "already exists" in created.text.lower():
            return False
        raise _http_error(created, "create live-API lock ref")

    def renew(self, run_id: str, target_sha: str, now: float) -> None:
        """Heartbeat the lease with a fresh timestamp."""
        tag_sha = self._make_tag(run_id, target_sha, now)
        updated = self._request(
            "PATCH", f"/git/refs/{self.ref_name.removeprefix('refs/')}", json={"sha": tag_sha, "force": True}
        )
        if updated.status_code not in (200, 201):
            raise _http_error(updated, "renew live-API lock")

    def delete(self, expected_sha: str | None = None) -> None:
        """Remove the lock ref if present (and still pointing at ``expected_sha``)."""
        if expected_sha is not None:
            current = self.read()
            if current is None or current["tag_sha"] != expected_sha:
                return
        response = self._request("DELETE", f"/git/refs/{self.ref_name.removeprefix('refs/')}")
        if response.status_code not in (200, 202, 204, 404, 422):
            raise _http_error(response, "delete live-API lock")


def is_expired(lease: dict[str, Any], now: float, ttl_seconds: float = LOCK_TTL_SECONDS) -> bool:
    """True when the lease predates the TTL."""
    return now - float(lease["acquired_at"]) > ttl_seconds


def _clear_stale(
    client: LockClient, lease: dict[str, Any] | None, *, now: float, ttl_seconds: float
) -> dict[str, Any] | None:
    """Delete an expired lease (re-verifying its tag SHA) and return None."""
    if lease is not None and is_expired(lease, now, ttl_seconds):
        client.delete(expected_sha=lease["tag_sha"])
        return None
    return lease


def _matches_owner(lease: dict[str, Any] | None, run_id: str) -> bool:
    """True when a lease is present and belongs to ``run_id``."""
    return lease is not None and lease["run_id"] == run_id


def _try_acquire(
    client: LockClient, run_id: str, target_sha: str, now: float, ttl_seconds: float
) -> dict[str, Any] | None:
    """Try once to take the lease; None when acquired, else the current lease.

    A lease left behind by an earlier attempt of the same run is reclaimed so a
    re-run never waits out the TTL. After creation, re-read the ref to confirm
    this run still owns it (a racing stale-takeover must not double-acquire).
    """
    lease = _clear_stale(client, client.read(), now=now, ttl_seconds=ttl_seconds)
    if _matches_owner(lease, run_id):
        assert lease is not None
        client.delete(expected_sha=lease["tag_sha"])
    elif lease is not None:
        return lease
    if not client.create(run_id, target_sha, now):
        return {"run_id": "unknown"}
    return _verify_owned(client, run_id)


def _verify_owned(client: LockClient, run_id: str) -> dict[str, Any] | None:
    """Re-read the ref and report the real owner (None when this run still owns it)."""
    owned = client.read()
    if _matches_owner(owned, run_id):
        return None
    return owned if owned is not None else {"run_id": "unknown"}


def acquire(
    client: LockClient,
    run_id: str,
    target_sha: str,
    wait_timeout_seconds: float = LOCK_WAIT_TIMEOUT_SECONDS,
    ttl_seconds: float = LOCK_TTL_SECONDS,
    poll_seconds: float = LOCK_POLL_SECONDS,
    sleep: Any = time.sleep,
    now: Any = time.time,
    rng: random.Random | None = None,
) -> None:
    """Wait until this run owns the live-API lease, retrying transient API failures."""
    jitter = rng or random.Random()
    deadline = now() + wait_timeout_seconds
    while True:
        held = _poll_acquire(client, run_id, target_sha, now(), ttl_seconds)
        if held is None:
            print(f"acquired live-API lock for run {run_id}", flush=True)
            return
        if now() >= deadline:
            raise TimeoutError(f"timed out waiting for live-API lock held by run {held['run_id']}")
        sleep(poll_seconds + jitter.uniform(0, poll_seconds / 2))


def _poll_acquire(
    client: LockClient, run_id: str, target_sha: str, now: float, ttl_seconds: float
) -> dict[str, Any] | None:
    """Run one acquire attempt, converting transient API errors into a held lease."""
    try:
        return _try_acquire(client, run_id, target_sha, now, ttl_seconds)
    except TransientLockError as exc:
        return {"run_id": str(exc)}


def release(client: LockClient, run_id: str) -> None:
    """Best-effort release: warn instead of failing a green suite on teardown errors."""
    try:
        lease = client.read()
        if lease is not None and lease["run_id"] == run_id:
            client.delete(expected_sha=lease["tag_sha"])
            print(f"released live-API lock for run {run_id}", flush=True)
        else:
            print(f"live-API lock not owned by run {run_id}; nothing to release", flush=True)
    except (TransientLockError, LockFatalError) as exc:
        print(f"warning: could not release live-API lock (expires via TTL): {exc}", file=sys.stderr)


def _write_pid(pid_file: str) -> None:
    """Record this heartbeat's PID so the workflow can stop it before release."""
    if pid_file:
        with open(pid_file, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))


def heartbeat(client: LockClient, run_id: str, target_sha: str, pid_file: str) -> None:
    """Renew the lease periodically until terminated or the run's own lease is lost."""
    _write_pid(pid_file)
    while True:
        try:
            if not _matches_owner(client.read(), run_id):
                return
            client.renew(run_id, target_sha, time.time())
        except LockFatalError as exc:
            print(f"warning: live-API heartbeat stopped: {exc}", file=sys.stderr)
            return
        except TransientLockError as exc:
            print(f"warning: transient live-API heartbeat error: {exc}", file=sys.stderr)
        time.sleep(LOCK_HEARTBEAT_SECONDS)


def _run_action(client: LockClient, action: str, run_id: str, sha: str) -> int:
    """Run one lock action; 2 when the call is missing required inputs."""
    if action != "acquire":
        release(client, run_id)
        return 0
    if not sha:
        print("--sha (or GITHUB_SHA) is required to acquire", file=sys.stderr)
        return 2
    acquire(client, run_id, sha)
    return 0


def _build_client(args: argparse.Namespace) -> tuple[LockClient | None, int]:
    """Build the API client from the environment; (None, code) when inputs are missing."""
    token = os.environ.get("GITHUB_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if token and repository and args.run_id:
        api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")
        return LockClient(api_url=api_url, repository=repository, token=token), 0
    if args.action == "release":
        return None, 0
    print("GITHUB_TOKEN, GITHUB_REPOSITORY and --run-id are required", file=sys.stderr)
    return None, 2


def _dispatch(client: LockClient, args: argparse.Namespace) -> int:
    """Run the requested action; 2 when acquire/heartbeat lack --sha."""
    if args.action == "heartbeat":
        if not args.sha:
            return 2
        heartbeat(client, args.run_id, args.sha, args.pid_file)
        return 0
    try:
        return _run_action(client, args.action, args.run_id, args.sha)
    except (RuntimeError, TimeoutError, httpx.HTTPError) as exc:
        print(f"live-API lock {args.action} failed: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("acquire", "release", "heartbeat"))
    parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    parser.add_argument("--sha", default=os.environ.get("GITHUB_SHA", ""))
    parser.add_argument("--pid-file", default="")
    args = parser.parse_args(argv)
    client, code = _build_client(args)
    if client is None:
        return code
    return _dispatch(client, args)


if __name__ == "__main__":  # pragma: no cover  # script entry point; main() is tested in-process
    sys.exit(main())
