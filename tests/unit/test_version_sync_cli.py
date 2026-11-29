"""Unit tests for the shared version CLI's rewrite step (issue #770).

``apply_version`` used to treat a tracked file with no matching version exactly
like an idempotent re-run and print "No change needed". ``cmd_bump`` then still
printed the new version and exited 0, so the bump workflows committed a bumped
``pyproject.toml`` with stale labels in the Dockerfiles. The script is not an
installed package, so it is loaded by file path.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "version_sync.py"
UNMATCHED_LABEL = 'LABEL org.opencontainers.image.version "4.2.1"\n'


@pytest.fixture(scope="module")
def cli() -> ModuleType:
    """Load scripts/version_sync.py as a module."""
    spec = importlib.util.spec_from_file_location("version_sync", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["version_sync"] = module
    spec.loader.exec_module(module)
    return module


def scratch_tree(tmp_path: Path, alpine_label: str) -> Path:
    """A dependency-free copy of the four version-carrying files."""
    root = tmp_path / "release"
    (root / "src" / "nextdns_mcp").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "nextdns-mcp"\nversion = "4.2.1"\n')
    (root / "src" / "nextdns_mcp" / "__init__.py").write_text('__version__ = "4.2.1"\n')
    (root / "Dockerfile").write_text('LABEL org.opencontainers.image.version="4.2.1"\n')
    (root / "Dockerfile.alpine").write_text(alpine_label)
    return root


def test_apply_version_raises_on_an_unmatched_tracked_file(cli: ModuleType, tmp_path: Path) -> None:
    """A re-quoted label must fail the bump, not be mistaken for a no-op."""
    root = scratch_tree(tmp_path, UNMATCHED_LABEL)

    with pytest.raises(cli.VersionError, match="Dockerfile.alpine carries no version matching"):
        cli.apply_version(root, "4.2.2")


def test_apply_version_still_tolerates_an_identical_version(
    cli: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A real no-op stays a no-op; only a missing match is an error."""
    root = scratch_tree(tmp_path, 'LABEL org.opencontainers.image.version="4.2.1"\n')
    before = {path: path.read_text() for path in root.rglob("*") if path.is_file()}

    cli.apply_version(root, "4.2.1")

    assert "No change needed" in capsys.readouterr().err
    assert {path: path.read_text() for path in root.rglob("*") if path.is_file()} == before


def test_bump_cli_fails_loudly_on_an_unmatched_file(tmp_path: Path) -> None:
    """The workflow sees a non-zero step and no new version on stdout."""
    root = scratch_tree(tmp_path, UNMATCHED_LABEL)

    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "bump", "--label", "bump-patch", "--root", str(root)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert proc.returncode == 1, f"bump silently succeeded: {proc.stderr}"
    assert "Dockerfile.alpine carries no version matching" in proc.stderr
    assert proc.stdout == "", "a failed bump must not emit a version for the workflow to commit"
