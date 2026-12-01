"""CI and image builds must resolve the same pinned ``uv`` release."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILES = (REPO_ROOT / "Dockerfile", REPO_ROOT / "Dockerfile.alpine")
ACTION = REPO_ROOT / ".github" / "actions" / "setup-python-uv" / "action.yml"
RELEASE_FILE = REPO_ROOT / ".uv-release.json"

_UV_IMAGE = re.compile(
    r"^ARG UV_IMAGE=ghcr\.io/astral-sh/uv:(?P<version>[^@]+)@(?P<digest>sha256:(?P<raw_digest>[0-9a-f]{64}))$",
    re.MULTILINE,
)


def test_ci_uv_matches_the_digest_pinned_in_both_images() -> None:
    """A CI resolver must not drift from the ``uv`` shipped into published images."""
    images: list[tuple[str, str]] = []
    for dockerfile in DOCKERFILES:
        matches = list(_UV_IMAGE.finditer(dockerfile.read_text(encoding="utf-8")))
        assert matches, f"{dockerfile.name} does not declare a digest-pinned uv image argument"
        images.extend((match.group("version"), f"sha256:{match.group('raw_digest')}") for match in matches)

    assert len(set(images)) == 1, f"the image builds do not use one digest-pinned uv release: {images}"

    release = json.loads(RELEASE_FILE.read_text(encoding="utf-8"))
    assert (release["version"], release["digest"]) == images[0], (
        f"the CI release manifest resolves {release!r}, but the published images use {images[0]!r}"
    )

    action = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    assert action["inputs"]["uv-version"]["default"] == "", (
        "the action must not carry a second hand-maintained uv version default"
    )

    resolve_step = next(step for step in action["runs"]["steps"] if step.get("name") == "Resolve uv version")
    assert ".uv-release.json" in resolve_step["run"], "the action does not consume the shared uv release manifest"
    assert 'MANIFEST="$GITHUB_ACTION_PATH/../../../.uv-release.json"' in resolve_step["run"], (
        "a side baseline checkout resolves its action-relative manifest, not the PR workspace"
    )
    assert 'echo "UV_VERSION=$UV_VERSION_VALUE" >> "$GITHUB_ENV"' in resolve_step["run"]
    assert "resolve_uv_version.py" in resolve_step["run"], (
        "the action resolver must be a real Python file, not inline shell-quoted Python"
    )
    assert "$UV_VERSION_INPUT" in resolve_step["run"]

    guard_step = next(step for step in action["runs"]["steps"] if step.get("name") == "Refuse an unpinned uv install")
    assert "refusing to install an unpinned uv" in str(guard_step["run"])

    setup_step = next(
        step for step in action["runs"]["steps"] if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
    )
    assert setup_step["with"]["version"] == "${{ env.UV_VERSION }}", (
        "the action does not forward the resolved uv release"
    )
    assert setup_step["with"]["python-version"] == "${{ inputs.python-version }}", (
        "setup-uv can create its venv from an unintended runner interpreter"
    )

    python_step = next(step for step in action["runs"]["steps"] if step.get("name") == "Set up Python")
    assert 'echo "UV_PYTHON=$PYTHON_VERSION" >> "$GITHUB_ENV"' in python_step["run"], (
        "later uv commands may select a different runner interpreter"
    )


def _resolve_action_body() -> str:
    action = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    resolve_step = next(step for step in action["runs"]["steps"] if step.get("name") == "Resolve uv version")
    body = resolve_step["run"]
    assert isinstance(body, str)
    return body


def _prepare_action_dir(action_path: Path) -> None:
    action_path.mkdir(parents=True)
    shutil.copy(
        REPO_ROOT / ".github" / "actions" / "setup-python-uv" / "resolve_uv_version.py",
        action_path / "resolve_uv_version.py",
    )


def test_action_resolves_uv_from_a_side_baseline_checkout(tmp_path: Path) -> None:
    """A stale PR checkout cannot remove the baseline manifest used by version-bumper."""
    baseline = tmp_path / "main-ref"
    action_path = baseline / ".github" / "actions" / "setup-python-uv"
    _prepare_action_dir(action_path)
    (baseline / ".uv-release.json").write_text(json.dumps({"version": "0.13.9", "digest": "sha256:" + "1" * 64}))
    (tmp_path / ".uv-release.json").write_text(json.dumps({"version": "malicious", "digest": "sha256:" + "2" * 64}))
    env_file = tmp_path / "github-env"

    proc = subprocess.run(
        ["bash", "-e", "-c", _resolve_action_body()],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_ACTION_PATH": str(action_path),
            "GITHUB_ENV": str(env_file),
            "UV_VERSION_INPUT": "",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert env_file.read_text() == "UV_VERSION=0.13.9\n"


def test_action_rejects_malformed_uv_manifest_without_traceback(tmp_path: Path) -> None:
    action_path = tmp_path / ".github" / "actions" / "setup-python-uv"
    _prepare_action_dir(action_path)
    (tmp_path / ".uv-release.json").write_text('{"version": "bad version"}')

    proc = subprocess.run(
        ["bash", "-e", "-c", _resolve_action_body()],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_ACTION_PATH": str(action_path),
            "GITHUB_ENV": str(tmp_path / "github-env"),
            "UV_VERSION_INPUT": "",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode != 0
    assert "Could not resolve a valid uv version" in proc.stderr
    assert "cannot read uv release metadata" in proc.stderr
    assert "invalid version 'bad version'" in proc.stderr
    assert "Traceback" not in proc.stderr


@pytest.mark.parametrize("manifest", ['{"version": null}', '{"version": 0.13}'])
def test_action_rejects_non_string_uv_manifest_without_forwarding_a_stringified_value(
    tmp_path: Path, manifest: str
) -> None:
    action_path = tmp_path / ".github" / "actions" / "setup-python-uv"
    _prepare_action_dir(action_path)
    (tmp_path / ".uv-release.json").write_text(manifest)
    env_file = tmp_path / "github-env"

    proc = subprocess.run(
        ["bash", "-e", "-c", _resolve_action_body()],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_ACTION_PATH": str(action_path),
            "GITHUB_ENV": str(env_file),
            "UV_VERSION_INPUT": "",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode != 0
    assert not env_file.exists()
    assert "Could not resolve a valid uv version" in proc.stderr
    assert "cannot read uv release metadata" in proc.stderr
    assert "invalid version" in proc.stderr


def test_unit_tests_cancels_only_pull_request_superseded_runs() -> None:
    """A release or main push must not queue-cancel the required test gate."""
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "unit-tests.yml").read_text(encoding="utf-8"))
    concurrency = workflow["concurrency"]
    assert concurrency["group"] == (
        "unit-tests-${{ github.workflow }}-${{ github.event_name }}-"
        "${{ github.event_name == 'pull_request' && github.ref || format('{0}-{1}', github.ref_type, github.sha) }}"
    )
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    triggers = workflow[True]
    assert triggers["push"]["branches"] == ["main"]
    assert triggers["push"]["tags"] == ["v*.*.*"]
    assert "github.ref_type" in concurrency["group"]
