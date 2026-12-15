"""Unit tests for the REST verifiers in ``scripts/ai_e2e_verify.py``.

Covers the profile, settings, list, rewrite, analytics, plot, and log
verifiers dispatched by ``verify_step`` / ``harness._verify_step``, including
their pass/fail/skip verdicts, the parameters they read with, and the
``NEXTDNS_PLOT_PROFILE`` override. The unknown-verifier guard, ``list_update``,
``list_remove``, ``rewrite_delete``, and the empty-pid ``profile_gone`` case
live in ``test_ai_e2e_steps.py``.

SPDX-License-Identifier: MIT
"""

import asyncio
from typing import Any

import pytest


class _FakeClient:
    """A stand-in for MeasureClient that serves canned REST responses."""

    def __init__(
        self,
        profiles: list[dict[str, Any]] | None = None,
        by_path: dict[str, Any] | None = None,
        delete_ok: bool = True,
        plot_profile: str = "",
    ):
        self._profiles = profiles or []
        self._by_path = by_path or {}
        self._delete_ok = delete_ok
        # The resolved plot profile: carried by the measuring client, not an
        # ambient env var. A setenv(NEXTDNS_PLOT_PROFILE) must not steer it.
        self.plot_profile = plot_profile
        self.got: list[tuple[str, dict[str, Any] | None]] = []
        self.deleted: list[str] = []

    async def rest_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        self.got.append((path, params))
        if path in self._by_path:
            return self._by_path[path]
        if path == "/profiles":
            return {"status": 200, "ok": True, "body": {"data": list(self._profiles)}}
        return {"status": 200, "ok": True, "body": {"data": {}}}

    async def rest_delete(self, path: str) -> Any:
        self.deleted.append(path)
        if self._delete_ok:
            return {"status": 200, "ok": True, "body": {}}
        return {"status": 500, "ok": False, "body": "boom"}

    async def find_profile(self, name: str) -> dict[str, Any] | None:
        return next((p for p in self._profiles if p.get("name") == name), None)


def _step(harness: Any, name: str, vdata: dict[str, Any] | None = None) -> Any:
    return harness.Step(
        id=f"v.{name}", section="t", tool="t", description="d", prompt="p", verify=name, vdata=vdata or {}
    )


def _run(harness: Any) -> Any:
    return harness.ActorRun(command=["x"])


def _targets(harness: Any) -> Any:
    return harness.TaskTargets(profile_name="P", tag="tg")


@pytest.mark.parametrize(
    ("profiles", "expected"),
    [
        ([{"id": "pid1", "name": "P"}], "passed"),
        ([{"id": "pid1", "name": "P-renamed"}], "passed"),
        ([], "failed"),
    ],
)
def test_profile_exists_matches_original_or_renamed_name(harness: Any, profiles: list, expected: str):
    status, err, _, rest = asyncio.run(
        harness._verify_step(_FakeClient(profiles), _targets(harness), "", _step(harness, "profile_exists"))
    )
    assert status == expected
    assert rest == {"endpoint": "GET /profiles", "verified_present": expected == "passed"}
    if expected == "failed":
        assert "profile 'P' not found" in err


@pytest.mark.parametrize(
    ("profiles", "expected"),
    [
        ([{"id": "pid1", "name": "P-renamed"}], "passed"),
        ([{"id": "other", "name": "P-renamed"}], "failed"),
        ([{"id": "pid1", "name": "P"}], "failed"),
    ],
)
def test_profile_renamed_requires_the_renamed_name_and_matching_id(harness: Any, profiles: list, expected: str):
    status, _, _, rest = asyncio.run(
        harness._verify_step(_FakeClient(profiles), _targets(harness), "pid1", _step(harness, "profile_renamed"))
    )
    assert status == expected
    assert rest["verified_renamed"] is (expected == "passed")


@pytest.mark.parametrize(
    ("by_path", "expected", "verdict"),
    [
        (
            {
                "/profiles/pid1": {"status": 404, "ok": False, "body": {}},
            },
            "passed",
            "absent",
        ),
        (
            {
                "/profiles/pid1": {"status": 200, "ok": True, "body": {"data": {"id": "pid1", "name": "P"}}},
            },
            "failed",
            "present",
        ),
        (
            {
                "/profiles/pid1": {"status": 503, "ok": False, "body": "boom"},
            },
            "failed",
            "indeterminate",
        ),
    ],
)
def test_profile_gone_requires_a_404_and_a_clean_listing(harness: Any, by_path: dict, expected: str, verdict: str):
    client = _FakeClient(by_path=by_path)
    status, err, _, rest = asyncio.run(
        harness._verify_step(client, _targets(harness), "pid1", _step(harness, "profile_gone"))
    )
    assert status == expected
    assert rest["verified_gone"] is (expected == "passed")
    assert verdict in rest["verdict"]
    if expected == "failed":
        assert "not confirmed deleted" in err
    assert client.deleted == []


@pytest.mark.parametrize("ok", [True, False])
def test_settings_read_reports_the_rest_read(harness: Any, ok: bool):
    client = _FakeClient(by_path={"/profiles/pid1/security": {"status": 200 if ok else 500, "ok": ok, "body": {}}})
    step = _step(harness, "settings_read", {"cat": "security", "spec": {"path": "/security"}})
    status, err, _, rest = asyncio.run(harness._verify_step(client, _targets(harness), "pid1", step))
    assert status == ("passed" if ok else "failed")
    assert rest == {"endpoint": "GET /profiles/pid1/security", "rest_status": 200 if ok else 500}
    if not ok:
        assert "REST GET settings/security not ok" in err


@pytest.mark.parametrize(
    ("body", "ok", "expected"),
    [
        ({"data": {"threatIntelligenceFeeds": True}}, True, "passed"),
        ({"threatIntelligenceFeeds": True}, True, "passed"),
        ({"data": {"threatIntelligenceFeeds": False}}, True, "failed"),
        ({"data": {}}, True, "failed"),
        ({"data": {"threatIntelligenceFeeds": True}}, False, "failed"),
    ],
)
def test_settings_update_matches_expected_fields(harness: Any, body: dict, ok: bool, expected: str):
    status_code = 200 if ok else 500
    client = _FakeClient(by_path={"/profiles/pid1/security": {"status": status_code, "ok": ok, "body": body}})
    step = _step(
        harness,
        "settings_update",
        {"cat": "security", "spec": {"path": "/security", "assert": {"threatIntelligenceFeeds": True}}},
    )
    status, _, _, rest = asyncio.run(harness._verify_step(client, _targets(harness), "pid1", step))
    assert status == expected
    assert rest["verified"] is (expected == "passed")


@pytest.mark.parametrize("ok", [True, False])
def test_list_read_reports_the_rest_read(harness: Any, ok: bool):
    client = _FakeClient(by_path={"/profiles/pid1/denylist": {"status": 200 if ok else 500, "ok": ok, "body": {}}})
    step = _step(harness, "list_read", {"name": "denylist", "spec": {"path": "/denylist"}})
    status, _, _, rest = asyncio.run(harness._verify_step(client, _targets(harness), "pid1", step))
    assert status == ("passed" if ok else "failed")
    assert rest == {"endpoint": "GET /profiles/pid1/denylist", "rest_status": 200 if ok else 500}


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([{"id": "a.example.com"}, {"id": "b.example.com"}], "passed"),
        ([{"id": "a.example.com"}], "failed"),
    ],
)
def test_list_replace_requires_all_expected_entries(harness: Any, rows: Any, expected: str):
    client = _FakeClient(by_path={"/profiles/pid1/denylist": {"status": 200, "ok": True, "body": {"data": rows}}})
    step = _step(
        harness,
        "list_replace",
        {"name": "denylist", "spec": {"path": "/denylist"}, "values": ["a.example.com", "b.example.com"]},
    )
    status, err, _, rest = asyncio.run(harness._verify_step(client, _targets(harness), "pid1", step))
    assert status == expected
    assert rest["verified"] is (expected == "passed")
    if expected == "failed":
        assert "does not contain" in err


def test_list_add_checks_only_this_steps_entry(harness: Any):
    """An earlier failed replace does not cascade into the add verdict."""
    client = _FakeClient(
        by_path={"/profiles/pid1/denylist": {"status": 200, "ok": True, "body": {"data": [{"id": "new.example.com"}]}}}
    )
    step = _step(
        harness,
        "list_add",
        {
            "name": "denylist",
            "spec": {"path": "/denylist"},
            "values": ["missing.example.com"],
            "added": "new.example.com",
        },
    )
    status, _, _, rest = asyncio.run(harness._verify_step(client, _targets(harness), "pid1", step))
    assert status == "passed" and rest["verified"] is True

    missing = _FakeClient(by_path={"/profiles/pid1/denylist": {"status": 200, "ok": True, "body": {"data": []}}})
    status, err, _, rest = asyncio.run(harness._verify_step(missing, _targets(harness), "pid1", step))
    assert status == "failed" and rest["verified"] is False
    assert err == "list denylist does not contain the entry this step asked to add: 'new.example.com'"


@pytest.mark.parametrize(
    ("response", "expected", "verdict"),
    [
        ({"status": 200, "ok": True, "body": {"data": []}}, "passed", "absent"),
        (
            {"status": 200, "ok": True, "body": {"data": [{"id": "new.example.com"}]}},
            "failed",
            "present",
        ),
        ({"status": 503, "ok": False, "body": "boom"}, "failed", "indeterminate"),
    ],
)
def test_list_remove_added_checks_only_the_added_entry(harness: Any, response: dict, expected: str, verdict: str):
    client = _FakeClient(by_path={"/profiles/pid1/denylist": response})
    step = _step(
        harness,
        "list_remove_added",
        {"name": "denylist", "spec": {"path": "/denylist"}, "added": "new.example.com"},
    )
    status, _, _, rest = asyncio.run(harness._verify_step(client, _targets(harness), "pid1", step))
    assert status == expected
    assert rest["verified_absent"] is (expected == "passed")
    assert verdict in rest["verdict"]


@pytest.mark.parametrize("ok", [True, False])
def test_rewrite_list_reports_the_rest_read(harness: Any, ok: bool):
    client = _FakeClient(by_path={"/profiles/pid1/rewrites": {"status": 200 if ok else 500, "ok": ok, "body": {}}})
    status, _, _, rest = asyncio.run(
        harness._verify_step(client, _targets(harness), "pid1", _step(harness, "rewrite_list"))
    )
    assert status == ("passed" if ok else "failed")
    assert rest == {"endpoint": "GET /profiles/pid1/rewrites", "rest_status": 200 if ok else 500}


@pytest.mark.parametrize(
    ("rows", "expected"),
    [([{"name": "a.example.com", "content": "1.2.3.4"}], "passed"), ([], "failed")],
)
def test_rewrite_add_checks_the_record_name(harness: Any, rows: list, expected: str):
    client = _FakeClient(by_path={"/profiles/pid1/rewrites": {"status": 200, "ok": True, "body": {"data": rows}}})
    step = _step(harness, "rewrite_add", {"record": {"name": "a.example.com", "content": "1.2.3.4"}})
    status, _, _, rest = asyncio.run(harness._verify_step(client, _targets(harness), "pid1", step))
    assert status == expected
    assert rest["verified"] is (expected == "passed")


@pytest.mark.parametrize(
    ("vdata", "path", "params"),
    [
        ({"metric": "status"}, "/profiles/pid1/analytics/status", {"from": "-1d", "to": "now"}),
        (
            {"metric": "destinations"},
            "/profiles/pid1/analytics/destinations",
            {"from": "-1d", "to": "now", "type": "countries"},
        ),
        (
            {"metric": "status", "series": True},
            "/profiles/pid1/analytics/status;series",
            {"from": "-1d", "to": "now", "interval": 3600},
        ),
    ],
)
def test_analytics_queries_the_metric_with_expected_params(harness: Any, vdata: dict, path: str, params: dict):
    body_data = [{"queries": [3, 5]}] if vdata.get("series") else []
    client = _FakeClient(by_path={path: {"status": 200, "ok": True, "body": {"data": body_data}}})
    status, _, _, rest = asyncio.run(
        harness._verify_step(client, _targets(harness), "pid1", _step(harness, "analytics", vdata))
    )
    assert status == "passed"
    assert client.got == [(path, params)]
    assert rest["endpoint"] == f"GET {path}" and rest["params"] == params


def test_analytics_failure_reports_not_ok(harness: Any):
    client = _FakeClient(by_path={"/profiles/pid1/analytics/status": {"status": 429, "ok": False, "body": {}}})
    status, err, _, rest = asyncio.run(
        harness._verify_step(client, _targets(harness), "pid1", _step(harness, "analytics", {"metric": "status"}))
    )
    assert status == "failed" and "analytics status not ok" in err
    assert rest["rest_status"] == 429


def test_tool_ok_passes_without_a_rest_call(harness: Any):
    client = _FakeClient()
    status, err, reason, rest = asyncio.run(
        harness._verify_step(client, _targets(harness), "pid1", _step(harness, "tool_ok"))
    )
    assert (status, err, reason) == ("passed", "", "")
    assert "call log" in rest["note"]
    assert client.got == [] and client.deleted == []


@pytest.mark.parametrize("name", ["plots", "dashboard"])
@pytest.mark.parametrize("body", [{"data": [{"count": 3}]}, {"queries": 5}])
def test_plot_verifiers_pass_when_query_history_exists(harness: Any, monkeypatch: Any, name: str, body: dict):
    monkeypatch.delenv("NEXTDNS_PLOT_PROFILE", raising=False)
    client = _FakeClient(by_path={"/profiles/pid1/analytics/status": {"status": 200, "ok": True, "body": body}})
    status, _, _, rest = asyncio.run(harness._verify_step(client, _targets(harness), "pid1", _step(harness, name)))
    assert status == "passed"
    assert rest == {
        "has_data": True,
        "endpoint": "GET /profiles/pid1/analytics/status",
        "note": "view generation verified by the server call log",
    }


def test_plot_verifier_reads_the_configured_plot_profile(harness: Any, monkeypatch: Any):
    monkeypatch.setenv("NEXTDNS_PLOT_PROFILE", "ambient-must-not-read")
    client = _FakeClient(
        by_path={"/profiles/plotpid/analytics/status": {"status": 200, "ok": True, "body": {"queries": 2}}},
        plot_profile="plotpid",
    )
    status, _, _, rest = asyncio.run(harness._verify_step(client, _targets(harness), "pid1", _step(harness, "plots")))
    assert status == "passed" and rest["endpoint"] == "GET /profiles/plotpid/analytics/status"


@pytest.mark.parametrize("ok", [True, False])
def test_logs_get_reads_ten_recent_logs(harness: Any, ok: bool):
    client = _FakeClient(by_path={"/profiles/pid1/logs": {"status": 200 if ok else 500, "ok": ok, "body": {}}})
    status, _, _, rest = asyncio.run(
        harness._verify_step(client, _targets(harness), "pid1", _step(harness, "logs_get"))
    )
    assert status == ("passed" if ok else "failed")
    assert client.got == [("/profiles/pid1/logs", {"limit": 10})]
    assert rest == {"endpoint": "GET /profiles/pid1/logs", "rest_status": 200 if ok else 500}


def test_logs_download_passes_with_retained_logs_on_the_target_profile(harness: Any, monkeypatch: Any):
    monkeypatch.delenv("NEXTDNS_PLOT_PROFILE", raising=False)
    client = _FakeClient(
        by_path={
            "/profiles/pid1/logs": {
                "status": 200,
                "ok": True,
                "body": {
                    "data": [
                        {
                            "device": {"id": "device-1", "name": "device-1"},
                            "domain": "example.com",
                            "root": "example.com",
                            "type": "A",
                            "status": "allowed",
                            "timestamp": "2026-01-01T00:00:00Z",
                        }
                    ]
                },
            }
        }
    )
    status, _, _, rest = asyncio.run(
        harness._verify_step(client, _targets(harness), "pid1", _step(harness, "logs_download"))
    )
    assert status == "passed" and rest["has_logs"] is True
    assert rest["endpoint"] == "GET /profiles/pid1/logs"


def test_logs_clear_reads_back_cleared_state(harness: Any):
    # Read-back only: the verifier confirms the cleared state with a GET and
    # never issues its own DELETE, so the step cannot pass on the verifier's
    # own write.
    client = _FakeClient(by_path={"/profiles/pid1/logs": {"status": 200, "ok": True, "body": {"data": []}}})
    status, _, _, rest = asyncio.run(
        harness._verify_step(client, _targets(harness), "pid1", _step(harness, "logs_clear"))
    )
    assert status == "passed" and rest["verified_cleared"] is True
    assert client.got == [("/profiles/pid1/logs", {"limit": 10})]
    assert client.deleted == []
    assert rest["endpoint"] == "GET /profiles/pid1/logs"
