"""The generated Docker uv build argument must track ``.uv-release.json``."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "uv_release_sync.py"


def _write_repo(tmp_path: Path, digest: str) -> None:
    release = {"version": "0.13.9", "digest": digest}
    (tmp_path / ".uv-release.json").write_text(json.dumps(release), encoding="utf-8")
    for name in ("Dockerfile", "Dockerfile.alpine"):
        (tmp_path / name).write_text(
            f"ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.1.0@sha256:{'0' * 64}\n",
            encoding="utf-8",
        )


def test_check_accepts_the_committed_build_inputs() -> None:
    result = subprocess.run(
        ["python3", str(SCRIPT), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_sync_rewrites_every_generated_argument(tmp_path: Path) -> None:
    digest = "sha256:" + "1" * 64
    _write_repo(tmp_path, digest)
    expected = f"ghcr.io/astral-sh/uv:0.13.9@{digest}"

    result = subprocess.run(
        ["python3", str(SCRIPT), "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    for name in ("Dockerfile", "Dockerfile.alpine"):
        text = (tmp_path / name).read_text(encoding="utf-8")
        assert f"ARG UV_IMAGE={expected}\n" in text

    check = subprocess.run(
        ["python3", str(SCRIPT), "--check", "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr


def test_check_reports_a_missing_build_input(tmp_path: Path) -> None:
    """Renamed or absent Dockerfiles get an actionable report, not a traceback."""
    digest = "sha256:" + "3" * 64
    _write_repo(tmp_path, digest)
    (tmp_path / "Dockerfile").unlink()

    result = subprocess.run(
        ["python3", str(SCRIPT), "--check", "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Dockerfile: cannot read build input" in result.stderr
    assert "Dockerfile.alpine:" in result.stderr
    assert "Traceback" not in result.stderr


def test_check_reports_a_missing_argument(tmp_path: Path) -> None:
    _write_repo(tmp_path, "sha256:" + "2" * 64)
    (tmp_path / "Dockerfile").write_text("", encoding="utf-8")
    result = subprocess.run(
        ["python3", str(SCRIPT), "--check", "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "expected exactly one" in result.stderr


def test_check_reports_every_invalid_build_input(tmp_path: Path) -> None:
    """A short-circuited check would hide a second unsafe Dockerfile."""
    _write_repo(tmp_path, "sha256:" + "2" * 64)
    (tmp_path / "Dockerfile").write_text("", encoding="utf-8")
    (tmp_path / "Dockerfile.alpine").write_text(
        f"ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.9@{'x' * 71}\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        ["python3", str(SCRIPT), "--check", "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Dockerfile: expected exactly one" in result.stderr
    assert "Dockerfile.alpine:" in result.stderr


def test_sync_reports_an_unwritable_build_input(tmp_path: Path) -> None:
    """Regenerating build inputs must report filesystem failures like checks do."""
    digest = "sha256:" + "4" * 64
    _write_repo(tmp_path, digest)
    (tmp_path / "Dockerfile").write_text(f"ARG UV_IMAGE=ghcr.io/astral-sh/uv:old@sha256:{'0' * 64}\n")
    (tmp_path / "Dockerfile").chmod(0o444)

    result = subprocess.run(
        ["python3", str(SCRIPT), "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Dockerfile: cannot write build input" in result.stderr
    assert "Dockerfile.alpine: updated" in result.stdout
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("manifest", "expected"),
    [
        ("{not-json", "cannot read uv release metadata"),
        (json.dumps({"version": "0.13.9"}), "version and digest are required"),
        (json.dumps({"version": None, "digest": "sha256:" + "0" * 64}), "version and digest are required"),
        (json.dumps({"version": ["0.13.9"], "digest": "sha256:" + "0" * 64}), "must be strings"),
        (json.dumps({"version": "0.13.9", "digest": ["sha256:" + "0" * 64]}), "must be strings"),
        (json.dumps({"version": "latest", "digest": "sha256:" + "1" * 64}), "invalid uv version"),
        (json.dumps({"version": "-h", "digest": "sha256:" + "1" * 64}), "invalid uv version"),
    ],
)
def test_malformed_manifest_fails_actionably(tmp_path: Path, manifest: str, expected: str) -> None:
    (tmp_path / ".uv-release.json").write_text(manifest, encoding="utf-8")
    result = subprocess.run(
        ["python3", str(SCRIPT), "--check", "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert expected in result.stderr
    assert "Traceback" not in result.stderr
