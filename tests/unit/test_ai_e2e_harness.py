"""Unit tests for the pure (network-free) helpers of the E2E harness.

These tests exercise the result classification, report aggregation, and REST
read-back helpers without touching the network or the live MCP server. The
harness is imported as ``scripts.ai_e2e_harness`` through the ``harness`` fixture.
Measurement tests live in ``test_ai_e2e_measure.py``, secret
handling and protection probes in ``test_ai_e2e_safety.py``, the step
machinery in ``test_ai_e2e_steps.py``, and the run lifecycle in
``test_ai_e2e_run.py``.

SPDX-License-Identifier: MIT
"""

import json
import os
import re
import sys

import pytest

from scripts import (
    ai_e2e_checklist,
    ai_e2e_cli,
    ai_e2e_config,
    ai_e2e_feedback,
    ai_e2e_measure,
    ai_e2e_reporting,
    ai_e2e_run,
    ai_e2e_verify,
)
from scripts import ai_e2e_run as run_mod
from tests.unit._ai_e2e_support import install_probe_httpx_stub


@pytest.fixture(autouse=True)
def _stub_probe_httpx(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake the profile-protection probe's HTTP answer for the whole module."""
    install_probe_httpx_stub(monkeypatch)


class TestCheckFromCall:
    def test_passed_on_clean_structured_payload(self, harness):
        r = harness.check_from_call(
            "c1",
            "lists",
            "desc",
            mcp_tool="getDenylist",
            mcp_response={"structured": {"data": []}, "is_error": False},
        )
        assert r.status == "passed"
        assert r.id == "c1" and r.section == "lists" and r.mcp_tool == "getDenylist"

    def test_failed_on_tool_exception(self, harness):
        r = harness.check_from_call(
            "c1",
            "x",
            "d",
            mcp_response={"_tool_error": "boom", "_tool_error_type": "RuntimeError"},
        )
        assert r.status == "failed"
        assert "RuntimeError" in r.error and "boom" in r.error

    def test_failed_on_error_body(self, harness):
        r = harness.check_from_call(
            "c1",
            "x",
            "d",
            mcp_response={"structured": {"error": "Write access denied"}, "is_error": False},
        )
        assert r.status == "failed"
        assert "Write access denied" in r.error

    def test_failed_on_raised_http_error(self, harness):
        r = harness.check_from_call(
            "c1",
            "x",
            "d",
            mcp_response={"structured": None, "is_error": True, "text": "HTTP error 403 ..."},
        )
        assert r.status == "failed"
        assert "raised" in r.error.lower()

    def test_skipped_on_skip_reason(self, harness):
        r = harness.check_from_call(
            "c1",
            "x",
            "d",
            mcp_response={"structured": {"skip_reason": "no query history"}, "is_error": False},
        )
        assert r.status == "skipped"
        assert "no query history" in r.reason

    def test_skipped_on_unsupported_structured(self, harness):
        r = harness.check_from_call(
            "c1",
            "x",
            "d",
            mcp_response={
                "structured": {"unsupported": True, "detail": "this operation is not available"},
                "is_error": False,
            },
        )
        assert r.status == "skipped"
        assert "not available" in r.reason

    def test_carries_request_and_response(self, harness):
        req = {"list_type": "allowlist", "operation": "add", "entry": "a.com"}
        resp = {"structured": {"data": []}, "is_error": False}
        r = harness.check_from_call(
            "c1",
            "lists",
            "d",
            mcp_tool="getDenylist",
            mcp_request=req,
            mcp_response=resp,
            rest_verification={"verified": True},
            duration_ms=12,
        )
        assert r.mcp_request == req
        assert r.mcp_response is resp
        assert r.rest_verification == {"verified": True}
        assert r.duration_ms == 12
        d = r.to_dict()
        assert d["id"] == "c1" and d["status"] == "passed" and d["duration_ms"] == 12


class TestDetectors:
    def test_extract_tool_error(self, harness):
        assert harness._extract_tool_error({"_tool_error": "x", "_tool_error_type": "E"}) is not None
        assert harness._extract_tool_error({"structured": {}}) is None
        assert harness._extract_tool_error("not a dict") is None

    def test_structured(self, harness):
        assert harness._structured({"structured": 5}) == 5
        assert harness._structured({"nope": 1}) is None
        assert harness._structured(None) is None

    def test_is_error_body(self, harness):
        assert harness._is_error_body({"structured": {"error": "x"}})
        assert not harness._is_error_body({"structured": {"error": ""}})
        assert not harness._is_error_body({"structured": {"data": []}})

    def test_error_body_text(self, harness):
        assert harness._error_body_text({"structured": {"error": "denied"}}) == "denied"
        assert harness._error_body_text({"structured": "raw"}) == "raw"

    def test_is_skip(self, harness):
        assert harness._is_skip({"structured": {"skip_reason": "r"}})
        assert harness._is_skip({"structured": {"skipped": True}})
        assert not harness._is_skip({"structured": {"data": []}})

    def test_is_not_supported(self, harness):
        assert harness._is_not_supported({"structured": {"unsupported": True}})
        assert harness._is_not_supported({"structured": {"detail": "unsupported thing"}})
        assert harness._is_not_supported({"is_error": True, "text": "Unsupported feature"})
        assert not harness._is_not_supported({"structured": {"data": []}})

    def test_skip_reason(self, harness):
        assert harness._skip_reason({"structured": {"skip_reason": "r"}}) == "r"
        assert harness._skip_reason({"structured": {"skipped": True, "reason": "x"}}) == "x"
        assert harness._skip_reason({"structured": {"unsupported": True, "detail": "d"}}) == "d"

    def test_not_supported_reason(self, harness):
        assert harness._not_supported_reason({"structured": {"detail": "d"}}) == "d"
        assert harness._not_supported_reason({"structured": {"unsupported": True}}) == "unsupported"

    def test_is_raised_error(self, harness):
        assert harness._is_raised_error({"is_error": True, "text": "boom"})
        assert not harness._is_raised_error({"is_error": False, "text": "ok"})
        assert not harness._is_raised_error({"is_error": True, "text": ""})
        assert not harness._is_raised_error("not a dict")

    def test_raised_error_text_truncates(self, harness):
        assert harness._raised_error_text({"text": "x" * 600}) == "x" * 500
        assert harness._raised_error_text("not a dict") == ""


class TestRestHelpers:
    def test_resp_status(self, harness):
        assert harness._resp_status({"status": 200}) == 200
        assert harness._resp_status("x") is None

    def test_verify_settings_assert_match_toplevel(self, harness):
        assert harness._verify_settings_assert({"ok": True, "body": {"web3": True}}, {"web3": True})

    def test_verify_settings_assert_match_nested(self, harness):
        assert harness._verify_settings_assert({"ok": True, "body": {"data": {"web3": True}}}, {"web3": True})

    def test_verify_settings_assert_multi(self, harness):
        body = {"ecs": True, "cacheBoost": True}
        assert harness._verify_settings_assert({"ok": True, "body": body}, {"ecs": True, "cacheBoost": True})

    def test_verify_settings_assert_mismatch(self, harness):
        assert not harness._verify_settings_assert({"ok": True, "body": {"ecs": False}}, {"ecs": True})

    def test_verify_settings_assert_bad_response(self, harness):
        assert not harness._verify_settings_assert({"ok": False, "body": {}}, {"web3": True})
        assert not harness._verify_settings_assert({"ok": True, "body": "str"}, {"web3": True})

    def test_list_values(self, harness):
        tag = "abc"
        assert harness._list_values("allowlist", tag) == [f"ai-e2e-allow-{tag}.example.com"]
        assert harness._list_values("denylist", tag) == [f"ai-e2e-deny-{tag}.example.com"]
        assert harness._list_values("privacy_blocklists", tag) == ["nextdns-recommended"]
        assert harness._list_values("privacy_natives", tag) == ["alexa"]
        assert harness._list_values("security_tlds", tag) == ["zip"]
        assert harness._list_values("parental_categories", tag) == ["gambling"]
        assert harness._list_values("parental_services", tag) == ["tiktok"]
        with pytest.raises(ValueError):
            harness._list_values("nope", tag)

    def test_list_added(self, harness):
        assert harness._list_added("allowlist", "abc") == "ai-e2e-allowlist-add-abc.example.com"
        assert harness._list_added("denylist", "abc") == "ai-e2e-denylist-add-abc.example.com"
        assert harness._list_added("security_tlds", "abc") is None

    def test_list_contains(self, harness):
        resp = {"ok": True, "body": {"data": [{"id": "a.com", "active": True}]}}
        assert harness._list_contains(resp, ["a.com"])
        assert not harness._list_contains(resp, ["b.com"])
        assert not harness._list_contains({"ok": False, "body": {}}, ["a.com"])

    def test_list_absent(self, harness):
        resp = {"ok": True, "body": {"data": [{"id": "a.com"}]}}
        assert harness._list_absent(resp, ["b.com"]) == (True, harness.ABSENT)
        assert harness._list_absent(resp, ["a.com"]) == (False, harness.PRESENT)
        # A failed read proves nothing: a 503 used to be reported as absence
        # and made a passing deletion out of a cleanup nobody observed.
        absent, verdict = harness._list_absent({"ok": False, "status": 503}, ["a.com"])
        assert absent is False
        assert verdict.startswith(harness.INDETERMINATE)
        # A malformed body proves nothing either; a 404 on the collection is the
        # strongest absence the API offers.
        assert harness._list_absent({"ok": True, "body": "not-a-list"}, ["a.com"])[0] is False
        assert harness._list_absent({"ok": False, "status": 404}, ["a.com"]) == (True, harness.ABSENT)

    def test_entry_ids(self, harness):
        resp = {"ok": True, "body": {"data": [{"id": "a"}, {"id": "b"}, {"x": 1}]}}
        assert harness._entry_ids(resp) == ["a", "b"]
        assert harness._entry_ids({"ok": False}) == []
        assert harness._entry_ids({"ok": True, "body": "str"}) == []

    def test_rewrites_contains(self, harness):
        resp = {"ok": True, "body": {"data": [{"name": "a.com", "content": "1.2.3.4"}]}}
        assert harness._rewrites_contains(resp, ["a.com"])
        assert not harness._rewrites_contains(resp, ["b.com"])
        assert not harness._rewrites_contains({"ok": False, "body": {}}, ["a.com"])

    def test_analytics_has_data_positive(self, harness):
        assert harness._analytics_has_data({"ok": True, "body": {"queries": 42}})
        assert harness._analytics_has_data({"ok": True, "body": {"data": [{"k": 1}]}})
        assert harness._analytics_has_data({"ok": True, "body": {"total": 3}})

    def test_analytics_has_data_negative(self, harness):
        assert not harness._analytics_has_data({"ok": True, "body": {"queries": 0}})
        assert not harness._analytics_has_data({"ok": True, "body": {"data": [{"k": 0}]}})
        assert not harness._analytics_has_data({"ok": True, "body": {"data": [{"queries": True}]}})
        assert not harness._analytics_has_data({"ok": True, "body": {"queries": True}})
        assert not harness._analytics_has_data({"ok": True, "body": {"data": [{"queries": "1"}]}})
        assert not harness._analytics_has_data("x")

    def test_random_tag_and_profile_name(self, harness):
        tag = harness._random_tag(5)
        assert tag.startswith("e2eh") and len(tag) == 9
        name = harness.make_profile_name()
        assert name.startswith("TEST_PROFILE_")

        assert re.fullmatch(r"TEST_PROFILE_\d{8}_[0-9a-f]{8}", name) is not None
        # The name is run-unique WITHIN a process (two resolutions must agree)
        # and differs BETWEEN processes: that is what scopes destructive
        # harness cleanup to what the run proved it created.
        assert harness.make_profile_name() == name
        import subprocess

        other = subprocess.run(
            [sys.executable, "-c", "from scripts.ai_e2e_common import make_profile_name; print(make_profile_name())"],
            check=True,
            capture_output=True,
            text=True,
            cwd=os.path.dirname(harness.__file__).removesuffix("/scripts"),
        ).stdout.strip()
        assert other != name

    def test_list_specs_shape(self, harness):
        assert len(harness._LIST_SPECS) == 7
        names = [s["name"] for s in harness._LIST_SPECS]
        assert names == [
            "allowlist",
            "denylist",
            "privacy_blocklists",
            "privacy_natives",
            "security_tlds",
            "parental_categories",
            "parental_services",
        ]
        updatable = {s["name"] for s in harness._LIST_SPECS if s.get("updatable")}
        assert updatable == {"allowlist", "denylist", "parental_categories", "parental_services"}
        bl = next(s for s in harness._LIST_SPECS if s["name"] == "privacy_blocklists")
        assert bl.get("restore") == "nextdns-recommended"

    def test_metric_lists(self, harness):
        assert len(harness.AGGREGATE_METRICS) == 11
        assert "domains" in harness.AGGREGATE_METRICS and "destinations" in harness.AGGREGATE_METRICS
        assert len(harness.SERIES_METRICS) == 10
        assert "domains" not in harness.SERIES_METRICS
        assert len(harness.PLOT_METRICS) == 9
        assert set(harness.PLOT_METRICS) == set(harness.SERIES_METRICS) - {"destinations"}


class TestReport:
    def _report(self, harness, statuses):
        rep = harness.Report(started_at=0.0, api_key_present=True)
        for i, st in enumerate(statuses):
            rep.results.append(harness.CheckResult(id=f"c{i}", section="s", description="d", status=st))
        return rep

    def test_counts(self, harness):
        rep = self._report(harness, ["passed", "skipped", "failed", "passed"])
        assert rep.passed == 2 and rep.skipped == 1 and rep.failed == 1 and rep.total == 4
        assert rep.verdict == "FAIL"

    def test_verdict_pass_when_no_failures(self, harness):
        rep = self._report(harness, ["passed", "skipped"])
        assert rep.verdict == "PASS"

    def test_summary_shape(self, harness):
        rep = self._report(harness, ["passed", "skipped", "failed"])
        rep.profile_id = "abc123"
        rep.profile_name = "Home"
        rep.finished_at = 1.5
        s = rep.summary()
        assert s["verdict"] == "FAIL"
        assert s["profile_id"] == "abc123"
        assert s["total"] == 3
        assert s["duration_ms"] == int(1.5 * 1000)

    def test_check_result_to_dict_keys(self, harness):
        r = harness.CheckResult(id="x", section="y", description="z", status="passed")
        d = r.to_dict()
        for key in (
            "id",
            "section",
            "description",
            "status",
            "mcp_tool",
            "mcp_request",
            "mcp_response",
            "rest_verification",
            "reason",
            "error",
            "duration_ms",
        ):
            assert key in d


class TestEnvAndRender:
    def test_render_text_report(self, harness):
        rep = harness.Report(started_at=0.0, api_key_present=True)
        rep.results.append(harness.CheckResult(id="a", section="s", description="d", status="passed"))
        rep.results.append(harness.CheckResult(id="b", section="s", description="d", status="failed", error="boom"))
        rep.results.append(harness.CheckResult(id="c", section="s", description="d", status="skipped", reason="why"))
        rep.finished_at = 1.0
        out = harness.render_text_report(rep)
        assert "VERDICT : FAIL" in out
        assert "[PASS] a" in out and "[FAIL] b" in out and "[SKIP] c" in out
        assert "error: boom" in out and "reason: why" in out

    def test_write_report_stdout(self, harness, capsys):
        rep = self._mk(harness)
        harness.write_report(rep, "-")
        out = capsys.readouterr().out
        assert '"summary"' in out
        assert '"passed"' in out

    def test_write_report_file(self, harness, tmp_path):
        rep = self._mk(harness)
        p = tmp_path / "sub" / "rep.jsonl"
        harness.write_report(rep, str(p))
        lines = p.read_text().strip().splitlines()
        assert lines[-1].startswith('{"summary"')
        assert json.loads(lines[0])["id"] == "a"

    def test_write_skip_report(self, harness, tmp_path):
        p = tmp_path / "skip.jsonl"
        harness.write_skip_report(str(p))
        assert json.loads(p.read_text())["verdict"] == "SKIP"

    @staticmethod
    def _mk(harness):
        rep = harness.Report(started_at=0.0, api_key_present=True, finished_at=0.1)
        rep.results.append(harness.CheckResult(id="a", section="s", description="d", status="passed"))
        return rep

    def test_section_definitions_cover_checklist(self, harness):
        for key in ("profiles", "settings", "lists", "rewrites", "analytics", "doh", "logs", "plots", "dashboard"):
            assert key in harness.SECTIONS

    def test_settings_categories_seven(self, harness):
        assert len(harness.SETTINGS_CATEGORIES) == 7
        for cat, spec in harness.SETTINGS_CATEGORIES.items():
            for field in ("path", "set", "assert", "restore", "assert_restore"):
                assert field in spec, f"{cat} missing {field}"
        assert harness.SETTINGS_CATEGORIES["general"]["path"] == "/settings"
        assert harness.SETTINGS_CATEGORIES["blockpage"]["path"] == "/settings/blockPage"


class TestParseActorEvents:
    def test_opencode_tool_use_events(self, harness):
        lines = [
            json.dumps({"type": "step_start", "part": {"type": "step-start"}}),
            json.dumps(
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "nextdns_getProfile",
                        "state": {"status": "completed", "input": {"operation": "list"}, "output": "ok"},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "execute",
                        "state": {
                            "status": "completed",
                            "input": {"code": 'await tools.nextdns["getAnalyticsStatus"]({ metric: "status" })'},
                            "output": "{}",
                        },
                    },
                }
            ),
            json.dumps({"type": "text", "part": {"text": "All done."}}),
        ]
        calls, final = harness.parse_actor_events(lines)
        assert len(calls) == 2
        assert calls[0].name == "getProfile" and calls[0].ok
        assert calls[0].args == {"operation": "list"}
        assert calls[1].name == "getAnalyticsStatus"
        assert final == "All done."

    def test_execute_wrapper_dot_form(self, harness):
        lines = [
            json.dumps(
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "execute",
                        "state": {
                            "status": "completed",
                            "input": {"code": "const r = await tools.nextdns.getProfile({ operation: 'create' });"},
                            "output": "{}",
                        },
                    },
                }
            ),
        ]
        calls, _ = harness.parse_actor_events(lines)
        assert calls[0].name == "getProfile"

    def test_execute_wrapper_without_mcp_reference(self, harness):
        lines = [
            json.dumps(
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "execute",
                        "state": {"status": "completed", "input": {"code": "const x = 1"}, "output": "1"},
                    },
                }
            ),
        ]
        calls, _ = harness.parse_actor_events(lines)
        assert calls[0].name == "execute"

    def test_error_state_marks_call_failed(self, harness):
        lines = [
            json.dumps(
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "nextdns_dohLookup",
                        "state": {"status": "error", "input": {"domain": "example.com"}, "output": "boom"},
                    },
                }
            ),
        ]
        calls, _ = harness.parse_actor_events(lines)
        assert calls[0].name == "dohLookup"
        assert not calls[0].ok

    def test_claude_stream_json_events(self, harness):
        lines = [
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "Working on it."},
                            {
                                "type": "tool_use",
                                "name": "mcp__nextdns__getProfile",
                                "input": {"operation": "create", "name": "P"},
                            },
                        ],
                    },
                }
            ),
            json.dumps({"type": "result", "result": "Done creating the profile."}),
        ]
        calls, final = harness.parse_actor_events(lines)
        assert len(calls) == 1 and calls[0].name == "mcp__nextdns__getProfile"
        assert calls[0].args == {"operation": "create", "name": "P"}
        assert final == "Done creating the profile."

    def test_ignores_non_event_and_bad_json_lines(self, harness):
        lines = [
            "",
            "not json",
            json.dumps({"type": "step_finish"}),
            json.dumps(
                {"type": "tool_use", "part": {"tool": "nextdns_plotAnalytics", "state": {"status": "completed"}}}
            ),
        ]
        calls, _ = harness.parse_actor_events(lines)
        assert len(calls) == 1 and calls[0].name == "plotAnalytics"

    def test_malformed_tool_state_keeps_the_outage_signal(self, harness):
        """A malformed state must raise, not become a completed phantom call.

        An ``{"type": "error"}`` line naming a missing provider model alone is
        retryable and reads as an outage. Coercing a present-but-non-object
        ``state`` into ``{}`` recorded a successful listProfiles call after
        that error, hiding both signals — the baseline raised on the event.
        """
        error_line = json.dumps(
            {
                "type": "error",
                "error": {"message": "Function id 'x': Specified function in account 'X' is not found"},
            }
        )
        malformed = json.dumps({"type": "tool_use", "part": {"tool": "nextdns_listProfiles", "state": "partial"}})
        with pytest.raises(AttributeError):
            harness.parse_actor_events([error_line, malformed])

        run = harness.ActorRun(command=["x"], raw_lines=[error_line], exit_code=1)
        blob = " ".join(harness._extract_error_events(run)).lower()
        assert harness._transient_actor_failure(run, blob) == (
            "provider-unavailable",
            "model provider is not serving this model",
        )
        assert harness._provider_outage(run) is True

    def test_empty_stream(self, harness):
        calls, final = harness.parse_actor_events([])
        assert calls == [] and final == ""


class TestHarnessConfig:
    def test_as_argv_from_list_and_string(self, harness):
        assert harness._as_argv(["opencode", "run"]) == ["opencode", "run"]
        assert harness._as_argv("opencode run --standalone") == ["opencode", "run", "--standalone"]
        assert harness._as_argv(None) == harness.DEFAULT_HARNESS_COMMAND
        assert harness._as_argv("") == harness.DEFAULT_HARNESS_COMMAND

    def test_defaults_and_server_env(self, harness, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_API_BASE", raising=False)
        monkeypatch.delenv("NEXTDNS_E2E_HARNESS_CMD", raising=False)
        monkeypatch.delenv("NEXTDNS_MCP_PYTHON", raising=False)
        cfg = harness.HarnessConfig.load(None)
        assert cfg.command[0] == "opencode"
        assert harness.PLACEHOLDER_PROMPT in cfg.command
        assert cfg.model == ""
        # the API key goes to the MCP server's env as a `{env:...}` reference,
        # never the value: this env is serialized into the actor's argv through
        # the {server_env} placeholder and the run report.
        assert cfg.server["env"]["NEXTDNS_API_KEY"] == harness.ENV_REF_API_KEY
        assert cfg.server["env"]["NEXTDNS_API_BASE"] == harness.api_base()
        assert cfg.server["args"] == ["-m", "nextdns_mcp.server"]
        assert "PYTHONPATH" in cfg.server["env"]

    def test_plot_profile_auto_protected(self, harness, monkeypatch):
        """NEXTDNS_PLOT_PROFILE is added to the server's write denylist."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_PLOT_PROFILE", "aa11aa")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        cfg = harness.HarnessConfig.load(None)
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] == "aa11aa"

    def test_plot_profile_merges_existing_protected_list(self, harness, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_PLOT_PROFILE", "aa11aa")
        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "ff66ff")
        cfg = harness.HarnessConfig.load(None)
        ids = set(cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"].split(","))
        assert ids == {"ff66ff", "aa11aa"}

    def test_plot_profile_not_duplicated_in_protected_list(self, harness, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_PLOT_PROFILE", "aa11aa")
        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "aa11aa")
        cfg = harness.HarnessConfig.load(None)
        ids = cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"].split(",")
        assert [p.lower() for p in ids].count("aa11aa") == 1

    def test_env_overrides_command_and_server(self, harness, monkeypatch):
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.setenv("NEXTDNS_E2E_HARNESS_CMD", "claude -p --mcp-config /tmp/m.json")
        monkeypatch.setenv("NEXTDNS_E2E_MODEL", "sonnet")
        monkeypatch.setenv("NEXTDNS_MCP_PYTHON", "/usr/bin/python3.14")
        monkeypatch.setenv("NEXTDNS_MCP_ARGS", "-m nextdns_mcp.server")
        cfg = harness.HarnessConfig.load(None)
        assert cfg.command == ["claude", "-p", "--mcp-config", "/tmp/m.json"]
        assert cfg.model == "sonnet"
        assert cfg.server["command"] == "/usr/bin/python3.14"
        assert cfg.server["args"] == ["-m", "nextdns_mcp.server"]

    def test_json_config_layers_over_defaults(self, harness, monkeypatch, tmp_path):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        cfg_file = tmp_path / "run.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "command": ["myharness", "--mcp", "{config_file}", "{prompt}"],
                    "model": "my-model",
                    "prompt": "custom task",
                    "timeout_s": 120,
                    "server": {"command": "/bin/x", "args": ["-m", "y"], "env": {"FOO": "bar"}},
                }
            )
        )
        cfg = harness.HarnessConfig.load(str(cfg_file))
        assert cfg.model == "my-model" and cfg.prompt == "custom task"
        assert cfg.timeout_s == 120
        assert cfg.server["command"] == "/bin/x" and cfg.server["args"] == ["-m", "y"]
        assert cfg.server["env"]["FOO"] == "bar"
        assert cfg.server["env"]["NEXTDNS_API_KEY"] == harness.ENV_REF_API_KEY

    def test_render_argv_substitutes_placeholders(self, harness):
        argv = harness.render_argv(
            ["opencode", "run", "--model", "{model}", "{prompt}"],
            {"{model}": "m1", "{prompt}": "DO THE TASK"},
        )
        assert argv == ["opencode", "run", "--model", "m1", "DO THE TASK"]

    def test_render_argv_drops_empty_flag_pair(self, harness):
        # An unset model must not leave a dangling --model flag behind.
        argv = harness.render_argv(
            ["opencode", "run", "--model", "{model}", "{prompt}"],
            {"{model}": "", "{prompt}": "DO THE TASK"},
        )
        assert argv == ["opencode", "run", "DO THE TASK"]

    def test_render_argv_drops_bare_empty_tokens(self, harness):
        argv = harness.render_argv(["harness", "{maybe_flag}", "{prompt}"], {"{maybe_flag}": "", "{prompt}": "T"})
        assert argv == ["harness", "T"]

    def test_render_argv_keeps_flag_that_is_not_a_prefix(self, harness):
        argv = harness.render_argv(
            ["harness", "{p1}", "-x", "y", "{p2}"],
            {"{p1}": "", "{p2}": "Z"},
        )
        assert argv == ["harness", "-x", "y", "Z"]

    def test_render_argv_all_placeholders(self, harness, tmp_path):
        values = {
            harness.PLACEHOLDER_PROMPT: "P",
            harness.PLACEHOLDER_MODEL: "M",
            harness.PLACEHOLDER_WORKDIR: str(tmp_path),
            harness.PLACEHOLDER_CONFIG_FILE: str(tmp_path / "opencode.json"),
            harness.PLACEHOLDER_SERVER_COMMAND: "py -m nextdns_mcp.server",
            harness.PLACEHOLDER_SERVER_ENV: '{"K": "v"}',
        }
        argv = harness.render_argv(
            ["harness", "{prompt}", "{model}", "{workdir}", "{config_file}", "{server_command}", "{server_env}"],
            values,
        )
        assert argv[0] == "harness"
        assert "P" in argv and "M" in argv
        assert str(tmp_path) in argv
        assert "py -m nextdns_mcp.server" in argv
        assert '{"K": "v"}' in argv


class TestToolEventNameResolution:
    """Tool-name extraction, including progressive-disclosure proxies."""

    def test_direct_execute_call_resolves_tool(self, harness):
        part = {
            "tool": "execute",
            "state": {"input": {"code": "await tools.nextdns.getProfile({operation: 'list'})"}},
        }
        assert harness._tool_event_name(part) == "getProfile"

    def test_call_tool_proxy_resolves_proxied_name(self, harness):
        part = {
            "tool": "execute",
            "state": {
                "input": {"code": "await tools.nextdns.call_tool({name: 'getDenylist', arguments: {operation: 'get'}})"}
            },
        }
        assert harness._tool_event_name(part) == "getDenylist"

    def test_search_tools_stays_discovery(self, harness):
        part = {"tool": "execute", "state": {"input": {"code": "await tools.nextdns.search_tools({query: 'x'})"}}}
        assert harness._tool_event_name(part) == "search_tools"

    def test_first_class_mcp_attempt_prefix_stripped(self, harness):
        part = {"tool": "tools.nextdns.search_tools", "state": {"input": {}, "status": "error"}}
        assert harness._tool_event_name(part) == "search_tools"


class TestFeedbackBlockAttempts:
    """Verbose feedback surfaces failed/unknown tool attempts (bm25 debugging)."""

    def _run(self, harness):
        run = harness.ActorRun(command=["x"])
        run.tool_calls = [
            harness.ToolCall(
                name="create_profile",
                args={"code": "tools.nextdns.create_profile(...)"},
                is_error=True,
                result_text="Unknown tool",
            ),
            harness.ToolCall(
                name="session_rename",
                args={"code": "tools.opencode.session_rename(...)"},
                is_error=True,
                result_text="no such session",
            ),
        ]
        return run

    def test_verbose_shows_attempts(self, harness):
        step = harness.Step("x", "profiles", "getProfile", "d", "p", "profile_exists")
        out = harness._feedback_block(step, self._run(harness), "failed", "err", "", {}, verbose=True)
        attempts = [ln for ln in out if ln.strip().startswith("ATTEMPT")]
        assert len(attempts) == 2
        assert any("create_profile" in ln for ln in attempts)
        assert any("session_rename" in ln for ln in attempts)

    def test_invalid_mode_flags_fall_back_to_the_ambient_catalog(self, harness):
        """A report must still render when the child env carries a bad flag.

        The server refuses to start in that case, but the per-step report is
        display-only and must not turn a reportable step into an exception.
        """
        step = harness.Step("x", "profiles", "getProfile", "d", "p", "profile_exists")
        run = harness.ActorRun(command=["x"])
        run.tool_calls = [harness.ToolCall(name="execute", args={"code": "1+1"})]
        out = harness._feedback_block(step, run, "passed", "", "", {}, env={"NEXTDNS_READ_ONLY": "maybe"}, verbose=True)
        assert any("RESULT" in ln for ln in out)

    def test_quiet_omits_attempts(self, harness):
        step = harness.Step("x", "profiles", "getProfile", "d", "p", "profile_exists")
        out = harness._feedback_block(step, self._run(harness), "failed", "err", "", {}, verbose=False)
        assert not any(ln.strip().startswith("ATTEMPT") for ln in out)

    def test_successful_non_catalog_call_does_not_crash(self, harness):
        """Regression: a *succeeded* call with a non-catalog name must not raise.

        The live crash was ``list | frozenset`` (TypeError) reached only when
        ``is_error`` was False, which the other tests short-circuited past.
        """
        step = harness.Step("x", "profiles", "getProfile", "d", "p", "profile_exists")
        run = harness.ActorRun(command=["x"])
        run.tool_calls = [
            harness.ToolCall(name="session_rename", args={"code": "tools.opencode.session_rename(...)"}),
            harness.ToolCall(name="execute", args={"code": "1+1"}),
        ]
        out = harness._feedback_block(step, run, "passed", "", "", {}, verbose=True)
        attempts = [ln for ln in out if ln.strip().startswith("ATTEMPT")]
        assert len(attempts) == 1
        assert "session_rename" in attempts[0]
        assert "not an advertised tool" in attempts[0]

    def test_discovery_calls_shown_when_no_direct_mcp_calls(self, harness):
        step = harness.Step("x", "profiles", "getProfile", "d", "p", "profile_exists")
        run = harness.ActorRun(command=["x"])
        run.tool_calls = [harness.ToolCall(name="search_tools", args={"code": "search_tools({query:'profile'})"})]
        out = harness._feedback_block(step, run, "passed", "", "", {})
        assert any("search_tools" in ln for ln in out)
        assert not any("no MCP operation observed" in ln for ln in out)

    def test_more_indicator_counts_visible_discovery_calls(self, harness):
        """Five discovery calls with no MCP operation report the one omitted call.

        The omitted count is measured against the *visible* (discovery)
        calls, not the MCP operations; counting operations alone made the
        remainder 0 - 4, so the `... more` line never appeared.
        """
        step = harness.Step("x", "profiles", "getProfile", "d", "p", "profile_exists")
        run = harness.ActorRun(command=["x"])
        run.tool_calls = [harness.ToolCall(name="search_tools", args={"query": str(i)}) for i in range(5)]
        out = harness._feedback_block(step, run, "passed", "", "", {})
        called = [ln for ln in out if "called search_tools" in ln]
        assert len(called) == 4
        assert any("... 1 more call" in ln for ln in out)

    def test_more_indicator_counts_visible_mcp_calls(self, harness):
        step = harness.Step("x", "profiles", "getProfile", "d", "p", "profile_exists")
        run = harness.ActorRun(command=["x"])
        run.tool_calls = [harness.ToolCall(name="getProfile", args={"profileid": str(i)}) for i in range(6)]
        out = harness._feedback_block(step, run, "passed", "", "", {})
        called = [ln for ln in out if "called getProfile" in ln]
        assert len(called) == 4
        assert any("... 2 more call" in ln for ln in out)


class TestMcpConfigGeneration:
    def test_write_mcp_config_renders_local_stdio_server(self, harness, tmp_path, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        cfg = harness.HarnessConfig.load(None)
        out = harness.write_mcp_config(cfg, tmp_path)
        assert out == tmp_path / "opencode.json"
        doc = json.loads(out.read_text(encoding="utf-8"))
        srv = doc["mcp"]["nextdns"]
        assert srv["type"] == "local"
        assert srv["command"][0] == cfg.server["command"]
        assert srv["command"][1:] == cfg.server["args"]
        assert srv["cwd"] == cfg.server["cwd"]
        assert srv["environment"]["NEXTDNS_API_KEY"] == "{env:NEXTDNS_API_KEY}"
        assert srv["environment"]["NEXTDNS_API_BASE"] == harness.api_base()
        assert srv["enabled"] is True

    def test_the_config_carries_no_inline_api_key(self, harness, tmp_path, monkeypatch):
        """The workdir file must never hold the real key.

        A live run showed the model reads ``opencode.json`` with opencode's
        built-in read tool; whatever this file contains reaches the model
        endpoint. The key must therefore travel only as an ``{env:...}``
        reference that opencode expands from the actor's own environment.
        """
        secret = "sk-live-secret-9f3a"
        monkeypatch.setenv("NEXTDNS_API_KEY", secret)
        cfg = harness.HarnessConfig.load(None)
        out = harness.write_mcp_config(cfg, tmp_path)
        text = out.read_text(encoding="utf-8")
        assert secret not in text
        assert json.loads(text)["mcp"]["nextdns"]["environment"]["NEXTDNS_API_KEY"] == "{env:NEXTDNS_API_KEY}"

    def test_filesystem_browsing_builtins_are_disabled(self, harness, tmp_path):
        """Nothing outside the nextdns tools may touch the workdir or network.

        A live run burned a step browsing the workdir (`read` on the directory
        listing and on this config) instead of calling the contract, and read
        the config back into model context. Browsing and fetching tools are off
        alongside the write/exec ones so the model's only move is the MCP call.
        """
        cfg = harness.HarnessConfig.load(None)
        doc = json.loads(harness.write_mcp_config(cfg, tmp_path).read_text(encoding="utf-8"))
        tools = doc["tools"]
        assert tools["nextdns*"] is True
        for name in (
            "read",
            "glob",
            "grep",
            "list",
            "webfetch",
            "shell",
            "bash",
            "write",
            "edit",
            "patch",
            "subagent",
            "task",
            "websearch",
            "search",
            "question",
            "opencode_*",
            "experimental_*",
        ):
            assert tools[name] is False

    def test_execute_is_not_disabled(self, harness, tmp_path):
        """`execute` must not be denied: on opencode 2.4.2 that hides the MCP tools.

        It was denied to stop Code Mode from reaching the workdir in JS, but
        the deny is what removed every MCP tool from the model's tool list: the
        actor then answers "I don't have access to a tool that can ..." and no
        call ever reaches the server. Measured on opencode 2.4.2 with the same
        generated config, one strong and one weak model: denied -> no tool call
        in 2/2 runs; not denied -> `nextdns_search_tools` called in 4/4, and a
        full sweep went 43/100 -> 99/100.

        The workdir stays out of reach without the deny: the JS layer still
        runs, but `fetch('file:///…')` inside it answers "fetch cannot be used
        for filesystem access". The deny is therefore not the guard it was
        added as, and on this client version it costs the whole MCP surface.
        """
        cfg = harness.HarnessConfig.load(None)
        doc = json.loads(harness.write_mcp_config(cfg, tmp_path).read_text(encoding="utf-8"))
        assert "execute" not in doc["tools"]

    def test_codemode_off_registers_the_tools_natively(self, harness, tmp_path):
        """`codemode: false` is opencode's per-server opt-out of Code Mode.

        With it the server's tools are native `nextdns_<tool>` tools rather than
        JavaScript bindings inside `execute`. Under progressive disclosure that
        is `nextdns_search_tools` and `nextdns_call_tool`, so the disclosure
        contract stays what is measured - only the client-side JS evaluation in
        front of it goes away.
        """
        cfg = harness.HarnessConfig.load(None)
        assert cfg.codemode is False
        doc = json.loads(harness.write_mcp_config(cfg, tmp_path).read_text(encoding="utf-8"))
        assert doc["mcp"]["nextdns"]["codemode"] is False

        cfg.codemode = True
        doc = json.loads(harness.write_mcp_config(cfg, tmp_path).read_text(encoding="utf-8"))
        assert doc["mcp"]["nextdns"]["codemode"] is True

    def test_the_codemode_flag_reaches_the_config(self, harness, monkeypatch, tmp_path):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        seen: dict[str, object] = {}

        async def fake_run(api_key, config):
            seen["codemode"] = config.codemode
            return harness.Report(started_at=1.0, finished_at=2.0)

        monkeypatch.setattr(run_mod, "run_harness", fake_run)
        harness.main(["--codemode", "on", "--quiet", "--report", str(tmp_path / "r.jsonl")])
        assert seen == {"codemode": True}
        seen.clear()
        harness.main(["--quiet", "--report", str(tmp_path / "r2.jsonl")])
        assert seen == {"codemode": False}

    def test_write_mcp_config_is_valid_json_schema_shaped(self, harness, tmp_path):
        cfg = harness.HarnessConfig.load(None)
        out = harness.write_mcp_config(cfg, tmp_path)
        doc = json.loads(out.read_text(encoding="utf-8"))
        assert "$schema" in doc
        assert isinstance(doc["mcp"], dict)

    def test_write_mcp_config_injects_nothing_model_facing(self, harness, tmp_path):
        """The generated config is client plumbing: no prompt text, no instructions file.

        How the server should be used is the server's own business — it publishes
        that through the MCP ``initialize`` instructions, its tool descriptions
        and its usage prompt/resource. The harness sends tasks and nothing else,
        so it cannot tell the model how to behave inside a particular agent CLI.
        """
        cfg = harness.HarnessConfig.load(None)
        out = harness.write_mcp_config(cfg, tmp_path)
        doc = json.loads(out.read_text(encoding="utf-8"))
        assert "instructions" not in doc
        assert not (tmp_path / "actor_contract.md").exists()


class TestTaskTargets:
    def test_renamed_name(self, harness):
        t = harness.TaskTargets(profile_name="AI E2E Test Profile X", tag="abc")
        assert t.renamed_name == "AI E2E Test Profile X-renamed"

    def test_list_entries_cover_all_seven_types(self, harness):
        t = harness.TaskTargets(profile_name="P", tag="abc")
        entries = t.list_entries
        assert set(entries) == {
            "allowlist",
            "denylist",
            "privacy_blocklists",
            "privacy_natives",
            "security_tlds",
            "parental_categories",
            "parental_services",
        }
        assert entries["allowlist"] == "ai-e2e-allow-abc.example.com"
        assert entries["denylist"] == "ai-e2e-deny-abc.example.com"

    def test_rewrite_targets(self, harness):
        t = harness.TaskTargets(profile_name="P", tag="abc")
        assert t.rewrite_name == "ai-e2e-a-abc.example.com"
        assert t.rewrite_content == "192.0.2.100"


class TestConsolidatedHelpers:
    """Issue #1009: the catalog tables, payload unwrappers, and selection
    helpers have one home. These pins fail if a second copy reappears."""

    def test_catalog_tables_have_one_home(self, harness):
        for name in ("_SETTINGS_OPS", "_LIST_TOOLS", "_ANALYTICS_TOOLS"):
            assert not hasattr(ai_e2e_checklist, name), f"ai_e2e_checklist re-declares {name}"
            assert getattr(harness, name) is getattr(harness.common, name)
        # The analytics tool table keys ARE the metric list; no parallel copy.
        assert harness.AGGREGATE_METRICS == list(harness.common._ANALYTICS_TOOLS)
        assert set(harness.common._SETTINGS_OPS) == set(harness.SETTINGS_CATEGORIES)

    def test_payload_unwrappers_are_shared(self, harness):
        assert ai_e2e_verify._rest_ok is harness.common._rest_ok
        assert ai_e2e_measure._rest_ok is harness.common._rest_ok
        assert ai_e2e_measure._confirmed_gone is harness.common._confirmed_gone
        for copy in (
            "_response_ok",
            "_response_data",
            "_id_from_data",
            "_read_proves_absence",
            "_provisioned_profile_id",
        ):
            assert not hasattr(ai_e2e_measure, copy), f"ai_e2e_measure re-declares {copy}"
        assert ai_e2e_verify._find_profile_or_rename is ai_e2e_measure._find_profile_or_rename

    def test_answered_profile_id_unwraps_the_envelope_once(self, harness):
        assert ai_e2e_measure._answered_profile_id({"ok": True, "body": {"data": {"id": "abc123"}}}) == "abc123"
        assert ai_e2e_measure._answered_profile_id({"ok": True, "body": {"data": {}}}) == ""
        assert ai_e2e_measure._answered_profile_id({"ok": True, "body": {"data": {"id": None}}}) == ""
        assert ai_e2e_measure._answered_profile_id({"ok": False, "body": {"data": {"id": "abc123"}}}) == ""
        assert ai_e2e_measure._answered_profile_id({"ok": True, "body": "not json"}) == ""

    def test_mcp_result_error_uses_the_shared_payload_predicate(self, harness):

        class Res:
            is_error = False

        assert ai_e2e_measure._mcp_result_error(Res(), {"error": "boom"}, "") == "boom"
        assert ai_e2e_measure._mcp_result_error(Res(), {"error": ""}, "") == ""
        assert ai_e2e_measure._mcp_result_error(Res(), {}, "text answer") == ""

    def test_presence_checks_share_the_row_keying(self, harness):
        resp = {"ok": True, "body": {"data": [{"id": "a.com"}, {"id": "b.com"}]}}
        assert harness._list_contains(resp, ["a.com", "b.com"])
        assert not harness._list_contains(resp, ["c.com"])
        assert not harness._list_contains({"ok": False, "body": {}}, ["a.com"])
        rw = {"ok": True, "body": {"data": [{"name": "x.example"}, None]}}
        assert harness._rewrites_contains(rw, ["x.example"])
        assert not hasattr(harness.common, "_row_ids"), "the twin row reader reappeared"

    def test_selection_helpers_have_one_definition(self, harness):
        assert harness._join_selection is harness.common._join_selection
        assert harness._selection_ids_text is harness.common._selection_ids_text
        for copy in ("_join_selection", "_chosen_ids"):
            assert not hasattr(ai_e2e_cli, copy), f"ai_e2e_cli re-declares {copy}"
        assert not hasattr(ai_e2e_run, "_select_reported")

    def test_join_selection_and_ids_text(self, harness):
        from types import SimpleNamespace

        assert harness._join_selection("a,b", "3-4") == "a,b,3-4"
        assert harness._join_selection("21", "") == "21"
        assert harness._join_selection("", "1-2") == "1-2"
        small = [(i, SimpleNamespace(id=f"s{i}")) for i in range(1, 4)]
        assert harness._selection_ids_text(small) == "s1, s2, s3"
        big = [(i, SimpleNamespace(id=f"s{i}")) for i in range(1, 14)]
        assert harness._selection_ids_text(big) == "s1 .. s13"

    def test_config_step_selection_joins_through_the_shared_helper(self, harness):
        cfg = ai_e2e_config.HarnessConfig(steps="2-3", start_step="10", end_step="12")
        assert cfg.step_selection(50) == "2-3,10-12"
        assert ai_e2e_config.HarnessConfig(start_step="10").step_selection(50) == "10-50"
        assert ai_e2e_config.HarnessConfig().step_selection(50) == ""

    def test_status_tag_and_synthetic_tools_are_shared(self, harness):
        from nextdns_mcp.constants import SYNTHETIC_TOOL_NAMES

        assert ai_e2e_feedback.STATUS_TAG is harness.common.STATUS_TAG
        assert not hasattr(ai_e2e_feedback, "_STATUS_TAG")
        assert not hasattr(ai_e2e_reporting, "_STATUS_ICON")
        assert ai_e2e_feedback._DISCOVERY_TOOLS == SYNTHETIC_TOOL_NAMES
        assert SYNTHETIC_TOOL_NAMES <= ai_e2e_config._BUILTIN_TOOLS

    def test_run_plot_predicate(self, harness):
        from types import SimpleNamespace

        assert ai_e2e_run._targets_plot_profile(SimpleNamespace(section="plots", id="plots.bar"))
        assert ai_e2e_run._targets_plot_profile(SimpleNamespace(section="dashboard", id="dashboard.devices"))
        assert ai_e2e_run._targets_plot_profile(SimpleNamespace(section="logs", id="logs.download"))
        assert not ai_e2e_run._targets_plot_profile(SimpleNamespace(section="logs", id="logs.get"))

    async def test_find_profile_or_rename_falls_back_to_the_renamed_name(self, harness):
        class M:
            async def find_profile(self, name):
                return {"id": "p2"} if name.endswith("-renamed") else None

        targets = harness.TaskTargets(profile_name="P", tag="t")
        assert await harness._find_profile_or_rename(M(), targets) == {"id": "p2"}
