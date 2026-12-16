"""Unit tests for the uv release-manifest synchronizer (scripts/uv_release_sync.py).

Exercises manifest validation, Dockerfile argument rewriting/checking, and
CLI error reporting against synthetic build inputs in a temporary directory.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import uv_release_sync

GOOD_DIGEST = "sha256:" + "1" * 64


def _write_repo(tmp_path: Path, version: str = "0.13.9", digest: str = GOOD_DIGEST) -> None:
    (tmp_path / ".uv-release.json").write_text(json.dumps({"version": version, "digest": digest}), encoding="utf-8")
    for name in ("Dockerfile", "Dockerfile.alpine"):
        (tmp_path / name).write_text(
            f"ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.1.0@sha256:{'0' * 64}\n",
            encoding="utf-8",
        )


@pytest.mark.parametrize(
    ("version", "digest", "match"),
    [
        ("latest", GOOD_DIGEST, "invalid uv version"),
        ("-h", GOOD_DIGEST, "invalid uv version"),
        ("", GOOD_DIGEST, "invalid uv version"),
        ("0.13.9", "sha256:abc", "invalid uv digest"),
        ("0.13.9", "sha512:" + "1" * 64, "invalid uv digest"),
    ],
)
def test_validate_release_rejects_malformed_values(version: str, digest: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        uv_release_sync.validate_release(version, digest)


def test_validate_release_accepts_valid_pin() -> None:
    uv_release_sync.validate_release("0.13.9", GOOD_DIGEST)
    assert uv_release_sync.expected_reference("0.13.9", GOOD_DIGEST) == f"ghcr.io/astral-sh/uv:0.13.9@{GOOD_DIGEST}"


def test_sync_rewrites_every_generated_argument_and_check_passes(tmp_path: Path) -> None:
    _write_repo(tmp_path)
    expected = f"ghcr.io/astral-sh/uv:0.13.9@{GOOD_DIGEST}"

    assert uv_release_sync.main(["--repo-root", str(tmp_path)]) == 0
    for name in ("Dockerfile", "Dockerfile.alpine"):
        assert f"ARG UV_IMAGE={expected}\n" in (tmp_path / name).read_text(encoding="utf-8")

    assert uv_release_sync.main(["--check", "--repo-root", str(tmp_path)]) == 0


def test_check_reports_drift_without_rewriting(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_repo(tmp_path)
    before = (tmp_path / "Dockerfile").read_text(encoding="utf-8")

    assert uv_release_sync.main(["--check", "--repo-root", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "Dockerfile: ghcr.io/astral-sh/uv:0.1.0@" in err
    assert (tmp_path / "Dockerfile").read_text(encoding="utf-8") == before


def test_check_reports_a_missing_build_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_repo(tmp_path)
    (tmp_path / "Dockerfile").unlink()

    assert uv_release_sync.main(["--check", "--repo-root", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "Dockerfile: cannot read build input" in err
    assert "Traceback" not in err


def test_check_reports_a_missing_or_duplicate_argument(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_repo(tmp_path)
    line = f"ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.9@{GOOD_DIGEST}\n"
    (tmp_path / "Dockerfile").write_text("")
    (tmp_path / "Dockerfile.alpine").write_text(line + line)

    assert uv_release_sync.main(["--check", "--repo-root", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "Dockerfile: expected exactly one" in err
    assert "Dockerfile.alpine: expected exactly one" in err


def test_sync_reports_an_unwritable_build_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_repo(tmp_path)
    (tmp_path / "Dockerfile").chmod(0o444)
    try:
        assert uv_release_sync.main(["--repo-root", str(tmp_path)]) == 1
    finally:
        (tmp_path / "Dockerfile").chmod(0o644)

    captured = capsys.readouterr()
    assert "Dockerfile: cannot write build input" in captured.err
    assert "Dockerfile.alpine: updated" in captured.out
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    ("manifest", "expected"),
    [
        ("{not-json", "cannot read uv release metadata"),
        (json.dumps(["not", "a", "dict"]), "expected a JSON object"),
        (json.dumps({"version": "0.13.9"}), "version and digest are required"),
        (json.dumps({"version": None, "digest": GOOD_DIGEST}), "version and digest are required"),
        (json.dumps({"version": ["0.13.9"], "digest": GOOD_DIGEST}), "must be strings"),
        (json.dumps({"version": "0.13.9", "digest": [GOOD_DIGEST]}), "must be strings"),
        (json.dumps({"version": "latest", "digest": GOOD_DIGEST}), "invalid uv release metadata"),
    ],
)
def test_malformed_manifest_fails_actionably(tmp_path: Path, manifest: str, expected: str) -> None:
    (tmp_path / ".uv-release.json").write_text(manifest, encoding="utf-8")
    with pytest.raises(SystemExit, match=expected):
        uv_release_sync.read_release(tmp_path / ".uv-release.json")


def test_sync_uses_default_repo_root_when_none_given(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_repo(tmp_path)
    monkeypatch.setattr(uv_release_sync, "REPO_ROOT", tmp_path)
    assert uv_release_sync.sync(check=False) == 0
    assert uv_release_sync.main(["--check"]) == 0


def test_print_version_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_repo(tmp_path, version="0.13.9")
    assert uv_release_sync.main(["--print-version", "--repo-root", str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == "0.13.9"
