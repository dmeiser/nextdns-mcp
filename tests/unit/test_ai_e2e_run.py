"""Unit tests for the E2E harness's run lifecycle and scratch isolation.

Covers the harness profile lifecycle, the step-range CLI, failure-mode
summaries, actor stream collection, scratch isolation and run-scoped safety
helpers, the creation-receipt gate, evidence-backed extraction, and the
never-delete id normalization. The rest of the harness suite lives in
``test_ai_e2e_harness.py``, ``test_ai_e2e_measure.py``,
``test_ai_e2e_safety.py``, and ``test_ai_e2e_steps.py``.

SPDX-License-Identifier: MIT
"""

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

from scripts import ai_e2e_run as run_mod


@pytest.fixture(autouse=True)
def _stub_probe_httpx(monkeypatch):
    """The profile-protection probe's HTTP answer is faked for the whole module.

    The probe fails closed, so an unstubbed probe would abort every config
    load in tests that set NEXTDNS_API_KEY (and would hit the real network).
    Tests that exercise probe behaviour install their own fake, which
    overrides this one.
    """

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": []}

    monkeypatch.setattr("httpx.get", lambda url, **kw: _Resp())


class _FakeClient:
    """A stand-in for MeasureClient that serves canned REST responses."""

    def __init__(self, profiles=None, by_path=None, delete_ok=True, post_result=None):
        self._profiles = profiles or []
        self._by_path = by_path or {}
        self._delete_ok = delete_ok
        self._post_result = post_result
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
        return {"status": 200, "ok": True, "body": {}}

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


class TestHarnessProfileLifecycle:
    """Targeted setup/teardown calls the MCP tool, so the server's ACLs apply."""

    class _Result:
        def __init__(self, data=None, content=None, is_error=False):
            self.data = data
            self.structured_content = data
            self.content = content or []
            self.is_error = is_error

    def _fake_client(self, h, monkeypatch, result):
        """Replace fastmcp's Client so no server is spawned; return the capture."""
        captured: dict[str, object] = {}

        class FakeClient:
            def __init__(self, transport):
                captured["transport"] = transport

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def call_tool(self, tool, arguments):
                captured["tool"] = tool
                captured["arguments"] = arguments
                return result

        monkeypatch.setattr("fastmcp.Client", FakeClient)
        return captured

    def test_provision_creates_through_the_mcp_tool(self, h, monkeypatch):

        captured = self._fake_client(h, monkeypatch, self._Result(data={"data": {"id": "abc123"}}))
        cfg = h.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY": "sk-test", "NEXTDNS_WRITABLE_PROFILES": "ALL"}
        targets = h.TaskTargets(profile_name="P", tag="t0")
        pid, note = asyncio.run(h._harness_provision_profile(cfg, targets))
        assert pid == "abc123"
        assert "createProfile" in note
        assert captured["tool"] == "createProfile"
        assert captured["arguments"] == {"name": "P"}
        assert captured["transport"].env["NEXTDNS_WRITABLE_PROFILES"] == "ALL"
        assert captured["transport"].args == ["-m", "nextdns_mcp.server"]

    def test_provision_failure_is_reported_not_raised(self, h, monkeypatch):

        self._fake_client(h, monkeypatch, self._Result(data={"error": "Write access denied"}))
        pid, note = asyncio.run(
            h._harness_provision_profile(h.HarnessConfig(), h.TaskTargets(profile_name="P", tag="t0"))
        )
        assert pid == ""
        assert "Write access denied" in note

    def test_teardown_reports_the_tool_error(self, h, monkeypatch):

        self._fake_client(h, monkeypatch, self._Result(data={"error": "notFound"}, is_error=True))
        err = asyncio.run(h._harness_delete_profile(h.HarnessConfig(), "abc123"))
        assert "notFound" in err

    def test_teardown_success_is_silent(self, h, monkeypatch):

        self._fake_client(h, monkeypatch, self._Result(data={"ok": True}))
        assert asyncio.run(h._harness_delete_profile(h.HarnessConfig(), "abc123")) == ""


class TestStepRangeCli:
    """--print-steps is how a user finds the selection terms; it needs no API key."""

    def test_print_steps_works_without_a_key(self, h, monkeypatch, capsys):
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        assert h.main(["--print-steps"]) == 0
        out = capsys.readouterr().out
        assert "Step catalog (" in out
        assert "profiles.delete" in out

    def test_bad_selection_prints_the_catalog_and_fails(self, h, monkeypatch, capsys):
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        assert h.main(["--steps", "20-21,not-a-step"]) == 2
        assert "Step catalog (" in capsys.readouterr().out

    def test_selection_flags_reach_the_config(self, h, monkeypatch, tmp_path):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        seen: dict[str, object] = {}

        async def fake_run(api_key, config):
            seen["steps"] = config.steps
            seen["start"] = config.start_step
            seen["end"] = config.end_step
            return h.Report(started_at=1.0, finished_at=2.0)

        monkeypatch.setattr(run_mod, "run_harness", fake_run)
        h.main(
            [
                "--steps",
                "20-21,profiles.delete",
                "--start-step",
                "logs.get",
                "--end-step",
                "99",
                "--quiet",
                "--report",
                str(tmp_path / "r.jsonl"),
            ]
        )
        assert seen == {"steps": "20-21,profiles.delete", "start": "logs.get", "end": "99"}

    def test_tool_search_flag_reaches_the_server_env_without_leaking_into_process_env(self, h, monkeypatch, tmp_path):
        """--tool-search used to write os.environ without restoring it."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_TOOL_SEARCH", raising=False)
        seen: dict[str, object] = {}

        async def fake_run(api_key, config):
            seen["tool_search"] = config.server["env"].get("NEXTDNS_TOOL_SEARCH")
            return h.Report(started_at=1.0, finished_at=2.0)

        monkeypatch.setattr(run_mod, "run_harness", fake_run)
        assert h.main(["--tool-search", "off", "--report", str(tmp_path / "r.jsonl"), "--quiet"]) == 0
        assert seen["tool_search"] == "off"
        assert "NEXTDNS_TOOL_SEARCH" not in os.environ

    def test_tool_search_flag_does_not_leak_on_an_early_exit(self, h, monkeypatch, capsys):
        monkeypatch.delenv("NEXTDNS_TOOL_SEARCH", raising=False)
        assert h.main(["--tool-search", "off", "--print-steps"]) == 0
        assert "Step catalog (" in capsys.readouterr().out
        assert "NEXTDNS_TOOL_SEARCH" not in os.environ

    def test_a_probe_abort_is_a_clean_error_exit(self, h, monkeypatch, capsys, tmp_path):
        """The probe aborts inside run_harness now; the CLI still exits 2 with 'error:'."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")

        def _boom(config):
            raise h.HarnessAbortError("profile-protection probe failed (boom)")

        monkeypatch.setattr(run_mod, "_profile_protection_probe", _boom)
        report_path = tmp_path / "r.jsonl"
        assert h.main(["--steps", "1", "--report", str(report_path), "--quiet"]) == 2
        captured = capsys.readouterr()
        assert "error: profile-protection probe failed (boom)" in captured.err
        assert not report_path.exists()


class TestInProcessEnvironmentIsolation:
    """A resolved plot profile belongs to one run, not to the next in-process run."""

    def test_auto_selected_plot_profile_does_not_leak_into_later_runs(self, h, monkeypatch, tmp_path):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PLOT_PROFILE", raising=False)
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        monkeypatch.setattr(run_mod, "_profile_protection_probe", lambda cfg: None)

        prompts: list[str] = []
        active: dict[str, bool] = {"first": True}

        class _FakeMeasureClient:
            def __init__(self, api_key, api_base=None, plot_profile=""):
                self.api_key = api_key
                self.api_base = api_base
                self.plot_profile = plot_profile
                self.deleted: set[str] = set()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def rest_get(self, path, params=None):
                if path == "/profiles":
                    rows = [{"id": "testpid", "name": "Test"}]
                    if active["first"]:
                        rows.append({"id": "home12", "name": "Home"})
                    return {"status": 200, "ok": True, "body": {"data": rows}}
                if path == "/profiles/testpid" and "testpid" not in self.deleted:
                    return {"status": 200, "ok": True, "body": {"data": {"id": "testpid"}}}
                if path == "/profiles/home12/analytics/status":
                    return {"status": 200, "ok": True, "body": {"data": [{"queries": 5}]}}
                return {"status": 404, "ok": False, "body": {}}

            async def rest_delete(self, path):
                self.deleted.add(path.rsplit("/", 1)[-1])
                return {"status": 200, "ok": True, "body": {}}

        async def _provision(config, targets):
            return "testpid", "provisioned"

        async def _delete(config, pid):
            return ""

        async def _actor(config, prompt, workdir, retries=0):
            prompts.append(prompt)
            return h.ActorRun(command=["fake"])

        monkeypatch.setattr(run_mod, "MeasureClient", _FakeMeasureClient)
        monkeypatch.setattr(run_mod, "_harness_provision_profile", _provision)
        monkeypatch.setattr(run_mod, "_harness_delete_profile", _delete)
        monkeypatch.setattr(run_mod, "run_actor", _actor)

        had_tmpdir = "TMPDIR" in os.environ
        old_tmpdir = os.environ.get("TMPDIR")
        try:
            first_cfg = h.HarnessConfig(steps="plots.status")
            asyncio.run(h.run_harness("sk-test", first_cfg))
            assert "home12" in prompts[-1]
            assert first_cfg.server["env"]["NEXTDNS_PLOT_PROFILE"] == "home12"
            assert "home12" in first_cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"]
            assert "NEXTDNS_PLOT_PROFILE" not in os.environ

            # A second run on the same process, against an account whose only
            # profile is the fresh test profile: it must not inherit "home12".
            active["first"] = False
            second_cfg = h.HarnessConfig(steps="plots.status")
            asyncio.run(h.run_harness("sk-test", second_cfg))
            assert "testpid" in prompts[-1]
            assert "home12" not in prompts[-1]
            assert "NEXTDNS_PLOT_PROFILE" not in second_cfg.server["env"]
            assert "NEXTDNS_PLOT_PROFILE" not in os.environ
        finally:
            if had_tmpdir:
                os.environ["TMPDIR"] = old_tmpdir  # type: ignore[index]
            else:
                os.environ.pop("TMPDIR", None)

    def test_a_run_without_plot_steps_keeps_the_measuring_client_on_the_live_profile(self, h, monkeypatch):
        """The verifiers read ``m.plot_profile``; the prompts read ``state.plot_profile``.

        ``_resolve_plot_profile`` used to return early when the selection had no
        plot/log step, so the measuring client kept whatever value was captured
        at construction. With NEXTDNS_PLOT_PROFILE declared, an explicit
        re-entry that clears it leaves the prompts targeting the test profile
        while the plot/log verifiers read the stale id.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_PLOT_PROFILE", "home12")
        monkeypatch.setattr(run_mod, "_profile_protection_probe", lambda cfg: None)

        seen: dict[str, object] = {}

        class _StubClient:
            def __init__(self, api_key, api_base=None, plot_profile=""):
                self.plot_profile = plot_profile
                seen["client"] = self

            async def __aenter__(self):
                raise _Stop

            async def __aexit__(self, *exc):
                return False

        class _Stop(Exception):
            pass

        monkeypatch.setattr(run_mod, "MeasureClient", _StubClient)
        cfg = h.HarnessConfig(steps="profiles.list")
        with pytest.raises(_Stop):
            asyncio.run(h.run_harness("sk-test", cfg))
        client = seen["client"]
        assert client.plot_profile == "home12"

        # Same state, profile cleared: the client follows the live state rather
        # than the construction-time value.
        state = run_mod._RunState(
            config=cfg,
            targets=h.TaskTargets("name", "tag"),
            report=h.Report(started_at=1.0),
            workdir=Path("."),
            call_log=Path("log"),
            step_cfg=None,
            selected=[],
            total=1,
        )
        state.plot_profile = ""
        asyncio.run(run_mod._resolve_plot_profile(state, client))
        assert client.plot_profile == "", "the verifier must not read a cleared profile"

    def test_the_run_still_resolves_a_plot_profile_after_the_probe_protected_the_account(self, h, monkeypatch):
        """The real probe protects every pre-existing profile; the plot fallback still finds one.

        Both act on the same config: if the fallback honoured the whole
        widened protected list, no account profile would be eligible and every
        plot step would skip as data-starved.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PLOT_PROFILE", raising=False)
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)

        class _Page:
            def raise_for_status(self):
                return None

            def json(self):
                return {"data": [{"id": "home12"}, {"id": "testpid"}]}

        monkeypatch.setattr("httpx.get", lambda url, **kw: _Page())
        prompts: list[str] = []

        class _FakeMeasureClient:
            def __init__(self, api_key, api_base=None, plot_profile=""):
                self.api_key = api_key
                self.plot_profile = plot_profile
                self.deleted: set[str] = set()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def rest_get(self, path, params=None):
                if path == "/profiles":
                    return {"status": 200, "ok": True, "body": {"data": [{"id": "home12"}, {"id": "testpid"}]}}
                if path == "/profiles/testpid" and "testpid" not in self.deleted:
                    return {"status": 200, "ok": True, "body": {"data": {"id": "testpid"}}}
                if path == "/profiles/home12/analytics/status":
                    return {"status": 200, "ok": True, "body": {"data": [{"queries": 5}]}}
                return {"status": 404, "ok": False, "body": {}}

            async def rest_delete(self, path):
                self.deleted.add(path.rsplit("/", 1)[-1])
                return {"status": 200, "ok": True, "body": {}}

        async def _provision(config, targets):
            return "testpid", "provisioned"

        async def _delete(config, pid):
            return ""

        async def _actor(config, prompt, workdir, retries=0):
            prompts.append(prompt)
            return h.ActorRun(command=["fake"])

        monkeypatch.setattr(run_mod, "MeasureClient", _FakeMeasureClient)
        monkeypatch.setattr(run_mod, "_harness_provision_profile", _provision)
        monkeypatch.setattr(run_mod, "_harness_delete_profile", _delete)
        monkeypatch.setattr(run_mod, "run_actor", _actor)

        cfg = h.HarnessConfig(steps="plots.status")
        asyncio.run(h.run_harness("sk-test", cfg))
        assert cfg.auto_protected == frozenset({"home12", "testpid"})
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] == "home12,testpid"
        assert "home12" in prompts[-1]

    def test_the_probe_runs_off_the_event_loop(self, h, monkeypatch):
        """A slow probe must yield the loop so other tasks keep making progress.

        In-process runs share one loop with actor I/O and wait_for step
        deadlines that count the stalled wall clock.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        state = {"probed": False}

        def _slow_probe(cfg):
            time.sleep(0.3)
            state["probed"] = True

        async def _scoped(api_key, config):
            return h.Report(started_at=1.0, finished_at=2.0)

        monkeypatch.setattr(run_mod, "_profile_protection_probe", _slow_probe)
        monkeypatch.setattr(run_mod, "run_harness_scoped", _scoped)
        ticks_before_probe: list[int] = []

        async def _ticker():
            for _ in range(4):
                await asyncio.sleep(0.02)
                if not state["probed"]:
                    ticks_before_probe.append(1)

        async def _main():
            await asyncio.gather(h.run_harness("sk-test", h.HarnessConfig()), _ticker())

        asyncio.run(_main())
        assert ticks_before_probe


class TestCliConfigOverrides:
    """CLI flags override a --config JSON only when the flag was actually given."""

    def _write_config(self, tmp_path: Path) -> Path:
        cfg_file = tmp_path / "run.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "command": ["custom-actor", "--standalone"],
                    "model": "custom/model",
                    "profile_name": "custom-profile",
                    "steps": "profiles.delete",
                    "start_step": "logs.get",
                    "end_step": "99",
                    "timeout_s": 120,
                    "step_timeout_s": 45,
                }
            ),
            encoding="utf-8",
        )
        return cfg_file

    def _capture_config(self, h, monkeypatch) -> dict[str, object]:
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        seen: dict[str, object] = {}

        async def fake_run(api_key, config):
            seen["steps"] = config.steps
            seen["start"] = config.start_step
            seen["end"] = config.end_step
            seen["timeout_s"] = config.timeout_s
            seen["step_timeout_s"] = config.step_timeout_s
            seen["command"] = config.command
            seen["model"] = config.model
            seen["profile_name"] = config.profile_name
            return h.Report(started_at=1.0, finished_at=2.0)

        monkeypatch.setattr(run_mod, "run_harness", fake_run)
        return seen

    def test_omitted_step_flags_keep_config_filters_and_zero_timeouts_apply(self, h, monkeypatch, tmp_path):
        cfg_file = self._write_config(tmp_path)
        seen = self._capture_config(h, monkeypatch)

        assert (
            h.main(
                [
                    "--config",
                    str(cfg_file),
                    "--budget",
                    "0",
                    "--step-timeout",
                    "0",
                    "--quiet",
                    "--report",
                    str(tmp_path / "r.jsonl"),
                ]
            )
            == 0
        )
        assert seen == {
            "steps": "profiles.delete",
            "start": "logs.get",
            "end": "99",
            "timeout_s": 0.0,
            "step_timeout_s": 0.0,
            "command": ["custom-actor", "--standalone"],
            "model": "custom/model",
            "profile_name": "custom-profile",
        }

    def test_partial_cli_overrides_keep_unspecified_config_fields(self, h, monkeypatch, tmp_path):
        cfg_file = self._write_config(tmp_path)
        seen = self._capture_config(h, monkeypatch)

        assert (
            h.main(
                [
                    "--config",
                    str(cfg_file),
                    "--steps",
                    "20-21",
                    "--budget",
                    "10",
                    "--quiet",
                    "--report",
                    str(tmp_path / "r.jsonl"),
                ]
            )
            == 0
        )
        assert seen == {
            "steps": "20-21",
            "start": "logs.get",
            "end": "99",
            "timeout_s": 10.0,
            "step_timeout_s": 45.0,
            "command": ["custom-actor", "--standalone"],
            "model": "custom/model",
            "profile_name": "custom-profile",
        }

    def test_empty_actor_string_flags_keep_configured_actor(self, h, monkeypatch, tmp_path):
        cfg_file = self._write_config(tmp_path)
        seen = self._capture_config(h, monkeypatch)

        assert (
            h.main(
                [
                    "--config",
                    str(cfg_file),
                    "--harness-cmd",
                    "",
                    "--model",
                    "",
                    "--profile-name",
                    "",
                    "--quiet",
                    "--report",
                    str(tmp_path / "r.jsonl"),
                ]
            )
            == 0
        )
        assert seen["command"] == ["custom-actor", "--standalone"]
        assert seen["model"] == "custom/model"
        assert seen["profile_name"] == "custom-profile"

        assert (
            h.main(
                [
                    "--config",
                    str(cfg_file),
                    "--harness-cmd",
                    "other-actor --print",
                    "--model",
                    "other/model",
                    "--profile-name",
                    "other-profile",
                    "--quiet",
                    "--report",
                    str(tmp_path / "r.jsonl"),
                ]
            )
            == 0
        )
        assert seen["command"] == ["other-actor", "--print"]
        assert seen["model"] == "other/model"
        assert seen["profile_name"] == "other-profile"

    def test_empty_step_string_flags_keep_configured_filters(self, h, monkeypatch, tmp_path, capsys):
        cfg_file = self._write_config(tmp_path)
        seen = self._capture_config(h, monkeypatch)

        assert (
            h.main(
                [
                    "--config",
                    str(cfg_file),
                    "--steps",
                    "",
                    "--start-step",
                    "",
                    "--end-step",
                    "",
                    "--quiet",
                    "--report",
                    str(tmp_path / "r.jsonl"),
                ]
            )
            == 0
        )
        assert seen["steps"] == "profiles.delete"
        assert seen["start"] == "logs.get"
        assert seen["end"] == "99"
        assert "targeted selection: 4 of 100 steps (logs.get, logs.download, logs.clear, profiles.delete)" in (
            capsys.readouterr().err
        )

    def test_merged_config_and_cli_selection_is_echoed_and_validated(self, h, monkeypatch, tmp_path, capsys):
        cfg_file = self._write_config(tmp_path)
        seen = self._capture_config(h, monkeypatch)

        assert (
            h.main(
                [
                    "--config",
                    str(cfg_file),
                    "--steps",
                    "20-21",
                    "--quiet",
                    "--report",
                    str(tmp_path / "r.jsonl"),
                ]
            )
            == 0
        )
        assert seen["steps"] == "20-21"
        assert (
            "targeted selection: 5 of 100 steps "
            "(lists.allowlist.replace, lists.allowlist.add, logs.get, logs.download, logs.clear)"
        ) in capsys.readouterr().err

        bad_cfg = tmp_path / "bad.json"
        bad_cfg.write_text(json.dumps({"steps": "not-a-step"}), encoding="utf-8")
        seen.clear()
        assert h.main(["--config", str(bad_cfg), "--quiet", "--report", str(tmp_path / "r2.jsonl")]) == 2
        assert "is not a step id" in capsys.readouterr().err
        assert seen == {}, "an invalid merged config selection must not start the run"


class TestFailureModeSummary:
    """The tuning loop fixes one failure mode at a time, so a report has to say
    which modes cost the most steps - not list 89 verdicts and leave the reader
    to group them."""

    def test_a_step_that_never_reached_the_server_is_its_own_mode(self, h):
        why = "server recorded no GET /profiles/{profile_id}/denylist call in this attempt"
        row = {
            "id": "lists.denylist.read",
            "status": "failed",
            "mcp_tool": "getDenylist",
            "error": why,
            "mcp_response": {
                "server_calls": [],
                "expected_call": {"ok": False, "why": why},
            },
        }
        modes = [mode for mode, _ in h._failure_modes(row)]
        assert modes == ["no call reached the server", "no matching call recorded"]
        # `error` repeats the transcript verdict here; counting it again would
        # overstate the mode.
        assert not [mode for mode in modes if mode.startswith("end state")]

    def test_a_stalled_step_is_not_counted_as_a_contract_miss(self, h):
        """`no call reached the server` reads like the server refused the call.

        When the harness knows the actor stalled - it retried and timed out -
        that is infrastructure noise, and grouping it with real misses sends the
        tuning loop to change the server for nothing.
        """
        why = "server recorded no PATCH /profiles/{profile_id}/denylist/{entry_id} call in this attempt"
        row = {
            "id": "lists.denylist.update",
            "status": "failed",
            "mcp_tool": "updateDenylistEntry",
            "error": why,
            "mcp_response": {
                "server_calls": [],
                "transients": ["stall: actor harness timed out after 300s"] * 2,
                "expected_call": {"ok": False, "why": why},
            },
        }
        modes = [mode for mode, _ in h._failure_modes(row)]
        assert "actor stalled without calling" in modes
        assert "no call reached the server" not in modes

    def test_repeated_rejections_in_one_step_cost_one_step(self, h):
        record = {
            "tool": "updatePrivacySettings",
            "ok": False,
            "error": (
                "ValidationError: 1 validation error for call[updatePrivacySettings]\n"
                "privacySettings\n  Missing required argument"
            ),
        }
        row = {
            "id": "settings.privacy.update",
            "status": "failed",
            "mcp_tool": "updatePrivacySettings",
            "error": "settings/privacy read-back does not match",
            "mcp_response": {"server_calls": [dict(record) for _ in range(3)], "expected_call": {"ok": True}},
        }
        modes = h._failure_modes(row)
        assert modes.count(("schema rejected argument 'privacySettings'", "updatePrivacySettings")) == 1
        assert ("end state: settings/privacy read-back does not match", "updatePrivacySettings") in modes

    def test_the_server_says_what_it_refused(self, h):
        rows = [
            (
                {
                    "tool": "removeFromDenylist",
                    "ok": False,
                    "error": (
                        "ValidationError: 1 validation error for call[removeFromDenylist]\n"
                        "entry_id\n  Missing required argument"
                    ),
                },
                "schema rejected argument 'entry_id'",
            ),
            (
                {
                    "tool": "getAnalyticsStatus",
                    "ok": False,
                    "error": "HTTP error in GET /x: Client error '400 Bad Request'",
                },
                "upstream returned 400",
            ),
        ]
        for record, expected in rows:
            row = {
                "id": "x",
                "status": "failed",
                "mcp_tool": record["tool"],
                "error": "",
                "mcp_response": {"server_calls": [record], "expected_call": {"ok": True}},
            }
            assert expected in [mode for mode, _ in h._failure_modes(row)]

    def test_the_summary_ranks_modes_and_names_the_steps(self, h, tmp_path):
        report = tmp_path / "r.jsonl"
        rows = [
            {
                "id": f"lists.item{i}.read",
                "status": "failed",
                "mcp_tool": "getDenylist",
                "error": "server recorded no GET /profiles/{profile_id}/denylist call in this attempt",
                "mcp_response": {
                    "server_calls": [],
                    "expected_call": {
                        "ok": False,
                        "why": "server recorded no GET /profiles/{profile_id}/denylist call in this attempt",
                    },
                },
            }
            for i in range(2)
        ] + [
            {
                "id": "settings.privacy.update",
                "status": "passed",
                "mcp_tool": "updatePrivacySettings",
                "error": "",
                "mcp_response": {
                    "server_calls": [{"tool": "updatePrivacySettings", "ok": True}],
                    "expected_call": {"ok": True},
                },
            }
        ]
        report.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        summary = h.summarize_reports([str(report)])
        assert "3 step(s) (1 passed, 2 failed" in summary
        line = next(ln for ln in summary.splitlines() if "no matching call recorded" in ln)
        assert line.startswith("  2  ")
        assert "lists.item0.read" in line and "lists.item1.read" in line

    def test_a_report_with_no_steps_says_so(self, h, tmp_path):
        report = tmp_path / "empty.jsonl"
        report.write_text('{"meta": "run"}\n', encoding="utf-8")
        assert "no step results" in h.summarize_reports([str(report)])


class TestActorStreamCollection:
    """A timed-out attempt used to lose every event the actor had produced."""

    def _config(self, h, script: str, timeout_s: float):
        cfg = h.HarnessConfig()
        cfg.command = ["python3", "-c", script]
        cfg.timeout_s = timeout_s
        cfg.model = "test/model"
        return cfg

    async def test_events_before_a_timeout_are_kept(self, h, tmp_path):
        script = (
            "import json,sys,time;"
            "print(json.dumps({'type':'tool_use','part':{'tool':'search_tools',"
            "'state':{'status':'completed','input':{'query':'denylist'},'output':'[]'}}}));"
            "sys.stdout.flush(); time.sleep(30)"
        )
        cfg = self._config(h, script, timeout_s=2)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert "timed out" in run.error
        assert len(run.raw_lines) == 1, run.raw_lines
        assert [call.name for call in run.tool_calls] == ["search_tools"]

    async def test_a_clean_run_is_still_parsed_normally(self, h, tmp_path):
        script = (
            "import json,sys;"
            "print(json.dumps({'type':'tool_use','part':{'tool':'call_tool',"
            "'state':{'status':'completed','input':{},'output':'{}'}}}));"
            "print(json.dumps({'type':'text','part':{'text':'done'}}))"
        )
        cfg = self._config(h, script, timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.ok, run.error
        assert [call.name for call in run.tool_calls] == ["call_tool"]
        assert run.final_text == "done"

    async def test_a_long_event_line_is_captured_not_dropped(self, h, tmp_path):
        """A >64 KiB single-line event used to abort the drain silently.

        readline() on the default 64 KiB StreamReader limit raised
        LimitOverrunError, the drain gather swallowed the dead task, and the
        run reported zero captured events with an empty error.
        """
        script = (
            "import json;"
            "print(json.dumps({'type':'tool_use','part':{'tool':'call_tool',"
            "'state':{'status':'completed','input':{},'output':'x'*70000}}}));"
            "print(json.dumps({'type':'text','part':{'text':'done'}}))"
        )
        cfg = self._config(h, script, timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.ok, run.error
        assert len(run.raw_lines) == 2, [len(ln) for ln in run.raw_lines]
        assert [call.name for call in run.tool_calls] == ["call_tool"]
        assert run.final_text == "done"

    async def test_a_stalled_actor_is_still_a_stall(self, h, tmp_path):
        cfg = self._config(h, "import time; time.sleep(30)", timeout_s=2)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert "timed out" in run.error
        assert run.tool_calls == []

    async def test_sustained_tool_events_are_bounded_and_flagged(self, h, tmp_path):
        """Valid tool events with substantial arguments must not grow memory without bound."""
        script = (
            "import json;"
            "[print(json.dumps({'type':'tool_use','part':{'tool':'call_tool',"
            "'state':{'status':'completed','input':{'code':'x'*2048},'output':'{}'}}}))"
            " for _ in range(300)];"
            "print(json.dumps({'type':'text','part':{'text':'done'}}))"
        )
        cfg = self._config(h, script, timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.ok, run.error
        assert 0 < len(run.tool_calls) < 300
        assert sum(len(str(c.args)) for c in run.tool_calls) <= 256 * 1024
        assert run.calls_truncated is True
        assert run.tool_calls[0].name == "call_tool"
        assert run.final_text == "done"

    async def test_a_malformed_tool_event_fails_the_attempt_explicitly(self, h, tmp_path):
        """A parser error inside the drain must not be swallowed as a clean exit."""
        script = (
            "import json;"
            "print(json.dumps({'type':'tool_use','part':{'tool':'nextdns_listProfiles','state':'partial'}}));"
            "print(json.dumps({'type':'text','part':{'text':'done'}}))"
        )
        cfg = self._config(h, script, timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.ok is False
        assert "actor event stream failed" in run.error
        assert "AttributeError" in run.error
        assert run.final_text == ""

    async def test_transient_marker_beyond_the_stderr_tail_still_retries(self, h, tmp_path):
        """An early ECONNRESET evicted from the stderr tail must still mark the attempt retryable."""
        script = "import sys; sys.stderr.write('ECONNRESET' + 'x'*100000); sys.exit(1)"
        cfg = self._config(h, script, timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.ok is False
        assert "ECONNRESET" not in run.stderr
        assert run.transient_stderr is True
        assert sys.modules["scripts.ai_e2e_actor"]._retry_after_attempt(run) is True

    def test_transient_detection_survives_a_chunk_boundary(self, h):
        capture = sys.modules["scripts.ai_e2e_actor"]._StreamCapture()
        capture.feed_stderr(b"x" * 65530 + b"ECONNRE")
        capture.feed_stderr(b"SET")
        assert capture.transient_seen is True

    def test_spool_write_failure_keeps_parsing_and_flags_truncation(self, h):
        class _FullDisk:
            def write(self, chunk: bytes) -> int:
                raise OSError("disk full")

        capture = sys.modules["scripts.ai_e2e_actor"]._StreamCapture(_FullDisk())
        capture.feed_stdout(b'{"type":"text","part":{"text":"first"}}\n')
        assert "disk full" in capture.spool_error
        assert capture.spool is None
        assert capture.truncated is True
        capture.feed_stdout(b'{"type":"text","part":{"text":"done"}}\n')
        assert capture.parser.final_text == "done"

    def test_open_spool_records_an_open_error(self, h, tmp_path):
        actor_mod = sys.modules["scripts.ai_e2e_actor"]
        run = h.ActorRun()
        blocker = tmp_path / "blocker"
        blocker.write_text("not a dir")
        spool = actor_mod._open_spool(blocker / "spool.jsonl", run)
        assert spool is None
        assert "blocker" in run.spool_error

        class _FlushError:
            def close(self) -> None:
                raise OSError("flush failed")

        assert actor_mod._close_spool(None) == ""
        assert "flush failed" in actor_mod._close_spool(_FlushError())

    def test_drain_error_is_recorded_once(self, h):
        capture = sys.modules["scripts.ai_e2e_actor"]._StreamCapture()
        capture.note_stream_error(ValueError("first"))
        capture.note_stream_error(ValueError("second"))
        assert "first" in capture.error
        assert "second" not in capture.error

    def test_capture_bounds_are_recorded_once_in_report_notes(self, h):
        report = h.Report()
        state = type("_State", (), {"report": report})()
        run = h.ActorRun(calls_truncated=True, output_truncated=True, raw_truncated=True)
        run_mod._note_capture_bounds(state, run)
        run_mod._note_capture_bounds(state, run)
        assert len(report.notes) == 2
        assert any("first parsed calls" in n for n in report.notes)
        assert any("bounded tails of raw output and stderr" in n for n in report.notes)

        degraded = h.ActorRun(output_truncated=True, raw_truncated=True, spool_error="OSError: disk full")
        run_mod._note_capture_bounds(state, degraded)
        run_mod._note_capture_bounds(state, degraded)
        assert len(report.notes) == 3
        assert any("OSError: disk full" in n for n in report.notes)
        assert sum("bounded tails" in n for n in report.notes) == 1

    def test_a_clean_attempt_spool_adds_no_report_note(self, h):
        report = h.Report()
        state = type("_State", (), {"report": report})()
        run = h.ActorRun(raw_log_path="/tmp/actor-streams/actor-stream-1.jsonl")
        run_mod._note_capture_bounds(state, run)
        assert report.notes == []

    def test_a_stderr_only_fault_reports_one_note_not_two(self, h):
        """A stderr read fault is a stderr-side bound, not a raw-output one.

        The generic "bounded tails of raw output" note described a stdout bound
        the run never hit, so a run whose only truncation was stderr carried
        both it and the stderr-specific note.
        """
        report = h.Report()
        state = type("_State", (), {"report": report})()
        run = h.ActorRun(output_truncated=True, stderr_error="actor stderr stream failed: OSError: boom")
        run_mod._note_capture_bounds(state, run)
        assert len(report.notes) == 1
        assert "stderr capture error" in report.notes[0]
        assert not any("bounded tails" in n for n in report.notes)

    async def test_noisy_streams_keep_bounded_tails_and_parse_every_event(self, h, tmp_path, monkeypatch):
        """A noisy actor must not retain its whole stdout/stderr in memory.

        Every line stays well under the 16 MiB per-line reader limit while the
        cumulative stream exceeds the spool cap, the raw-line tail, and the
        stderr tail. Events before, inside, and after the noise must still be
        parsed incrementally, and error events evicted from the raw tail must
        remain visible to ``_extract_error_events``.
        """
        actor_mod = sys.modules["scripts.ai_e2e_actor"]
        monkeypatch.setattr(actor_mod, "_RAW_SPOOL_BYTES", 64 * 1024)
        script = (
            "import json,sys;"
            "print(json.dumps({'type':'error','error':{'message':'Specified function in account is not found'}}));"
            "print(json.dumps({'type':'tool_use','part':{'tool':'search_tools',"
            "'state':{'status':'completed','input':{'query':'x'},'output':'[]'}}}));"
            "[print(json.dumps({'type':'step','blob':'x'*16000})) for _ in range(64)];"
            "sys.stdout.flush();"
            "[sys.stderr.write('e'*4096) for _ in range(32)];"
            "sys.stderr.flush();"
            "print(json.dumps({'type':'text','part':{'text':'done'}}))"
        )
        cfg = self._config(h, script, timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.ok, run.error
        assert [call.name for call in run.tool_calls] == ["search_tools"]
        assert run.final_text == "done"
        assert h._extract_error_events(run) == ["Specified function in account is not found"]
        assert run.output_truncated is True
        assert 32 * 1024 < os.path.getsize(run.raw_log_path) <= 64 * 1024
        assert sum(len(ln.encode()) for ln in run.raw_lines) <= 256 * 1024
        assert 0 < len(run.raw_lines) < 64
        assert 0 < len(run.stderr.encode()) <= 64 * 1024
        assert run.stderr.endswith("e" * 64)

    async def test_a_single_line_above_the_tail_limit_is_kept(self, h, tmp_path):
        script = (
            "import json;"
            "print(json.dumps({'type':'text','part':{'text':'first'}}));"
            "print(json.dumps({'type':'text','part':{'text':'y'*300000}}))"
        )
        cfg = self._config(h, script, timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.ok, run.error
        assert len(run.raw_lines) == 1
        assert len(run.final_text) == 300000
        assert run.output_truncated is True
        assert os.path.getsize(run.raw_log_path) > 300000

    async def test_tool_call_names_are_charged_against_the_memory_budget(self, h, tmp_path):
        """Actor-supplied tool names must count toward the parsed-call budget."""
        script = (
            "import json;"
            "[print(json.dumps({'type':'tool_use','part':{'tool':'n'*1000000,"
            "'state':{'status':'completed','input':{'q':'x'*10},'output':'{}'}}})) for _ in range(100)]"
        )
        cfg = self._config(h, script, timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.calls_truncated is True
        assert sum(len(c.name) + len(c.result_text) + len(str(c.args)) for c in run.tool_calls) <= 256 * 1024

    async def test_stderr_fault_on_clean_exit_keeps_attempt_ok(self, h):
        actor_mod = sys.modules["scripts.ai_e2e_actor"]

        class _BrokenStderr:
            def __init__(self):
                self.calls = 0

            async def read(self, n: int) -> bytes:
                self.calls += 1
                if self.calls == 1:
                    raise ConnectionResetError("Connection reset by peer")
                return b""

        out = asyncio.StreamReader()
        out.feed_eof()
        proc = type("_Proc", (), {"stdout": out, "stderr": _BrokenStderr(), "pid": 999999, "returncode": 0})()
        proc.wait = lambda: asyncio.sleep(0)
        capture, timed_out = await actor_mod._collect_streams(proc, 5)
        assert timed_out is False
        run = h.ActorRun()
        run.exit_code = 0
        actor_mod._apply_stream_flags(run, capture)
        assert run.stderr_error != ""
        assert "ConnectionResetError" in run.stderr_error
        assert run.stderr == ""
        assert run.output_truncated is True
        assert run.error == ""
        actor_mod._settle_exit(run, proc)
        assert run.ok is True
        assert actor_mod._retry_after_attempt(run) is False

    async def test_spool_open_failure_degrades_to_bounded_capture(self, h, tmp_path):
        """A spool parent that cannot be a directory must not abort the attempt."""
        (tmp_path / "actor-streams").write_text("not a dir")
        script = "import json; print(json.dumps({'type':'text','part':{'text':'hi'}}))"
        cfg = self._config(h, script, timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.raw_log_path == ""
        assert run.spool_error != ""
        assert run.output_truncated is True
        assert run.final_text == "hi"

    async def test_a_run_with_no_output_leaves_no_empty_spool(self, h, tmp_path):
        cfg = self._config(h, "pass", timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.ok, run.error
        assert run.raw_log_path == ""
        assert run.output_truncated is False
        assert list(tmp_path.glob("actor-stream-*.jsonl")) == []

    async def test_collect_streams_without_a_spool_keeps_bounded_capture(self, h):
        proc = await asyncio.create_subprocess_exec(
            "python3",
            "-c",
            "print('hello')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        capture, timed_out = await h._collect_streams(proc, 5)
        assert timed_out is False
        assert capture.spool is None
        assert capture.spool_bytes == 0
        assert capture.truncated is False
        assert [line for _, line in capture.lines] == ["hello"]

    def test_byte_tail_drops_oldest_bytes_and_handles_oversized_chunks(self, h):
        tail_mod = sys.modules["scripts.ai_e2e_actor"]._ByteTail
        tail = tail_mod(10)
        assert tail.append(b"0123456789") is False
        assert bytes(tail) == b"0123456789"
        assert tail.append(b"abc") is True
        assert bytes(tail) == b"3456789abc"
        assert tail.append(b"0123456789XYZ") is True
        assert bytes(tail) == b"3456789XYZ"
        assert tail.append(b"q") is True
        assert bytes(tail) == b"456789XYZq"

        whole_chunks = tail_mod(10)
        assert whole_chunks.append(b"abcd") is False
        assert whole_chunks.append(b"efgh") is False
        assert whole_chunks.append(b"ijklmn") is True
        assert bytes(whole_chunks) == b"efghijklmn"

    def test_incremental_parser_bounds_error_events_and_accepts_iterables(self, h):
        parser = sys.modules["scripts.ai_e2e_actor"]._EventParser()
        parser.feed(json.dumps({"type": "error", "error": {"message": ""}}))
        parser.feed(json.dumps({"type": "error", "error": {"message": "x" * 9000}}))
        assert parser.error_events == []
        for i in range(40):
            parser.feed(json.dumps({"type": "error", "error": "err-" + str(i)}))
        assert len(parser.error_events) == 32
        assert parser.error_events[0] == "err-0"

        lines = iter(["", "not json", "[1,2]", json.dumps({"type": "text", "part": {"text": "ok"}})])
        calls, final = h.parse_actor_events(lines)
        assert calls == []
        assert final == "ok"

    def test_transient_token_split_across_three_chunks_is_detected(self, h):
        capture = sys.modules["scripts.ai_e2e_actor"]._StreamCapture()
        capture.feed_stderr(b"ECON")
        capture.feed_stderr(b"NR")
        capture.feed_stderr(b"ESET")
        assert capture.transient_seen is True

    def test_tool_call_retention_stops_at_first_refused_call(self, h, monkeypatch):
        actor_mod = sys.modules["scripts.ai_e2e_actor"]
        monkeypatch.setattr(actor_mod, "_MAX_CALL_CHARS", 2000)
        parser = actor_mod._EventParser()
        for name, size in (("first", 1500), ("too_big", 1500), ("after_gap", 100)):
            parser.feed(
                json.dumps(
                    {
                        "type": "tool_use",
                        "part": {"tool": name, "state": {"status": "completed", "input": {"q": "x" * size}}},
                    }
                )
            )
        assert parser.calls_truncated is True
        assert [c.name for c in parser.tool_calls] == ["first"]

    async def test_an_oversized_event_line_is_skipped_without_losing_later_events(self, h, tmp_path):
        script = (
            "import json;"
            "print('x' * (17 * 1024 * 1024));"
            "print(json.dumps({'type':'tool_use','part':{'tool':'search_tools',"
            "'state':{'status':'completed','input':{},'output':'[]'}}}));"
            "print(json.dumps({'type':'text','part':{'text':'done'}}))"
        )
        cfg = self._config(h, script, timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.ok, run.error
        assert [call.name for call in run.tool_calls] == ["search_tools"]
        assert run.final_text == "done"
        assert run.output_truncated is True

    async def test_stderr_drain_error_is_recorded_and_pipe_kept_drained(self, h):
        actor_mod = sys.modules["scripts.ai_e2e_actor"]

        class _BrokenStderr:
            def __init__(self):
                self.calls = 0

            async def read(self, n: int) -> bytes:
                self.calls += 1
                if self.calls == 1:
                    raise OSError("stderr pipe broken")
                return b""

        out = asyncio.StreamReader()
        out.feed_eof()
        proc = type("_Proc", (), {"stdout": out, "stderr": _BrokenStderr(), "pid": 999999, "returncode": 0})()
        proc.wait = lambda: asyncio.sleep(0)
        capture, timed_out = await actor_mod._collect_streams(proc, 5)
        assert timed_out is False
        assert "actor stderr stream failed" in capture.stderr_error
        assert "OSError" in capture.stderr_error
        assert capture.error == ""
        assert capture.stderr_truncated is True
        assert capture.truncated is False

    async def test_spool_is_private_and_lives_outside_the_project_root(self, h, tmp_path):
        script = "import json; print(json.dumps({'type':'text','part':{'text':'hi'}}))"
        cfg = self._config(h, script, timeout_s=30)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert run.ok, run.error
        spool_path = Path(run.raw_log_path)
        assert spool_path.parent == tmp_path / "actor-streams"
        assert os.stat(spool_path).st_mode & 0o777 == 0o600

        actor_mod = sys.modules["scripts.ai_e2e_actor"]
        target = tmp_path / "target.jsonl"
        link = tmp_path / "link.jsonl"
        link.symlink_to(target)
        err_run = h.ActorRun()
        assert actor_mod._open_spool(link, err_run) is None
        assert "link.jsonl" in err_run.spool_error
        assert not target.exists()

    async def test_timeout_appends_to_a_specific_stream_error(self, h, tmp_path):
        script = (
            "import json,sys,time;"
            "print(json.dumps({'type':'tool_use','part':{'tool':'t','state':'partial'}}), flush=True);"
            "time.sleep(30)"
        )
        cfg = self._config(h, script, timeout_s=2)
        run = await h.run_actor(cfg, "do the thing", tmp_path, retries=0)
        assert "actor event stream failed" in run.error
        assert "timed out" in run.error


class TestScratchIsolation:
    """Live-run forensics: downloadLogs keeps the CSV it downloads (the caller
    gets the path), and a retained-logs CSV is ~500 MB. Weeks of runs left
    ~6 GB of nextdns_logs_* dirs on /tmp — a tmpfs with a per-user quota —
    until EDQUOT failed a live download and degraded four later sessions.

    The startup sweep of every ``nextdns_logs_*`` directory in the system temp
    that reclaimed that space was removed: a downloadLogs in flight from
    another server instance (the product keeps the CSV by design) had its
    directory deleted mid-download. Scratch isolation now owns only what the
    run itself creates, and removes it at exit.
    """

    def test_prepare_scratch_moves_tmpdir_to_home(self, h, tmp_path, monkeypatch):
        home = tmp_path / "home"
        monkeypatch.setattr(run_mod.Path, "home", classmethod(lambda cls: home))
        monkeypatch.setenv("TMPDIR", "preset")

        old_cached = tempfile.tempdir
        scratch = run_mod._prepare_scratch_dir()
        try:
            assert scratch.is_dir()
            assert home in scratch.parents
            assert os.environ["TMPDIR"] == str(scratch)
            assert tempfile.tempdir == str(scratch)
        finally:
            tempfile.tempdir = old_cached
            run_mod.shutil.rmtree(scratch, ignore_errors=True)

    def test_prepare_scratch_leaves_other_instances_downloads_alone(self, h, tmp_path, monkeypatch):
        """A download from another server instance is not this run's to delete."""
        old_tmp = tmp_path / "oldtmp"
        in_flight = old_tmp / "nextdns_logs_abc123"
        in_flight.mkdir(parents=True)
        home = tmp_path / "home"
        monkeypatch.setattr(run_mod.Path, "home", classmethod(lambda cls: home))
        monkeypatch.setenv("TMPDIR", "preset")

        old_cached = tempfile.tempdir
        scratch = run_mod._prepare_scratch_dir()
        try:
            assert in_flight.exists()
            assert in_flight.parent == old_tmp
        finally:
            tempfile.tempdir = old_cached
            run_mod.shutil.rmtree(scratch, ignore_errors=True)

    def test_no_startup_sweep_touches_other_runs_files(self, h, tmp_path, monkeypatch):
        """No global temp sweep may come back: it deletes other processes' files.

        Pinned as behaviour, not structure: another server instance's in-flight
        download sits beside this run's scratch; after the run prepares its
        scratch and the run's finally removes it again, the foreign file must
        still be there. (This used to be ``not hasattr(h, '_sweep_stale_download_dirs')``,
        which only proved a name was gone, not that no sweep ran.)
        """
        old_tmp = tmp_path / "oldtmp"
        in_flight = old_tmp / "nextdns_logs_abc123"
        in_flight.mkdir(parents=True)
        home = tmp_path / "home"
        monkeypatch.setattr(run_mod.Path, "home", classmethod(lambda cls: home))
        monkeypatch.setenv("TMPDIR", "preset")

        old_cached = tempfile.tempdir
        scratch = run_mod._prepare_scratch_dir()
        try:
            marker = in_flight / "partial.csv"
            marker.write_text("another run's partial download", encoding="utf-8")
            run_mod.shutil.rmtree(scratch, ignore_errors=True)
            assert marker.read_text(encoding="utf-8") == "another run's partial download"
        finally:
            tempfile.tempdir = old_cached
            run_mod.shutil.rmtree(scratch, ignore_errors=True)


class TestRunScopedSafetyHelpers:
    """The cleanup/permissions helpers the re-review asked for, pinned directly."""

    def test_protect_server_profile_is_additive_and_idempotent(self, h):
        cfg = h.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_PROTECTED_PROFILES": "AAAAAA"}
        h._protect_server_profile(cfg, "bbbbbb")
        h._protect_server_profile(cfg, "BBBBBB")
        ids = set(cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"].lower().split(","))
        assert ids == {"aaaaaa", "bbbbbb"}

    def test_harness_artifacts_are_written_private(self, h, tmp_path):
        import os
        import stat

        path = tmp_path / "report.jsonl"
        h.common.write_private_text(path, '{"x": 1}\n')
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        os.chmod(path, 0o644)
        h.common.write_private_text(path, '{"x": 2}\n')
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_read_new_calls_reuses_the_server_offset_reader(self, h, tmp_path):
        path = tmp_path / "calls.jsonl"
        path.write_text('{"tool": "one"}\n{"tool": "two"}\n', encoding="utf-8")
        first = h._read_new_calls(path, 0)
        assert [r["tool"] for r in first] == ["one", "two"]
        offset = len(b'{"tool": "one"}\n')
        assert [r["tool"] for r in h._read_new_calls(path, offset)] == ["two"]
        assert h._read_new_calls(tmp_path / "missing.jsonl", 0) == []


class TestCreationReceiptGate:
    """Adoption and teardown require a create receipt; a name is never proof."""

    def test_name_lookup_without_receipt_is_refused(self, h):
        # A profile answering the run's exact name, created by nobody in this
        # run (operator-pinned name, a concurrent run, or the actor's own
        # createProfile under a different step): never adopted.
        assert h._proven_created_id({"id": "pid-foreign", "name": "TEST_PROFILE_20261102_ab12"}, set()) == ""
        assert h._proven_created_id({"id": "pid-foreign"}, {"pid-someone-else"}) == ""

    def test_name_lookup_backed_by_a_receipt_is_adopted(self, h):
        assert h._proven_created_id({"id": "pid-ours"}, {"pid-ours"}) == "pid-ours"
        assert h._proven_created_id(None, {"pid-ours"}) == ""

    def test_teardown_delete_requires_membership(self, h):
        assert h._deletable_by_this_run("pid-ours", {"pid-ours"})
        assert not h._deletable_by_this_run("pid-foreign", {"pid-ours"})
        assert not h._deletable_by_this_run("", {"pid-ours"})


def test_write_private_text_refuses_when_the_mode_cannot_be_established(h, tmp_path, monkeypatch):
    """No 0600, no artifact (fail closed, and no double-close on the way out)."""
    import os

    def boom(fd: int, mode: int) -> None:
        raise PermissionError("not ours")

    monkeypatch.setattr(os, "fchmod", boom)
    path = tmp_path / "report.jsonl"
    with pytest.raises(PermissionError):
        h.common.write_private_text(path, "secret\n")
    assert not path.exists() or path.stat().st_size == 0


class TestEvidenceBackedExtraction:
    """Receipts and identities read from the evidence column, not the lossy result."""

    def test_created_id_comes_from_evidence_when_result_is_a_truncated_head(self, h):
        row = {
            "endpoint": "POST /profiles",
            "ok": True,
            "result": '{"truncated": true, "head": "{"data": {"nam"}',
            "evidence": {"created_id": "pid-created-77"},
        }
        assert h._created_ids_from_records([row]) == {"pid-created-77"}

    def test_created_id_falls_back_to_the_result_for_older_rows(self, h):
        row = {"endpoint": "POST /profiles", "ok": True, "result": '{"data": {"id": "pid-old"}}'}
        assert h._created_ids_from_records([row]) == {"pid-old"}

    def test_identity_pairs_beyond_the_projection_still_map(self, h):
        """A list row projected to five items still yields all evidence identities."""
        row = {
            "endpoint": "GET /profiles/{profile_id}/denylist",
            "ok": True,
            "result": '{"data": [{"id": "id-one-aaaa", "name": "entry-one"}]}',
            "evidence": {
                "ids": [
                    {"id": "id-six-bbbb", "name": "entry-six"},
                    {"id": "id-seven-cccc", "name": "entry-seven"},
                ]
            },
        }
        ident = h._identifiers_from_answers([row])
        assert ident["entry-six"] == ["id-six-bbbb"]
        assert ident["entry-seven"] == ["id-seven-cccc"]
        assert ident["entry-one"] == ["id-one-aaaa"]


class TestSelfHealRequiresConfirmedDeletion:
    """Only a 404 proves the profile is gone; indeterminate reads must not create."""

    def test_a_503_read_does_not_trigger_a_recreate(self, h):

        t = h.TaskTargets(profile_name="P", tag="abc")
        m = _FakeClient(by_path={"/profiles/pid1": {"status": 503, "ok": False, "body": "boom"}})
        assert asyncio.run(h._self_heal_profile(m, "pid1", t)) == "pid1"
        assert m.posted == [], "a 503 is not proof of deletion; POSTing would duplicate the account"

    def test_a_malformed_read_does_not_trigger_a_recreate(self, h):

        t = h.TaskTargets(profile_name="P", tag="abc")
        m = _FakeClient(by_path={"/profiles/pid1": None})
        assert asyncio.run(h._self_heal_profile(m, "pid1", t)) == "pid1"
        assert m.posted == []


def test_never_delete_ids_use_the_server_normalization(h, monkeypatch):
    """Upper-case env entries match the lower-case ids the sweep compares."""
    monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "Home12 , PLOT99,")
    monkeypatch.setenv("NEXTDNS_PLOT_PROFILE", "Plot99")
    assert h._never_delete_ids() == {"home12", "plot99"}


async def test_equivalent_truth_skips_child_read_when_no_call_landed_on_it():
    """The child endpoint is not fetched when no call reached the equivalent endpoint."""
    m = _FakeClient(by_path={"/profiles/pid/logs": {"status": 200, "ok": True, "body": {"data": {"x": 1}}}})
    expect = {
        "endpoints": ["GET /profiles/{profile_id}/logs"],
        "equivalent": {"endpoint": "GET /profiles/{profile_id}/child", "field": "x"},
    }
    result = await run_mod._equivalent_truth(m, expect, "pid", [])
    assert result is None
    assert m.got == []


async def test_equivalent_truth_reads_child_when_a_call_landed_on_it():
    """The child endpoint is fetched only when a call landed on it."""
    m = _FakeClient(by_path={"/profiles/pid/logs": {"status": 200, "ok": True, "body": {"data": {"x": 1}}}})
    expect = {
        "endpoints": ["GET /profiles/{profile_id}/logs"],
        "equivalent": {"endpoint": "GET /profiles/{profile_id}/child", "field": "x"},
    }
    records = [{"endpoint": "GET /profiles/{profile_id}/child"}]
    result = await run_mod._equivalent_truth(m, expect, "pid", records)
    assert result == {"x": 1}
    assert m.got == [("/profiles/pid/logs", None)]
