"""Unit tests for the AI E2E CLI entry point (``scripts/ai_e2e_cli.py``).

Covers flag overrides, targeted selection, ``--summarize`` / ``--print-steps``
early exits, ``--env-file`` loading, the missing-key skip path, exit codes for
passed / failed / skipped verdicts, and ``--quiet`` / ``--verbose`` reporting.

SPDX-License-Identifier: MIT
"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from scripts import ai_e2e_cli as cli
from scripts import ai_e2e_run
from scripts.ai_e2e_common import CheckResult, Report
from scripts.ai_e2e_reporting import write_report
from tests.unit._ai_e2e_support import install_probe_httpx_stub


@pytest.fixture(autouse=True)
def _stub_probe_httpx(monkeypatch: Any):
    """The profile-protection probe's HTTP answer is faked for the whole module."""
    install_probe_httpx_stub(monkeypatch)
    monkeypatch.delenv("NEXTDNS_PLOT_PROFILE", raising=False)


@pytest.fixture
def passed_run(monkeypatch: Any, tmp_path: Path) -> AsyncMock:
    """Set an API key, keep cwd isolated, and stub ``run_harness`` with one passed check."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.chdir(tmp_path)
    run = AsyncMock(return_value=Report(results=[CheckResult("s1", "profiles", "create", "passed")]))
    monkeypatch.setattr(ai_e2e_run, "run_harness", run)
    return run


def _awaited_args(run: AsyncMock) -> tuple[Any, ...]:
    call = run.await_args
    assert call is not None
    return call.args


def test_flag_overrides_replace_config_fields_and_tool_search(
    harness: Any, passed_run: AsyncMock, tmp_path: Path, capsys: Any
):
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "command": ["base-cmd"],
                "model": "base-model",
                "profile_name": "base-prof",
                "timeout_s": 10.0,
                "step_timeout_s": 20.0,
            }
        ),
        encoding="utf-8",
    )

    code = cli.main(
        [
            "--config",
            str(cfg_path),
            "--harness-cmd",
            "override-cmd --standalone",
            "--model",
            "ollama-cloud/x",
            "--profile-name",
            "custom-prof",
            "--budget",
            "120",
            "--step-timeout",
            "30",
            "--verbose",
            "--codemode",
            "on",
            "--tool-search",
            "bm25",
        ]
    )

    assert code == 0
    api_key, config = _awaited_args(passed_run)
    assert api_key == "test-key"
    assert config.command == ["override-cmd", "--standalone"]
    assert config.model == "ollama-cloud/x"
    assert config.profile_name == "custom-prof"
    assert config.timeout_s == 120.0 and config.step_timeout_s == 30.0
    assert config.verbose is True and config.codemode is True
    assert config.server["env"]["NEXTDNS_TOOL_SEARCH"] == "bm25"
    assert "VERDICT : PASS" in capsys.readouterr().out


def test_defaults_leave_config_fields_unchanged(harness: Any, passed_run: AsyncMock, tmp_path: Path):
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps({"model": "base-model", "timeout_s": 10.0}), encoding="utf-8")

    assert cli.main(["--config", str(cfg_path), "--quiet"]) == 0
    _, config = _awaited_args(passed_run)
    assert config.model == "base-model" and config.timeout_s == 10.0
    assert config.verbose is False and config.codemode is False
    assert "NEXTDNS_TOOL_SEARCH" not in config.server["env"]


def test_summarize_exits_before_any_run(harness: Any, passed_run: AsyncMock, tmp_path: Path, capsys: Any):
    for idx, status in enumerate(("failed", "failed")):
        write_report(
            Report(results=[CheckResult("s1", "lists", "add", status, error="boom")]),
            str(tmp_path / f"r{idx}.jsonl"),
        )

    code = cli.main(["--summarize", str(tmp_path / "r0.jsonl"), str(tmp_path / "r1.jsonl")])
    out = capsys.readouterr().out
    assert code == 0 and "2 failed" in out and "boom" in out
    passed_run.assert_not_awaited()


def test_print_steps_exits_with_the_catalog(harness: Any, passed_run: AsyncMock, capsys: Any):
    assert cli.main(["--print-steps"]) == 0
    out = capsys.readouterr().out
    assert "profiles.create" in out and "lists.allowlist.add" in out
    passed_run.assert_not_awaited()


@pytest.mark.parametrize(
    ("argv", "expected_steps", "expected_range"),
    [
        (["--steps", "1-2,profiles.create"], "1-2,profiles.create", ("", "")),
        (["--start-step", "1", "--end-step", "3"], "", ("1", "3")),
    ],
)
def test_targeted_selection_populates_the_config(
    harness: Any, passed_run: AsyncMock, argv: list[str], expected_steps: str, expected_range: tuple[str, str]
):
    assert cli.main([*argv, "--quiet"]) == 0
    _, config = _awaited_args(passed_run)
    assert config.steps == expected_steps
    assert (config.start_step, config.end_step) == expected_range


def test_bad_selection_exits_2_without_running(harness: Any, passed_run: AsyncMock, capsys: Any):
    code = cli.main(["--steps", "999", "--quiet"])
    err = capsys.readouterr().err
    assert code == 2
    assert "error:" in err and "999" in err
    passed_run.assert_not_awaited()


def test_env_file_supplies_and_overrides_the_api_key(
    harness: Any, passed_run: AsyncMock, monkeypatch: Any, tmp_path: Path, capsys: Any
):
    env_path = tmp_path / "custom.env"
    env_path.write_text("NEXTDNS_API_KEY=from-env-file\n", encoding="utf-8")
    monkeypatch.setenv("NEXTDNS_API_KEY", "from-process")

    assert cli.main(["--env-file", str(env_path), "--report", "-", "--quiet"]) == 0
    api_key, _ = _awaited_args(passed_run)
    assert api_key == "from-env-file"
    out = capsys.readouterr().out
    assert "Report written to" not in out and "total" in out


def test_missing_api_key_skips_and_writes_the_skip_report(monkeypatch: Any, tmp_path: Path, capsys: Any):
    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_REPO_ROOT", tmp_path, raising=False)
    report_path = tmp_path / "skip.jsonl"
    run = AsyncMock()
    monkeypatch.setattr(ai_e2e_run, "run_harness", run)

    assert cli.main(["--report", str(report_path)]) == 0
    out = capsys.readouterr().out
    assert "SKIP: no NextDNS API key resolved" in out
    assert report_path.exists()
    run.assert_not_awaited()


def test_missing_api_key_with_stdout_report_writes_no_file(monkeypatch: Any, tmp_path: Path, capsys: Any):
    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_REPO_ROOT", tmp_path, raising=False)
    run = AsyncMock()
    monkeypatch.setattr(ai_e2e_run, "run_harness", run)
    assert cli.main(["--report", "-"]) == 0
    assert "SKIP: no NextDNS API key resolved" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []
    run.assert_not_awaited()


def test_a_key_file_credential_does_not_skip_the_run(
    harness: Any, passed_run: AsyncMock, monkeypatch: Any, tmp_path: Path, capsys: Any
):
    """The gate resolves the credential the child will use, not the ambient variable.

    A run whose only credential is NEXTDNS_API_KEY_FILE used to write the SKIP
    report before the config was even loaded, even though the probe, the actor
    child and the measuring client all resolve the file key correctly.
    """
    key_file = tmp_path / "secret"
    key_file.write_text("sk-from-file\n", encoding="utf-8")
    monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
    monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_REPO_ROOT", tmp_path, raising=False)

    assert cli.main(["--report", "-", "--quiet"]) == 0
    api_key, _ = _awaited_args(passed_run)
    assert api_key == "sk-from-file"
    assert "SKIP:" not in capsys.readouterr().out


def test_invalid_config_file_exits_2(harness: Any, passed_run: AsyncMock, tmp_path: Path, capsys: Any):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    code = cli.main(["--config", str(bad), "--quiet"])
    assert code == 2
    assert "error:" in capsys.readouterr().err
    passed_run.assert_not_awaited()


def test_run_harness_value_error_exits_2(harness: Any, passed_run: AsyncMock, capsys: Any):
    passed_run.side_effect = ValueError("no steps selected")
    code = cli.main(["--quiet"])
    assert code == 2
    assert "error: no steps selected" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("statuses", "expected_code", "skip_notice"),
    [
        (["passed", "passed"], 0, False),
        (["passed", "failed"], 1, False),
        (["passed", "skipped"], 1, True),
    ],
)
def test_verdict_exit_codes(
    harness: Any, passed_run: AsyncMock, statuses: list[str], expected_code: int, skip_notice: bool, capsys: Any
):
    passed_run.return_value = Report(
        results=[CheckResult(f"s{i}", "profiles", "check", status) for i, status in enumerate(statuses)]
    )
    assert cli.main(["--quiet"]) == expected_code
    out = capsys.readouterr().out
    assert ("step(s) skipped; steps that did not run" in out) is skip_notice


def test_quiet_and_verbose_reporting(harness: Any, passed_run: AsyncMock, capsys: Any):
    passed_run.return_value = Report(
        results=[CheckResult("s1", "profiles", "create", "passed")], actor_stderr="actor boom"
    )

    assert cli.main(["--quiet"]) == 0
    out = capsys.readouterr().out
    assert "actor boom" not in out and "Report written to" in out

    assert cli.main(["--quiet", "--verbose"]) == 0
    out = capsys.readouterr().out
    assert "--- actor stderr ---\nactor boom\n--- end stderr ---" in out
