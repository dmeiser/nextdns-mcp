#!/usr/bin/env python3
"""Cross-ref lease lock for the shared NextDNS live-API container E2E suite.

SPDX-License-Identifier: MIT

GitHub concurrency groups hold one pending run per group, so a repo-wide group
supersedes another ref's pending required check (WORK-381). Creating a git ref
is atomic create-if-absent: a ref under ``refs/locks/`` is neither a branch nor
a tag push trigger, and the tag object behind it carries the owner run id and
acquisition time so a crashed run's lease expires after ``LOCK_TTL_SECONDS``.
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
LOCK_TTL_SECONDS = 3600.0
LOCK_WAIT_TIMEOUT_SECONDS = 3600.0
LOCK_POLL_SECONDS = 15.0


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
        with httpx.Client(timeout=30.0, transport=self.transport) as client:
            return client.request(method, url, headers=headers, **kwargs)

    def read(self) -> dict[str, Any] | None:
        """Return the active lease (tag_sha, run_id, acquired_at), or None when absent."""
        ref = self._request("GET", f"/git/ref/{self.ref_name.removeprefix('refs/')}")
        if ref.status_code == 404:
            return None
        if ref.status_code != 200:
            raise RuntimeError(f"failed to read live-API lock: HTTP {ref.status_code}")
        tag_sha = ref.json()["object"]["sha"]
        tag = self._request("GET", f"/git/tags/{tag_sha}")
        if tag.status_code != 200:
            return {"tag_sha": tag_sha, "run_id": "unknown", "acquired_at": 0.0}
        try:
            message = json.loads(tag.json().get("message", "{}"))
        except json.JSONDecodeError:
            message = {}
        return {
            "tag_sha": tag_sha,
            "run_id": str(message.get("run_id", "unknown")),
            "acquired_at": float(message.get("acquired_at", 0.0)),
        }

    def create(self, run_id: str, target_sha: str, now: float) -> bool:
        """Atomically claim the lock ref; False when another run already holds it."""
        message = json.dumps({"run_id": run_id, "acquired_at": now})
        tag = self._request(
            "POST",
            "/git/tags",
            json={"tag": LOCK_TAG, "message": message, "object": target_sha, "type": "commit"},
        )
        if tag.status_code not in (200, 201):
            raise RuntimeError(f"failed to create live-API lock tag: HTTP {tag.status_code}")
        created = self._request("POST", "/git/refs", json={"ref": self.ref_name, "sha": tag.json()["sha"]})
        if created.status_code in (200, 201):
            return True
        if created.status_code == 422:
            return False
        raise RuntimeError(f"failed to create live-API lock ref: HTTP {created.status_code}")

    def delete(self) -> None:
        """Remove the lock ref (best-effort; used for release and stale takeover)."""
        response = self._request("DELETE", f"/git/refs/{self.ref_name.removeprefix('refs/')}")
        if response.status_code not in (200, 202, 204, 404, 422):
            raise RuntimeError(f"failed to delete live-API lock: HTTP {response.status_code}")


def is_expired(lease: dict[str, Any], now: float, ttl_seconds: float = LOCK_TTL_SECONDS) -> bool:
    """True when the lease predates the TTL or carries an unverifiable timestamp."""
    if lease["acquired_at"] <= 0:
        return True
    return now - float(lease["acquired_at"]) > ttl_seconds


def _clear_stale(
    client: LockClient, lease: dict[str, Any] | None, *, now: float, ttl_seconds: float
) -> dict[str, Any] | None:
    """Delete an expired lease and return None; otherwise return the lease."""
    if lease is not None and is_expired(lease, now, ttl_seconds):
        client.delete()
        return None
    return lease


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
    """Wait until this run owns the live-API lease, raising on timeout."""
    jitter = rng or random.Random()
    deadline = now() + wait_timeout_seconds
    while True:
        acquired, owner = _try_acquire(client, run_id, target_sha, now(), ttl_seconds)
        if acquired:
            print(f"acquired live-API lock for run {run_id}", flush=True)
            return
        if now() >= deadline:
            raise TimeoutError(f"timed out waiting for live-API lock held by run {owner}")
        sleep(poll_seconds + jitter.uniform(0, poll_seconds / 2))


def _try_acquire(client: LockClient, run_id: str, target_sha: str, now: float, ttl_seconds: float) -> tuple[bool, str]:
    """Try once to take the lease; return (acquired, current_owner_or_unknown)."""
    lease = _clear_stale(client, client.read(), now=now, ttl_seconds=ttl_seconds)
    if lease is not None:
        return False, lease["run_id"]
    return client.create(run_id, target_sha, now), "unknown"


def release(client: LockClient, run_id: str) -> None:
    """Release the lease only when this run still owns it."""
    lease = client.read()
    if lease is None or lease["run_id"] != run_id:
        print(f"live-API lock not owned by run {run_id}; nothing to release", flush=True)
        return
    client.delete()
    print(f"released live-API lock for run {run_id}", flush=True)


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("acquire", "release"))
    parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    parser.add_argument("--sha", default=os.environ.get("GITHUB_SHA", ""))
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repository or not args.run_id:
        print("GITHUB_TOKEN, GITHUB_REPOSITORY and --run-id are required", file=sys.stderr)
        return 2
    client = LockClient(
        api_url=os.environ.get("GITHUB_API_URL", "https://api.github.com"), repository=repository, token=token
    )
    try:
        return _run_action(client, args.action, args.run_id, args.sha)
    except (RuntimeError, TimeoutError, httpx.HTTPError) as exc:
        print(f"live-API lock {args.action} failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover  # script entry point; main() is tested in-process
    sys.exit(main())
