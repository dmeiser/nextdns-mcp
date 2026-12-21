"""Shared doubles and fixtures for the five ``test_ai_e2e_*`` suites.

Each of those modules tests a sibling ``scripts.ai_e2e_*`` half of the
harness and shares two pieces of test scaffolding:

- ``install_probe_httpx_stub`` installs the fake profile-protection probe
  answer every module needs; a module opts in with a two-line autouse
  fixture instead of carrying its own copy of the fake response class.
- ``FakeMeasureClient`` is the canned-REST-answers client the measurement,
  run-lifecycle, and step-machinery suites drive.

Keeping one copy here means a probe-answer change lands in all five
suites at once instead of drifting between five hand-copied blocks.

SPDX-License-Identifier: MIT
"""

import copy
from typing import Any

import pytest


def install_probe_httpx_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake the profile-protection probe's HTTP answer for a whole test module.

    The probe fails closed, so an unstubbed probe would abort every config
    load in tests that set NEXTDNS_API_KEY (and would hit the real network).
    Tests that exercise probe behaviour install their own fake, which
    overrides this one.
    """

    class _Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"data": []}

    monkeypatch.setattr("httpx.get", lambda url, **kw: _Resp())


class FakeMeasureClient:
    """A stand-in for MeasureClient that serves canned REST responses."""

    def __init__(
        self, profiles=None, by_path=None, delete_ok=True, post_result=None, plot_profile="", unknown_body=None
    ):
        self._profiles = profiles or []
        self._by_path = by_path or {}
        self._delete_ok = delete_ok
        self._post_result = post_result
        # The resolved plot profile: carried by the measuring client, not an
        # ambient env var. A setenv(NEXTDNS_PLOT_PROFILE) must not steer it.
        self.plot_profile = plot_profile
        self._unknown_body = unknown_body
        self.deleted: list[str] = []
        self.got: list[tuple[str, dict | None]] = []
        self.posted: list[tuple[str, dict]] = []

    async def rest_get(self, path, params=None):
        self.got.append((path, params))
        if path in self._by_path:
            return self._by_path[path]
        if path == "/profiles":
            # The listing answer: `_readable_rows` demands a `data` list, and
            # absence verdicts are only proven from a readable listing.
            return {"status": 200, "ok": True, "body": {"data": list(self._profiles)}}
        body = {} if self._unknown_body is None else copy.deepcopy(self._unknown_body)
        return {"status": 200, "ok": True, "body": body}

    async def rest_post(self, path, json_body=None):
        self.posted.append((path, json_body or {}))
        if self._post_result is not None:
            return self._post_result
        return {"status": 200, "ok": True, "body": {"data": {"id": "pid-new"}}}

    async def rest_delete(self, path):
        self.deleted.append(path)
        if self._delete_ok:
            return {"status": 200, "ok": True, "body": {}}
        return {"status": 500, "ok": False, "body": "boom"}

    async def find_profile(self, name):
        for p in self._profiles:
            if p.get("name") == name:
                return p
        return None


class FakeVerifyClient(FakeMeasureClient):
    """Measure-client double for the REST-verifier suite.

    Unknown paths answer the readable ``{"data": {}}`` body the verifier
    tests were written against, rather than the measurement suites' ``{}``.
    """

    def __init__(self, profiles=None, by_path=None, delete_ok=True, post_result=None, plot_profile=""):
        super().__init__(
            profiles=profiles,
            by_path=by_path,
            delete_ok=delete_ok,
            post_result=post_result,
            plot_profile=plot_profile,
            unknown_body={"data": {}},
        )
