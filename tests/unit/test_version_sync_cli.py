"""Unit tests for the shared release version CLI (scripts/version_sync.py).

Covers semantic version arithmetic, tracked-file rewrites, the ``get`` /
``bump`` / ``check`` subcommands, the standalone ``--check`` CHANGELOG
heading guard, and their failure paths against synthetic release trees in a
temporary directory.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts import version_sync

UNMATCHED_LABEL = 'LABEL org.opencontainers.image.version "4.2.1"\n'


def _scratch_tree(
    tmp_path: Path,
    version: str = "4.2.1",
    alpine_label: str | None = None,
    changelog_version: str | None = None,
) -> Path:
    """A dependency-free copy of the version-carrying files plus CHANGELOG.md."""
    root = tmp_path / "release"
    (root / "src" / "nextdns_mcp").mkdir(parents=True)
    (root / "pyproject.toml").write_text(f'[project]\nname = "nextdns-mcp"\nversion = "{version}"\n')
    (root / "src" / "nextdns_mcp" / "__init__.py").write_text(f'__version__ = "{version}"\n')
    (root / "Dockerfile").write_text(f'LABEL org.opencontainers.image.version="{version}"\n')
    (root / "Dockerfile.alpine").write_text(alpine_label or f'LABEL org.opencontainers.image.version="{version}"\n')
    (root / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [{changelog_version or version}]\n\n### Changed\n\n- entry\n"
    )
    return root


@pytest.mark.parametrize(
    ("current", "label", "expected"),
    [
        ("4.2.1", "bump-patch", "4.2.2"),
        ("4.2.1", "bump-minor", "4.3.0"),
        ("4.2.9", "bump-major", "5.0.0"),
    ],
)
def test_bump_version_computes_next_semver(current: str, label: str, expected: str) -> None:
    assert version_sync.bump_version(current, label) == expected


@pytest.mark.parametrize("current", ["4.2", "4.2.1.0", "4.x.1", "v4.2.1"])
def test_bump_version_rejects_non_semver(current: str) -> None:
    with pytest.raises(version_sync.VersionError, match="cannot bump non-semver version"):
        version_sync.bump_version(current, "bump-patch")


def test_bump_version_rejects_unknown_label() -> None:
    with pytest.raises(version_sync.VersionError, match="unknown bump label"):
        version_sync.bump_version("4.2.1", "bump-minorish")


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("1.2.3", (1, 2, 3)),
        ("10.20.30-rc.1", (10, 20, 30)),
        ("4.2", None),
        ("not-a-version", None),
    ],
)
def test_normalize_version(version: str, expected: tuple[int, int, int] | None) -> None:
    assert version_sync.normalize_version(version) == expected


@pytest.mark.parametrize(
    ("v1", "v2", "expected"),
    [
        ("4.3.0", "4.2.9", True),
        ("4.2.2", "4.2.2", False),
        ("4.2.1", "4.2.2", False),
        ("4.2.2-rc.1", "4.2.2", False),
        ("4.2.3-rc.1", "4.2.2", True),
        ("v2", "v1", True),
        ("v1", "v2", False),
        ("2.0", "10.0", True),
    ],
)
def test_is_greater(v1: str, v2: str, expected: bool) -> None:
    assert version_sync.is_greater(v1, v2) is expected


def test_read_pyproject_version_requires_file(tmp_path: Path) -> None:
    with pytest.raises(version_sync.VersionError, match="pyproject.toml not found"):
        version_sync.read_pyproject_version(tmp_path)


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("[project\n", "invalid TOML"),
        ("[[not-a-dict]]\n", "'project.version' not found"),
        ("[tool.other]\nx = 1\n", "'project.version' not found"),
        ('[project]\nversion = "  "\n', "'project.version' is empty or not a string"),
        ("[project]\nversion = 42\n", "'project.version' is empty or not a string"),
    ],
)
def test_read_pyproject_version_rejects_invalid_documents(tmp_path: Path, content: str, match: str) -> None:
    (tmp_path / "pyproject.toml").write_text(content)
    with pytest.raises(version_sync.VersionError, match=match):
        version_sync.read_pyproject_version(tmp_path)


def test_extract_project_version_rejects_non_dict_root() -> None:
    with pytest.raises(version_sync.VersionError, match="'project.version' not found"):
        version_sync._extract_project_version(["not", "a", "dict"], Path("pyproject.toml"))


def test_read_pyproject_version_strips_whitespace(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = " 4.2.1 "\n')
    assert version_sync.read_pyproject_version(tmp_path) == "4.2.1"


def test_read_file_version_returns_none_without_match(tmp_path: Path) -> None:
    root = _scratch_tree(tmp_path)
    vf = version_sync.VersionFile(
        "src/nextdns_mcp/__init__.py",
        version_sync.VERSION_FILES[1].pattern,
        version_sync.VERSION_FILES[1].template,
    )
    (root / vf.path).write_text("# no version here\n")
    assert version_sync.read_file_version(root, vf) is None


def test_apply_version_raises_on_an_unmatched_tracked_file(tmp_path: Path) -> None:
    root = _scratch_tree(tmp_path, alpine_label=UNMATCHED_LABEL)
    with pytest.raises(version_sync.VersionError, match="Dockerfile.alpine carries no version matching"):
        version_sync.apply_version(root, "4.2.2")


def test_apply_version_updates_changed_files_and_tolerates_identical_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _scratch_tree(tmp_path, version="4.2.2")
    # pyproject and __init__ already at 4.2.2; Dockerfiles still at 4.2.1.
    (root / "Dockerfile").write_text('LABEL org.opencontainers.image.version="4.2.1"\n')
    (root / "Dockerfile.alpine").write_text('LABEL org.opencontainers.image.version="4.2.1"\n')

    version_sync.apply_version(root, "4.2.2")
    err = capsys.readouterr().err
    assert "No change needed for pyproject.toml" in err
    assert "Updated Dockerfile" in err
    for vf in version_sync.VERSION_FILES:
        assert version_sync.read_file_version(root, vf) == "4.2.2"


def test_cmd_get_and_cmd_bump_with_and_without_baseline(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _scratch_tree(tmp_path, version="4.2.1")
    baseline = _scratch_tree(tmp_path / "base", version="4.2.0")

    assert version_sync.main(["get", "--root", str(root)]) == 0
    assert capsys.readouterr().out.strip() == "4.2.1"

    assert version_sync.main(["bump", "--label", "bump-patch", "--root", str(root)]) == 0
    assert capsys.readouterr().out.strip() == "4.2.2"

    # Bump from an explicit baseline without mutating the baseline.
    assert version_sync.main(["bump", "--label", "bump-minor", "--root", str(root), "--baseline", str(baseline)]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "4.3.0"
    assert "Bumping 4.2.0 -> 4.3.0" in captured.err
    assert version_sync.read_pyproject_version(baseline) == "4.2.0"
    for vf in version_sync.VERSION_FILES:
        assert version_sync.read_file_version(root, vf) == "4.3.0"


def test_main_reports_errors_on_stderr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert version_sync.main(["get", "--root", str(tmp_path / "missing")]) == 1
    err = capsys.readouterr().err
    assert "Error: pyproject.toml not found" in err


def test_cmd_check_passes_for_synced_incremented_tree(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = _scratch_tree(tmp_path / "base", version="4.2.0")
    root = _scratch_tree(tmp_path / "pr", version="4.2.1")

    assert version_sync.main(["check", "--root", str(root), "--baseline", str(baseline)]) == 0
    out = capsys.readouterr().out
    assert "Baseline Version: 4.2.0" in out
    assert "✅ All version strings are synced and incremented." in out


def test_cmd_check_fails_on_unreadable_tree(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = _scratch_tree(tmp_path / "base", version="4.2.0")
    assert version_sync.main(["check", "--root", str(tmp_path / "absent"), "--baseline", str(baseline)]) == 1
    assert "❌ Error extracting versions:" in capsys.readouterr().out


def test_cmd_check_reports_every_mismatch_and_non_increment(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = _scratch_tree(tmp_path / "base", version="4.2.1")
    root = _scratch_tree(
        tmp_path / "pr", version="4.2.1", alpine_label='LABEL org.opencontainers.image.version="4.2.0"\n'
    )
    (root / "src" / "nextdns_mcp" / "__init__.py").write_text('__version__ = "4.2.0"\n')

    assert version_sync.main(["check", "--root", str(root), "--baseline", str(baseline)]) == 1
    out = capsys.readouterr().out
    assert "must be greater than main (4.2.1)" in out
    assert "Mismatch: pyproject.toml (4.2.1) != src/nextdns_mcp/__init__.py (4.2.0)" in out
    assert "Mismatch: pyproject.toml (4.2.1) != Dockerfile.alpine (4.2.0)" in out


def test_changelog_has_version_heading(tmp_path: Path) -> None:
    """The heading check accepts the bracket heading (bare or dated) and rejects misses."""
    root = _scratch_tree(tmp_path, version="4.2.1")
    assert version_sync.changelog_has_version_heading(root, "4.2.1") is True
    (root / "CHANGELOG.md").write_text("# Changelog\n\n## [4.2.1] - 2026-12-17\n\n### Changed\n\n- entry\n")
    assert version_sync.changelog_has_version_heading(root, "4.2.1") is True
    assert version_sync.changelog_has_version_heading(root, "4.2.0") is False
    bare = tmp_path / "bare"
    bare.mkdir()
    assert version_sync.changelog_has_version_heading(bare, "4.2.1") is False


def test_cmd_check_never_blocks_on_the_changelog_heading(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The check subcommand does not guard CHANGELOG.md: the automated release
    PRs (version-bumper, weekly-maintenance) bump only the four version files,
    so a stale or missing heading must never block them."""
    baseline = _scratch_tree(tmp_path / "base", version="4.2.0")
    root = _scratch_tree(tmp_path / "pr", version="4.2.1", changelog_version="4.0.0")

    assert version_sync.main(["check", "--root", str(root), "--baseline", str(baseline)]) == 0

    (root / "CHANGELOG.md").unlink()
    assert version_sync.main(["check", "--root", str(root), "--baseline", str(baseline)]) == 0
    out = capsys.readouterr().out
    assert "✅ All version strings are synced and incremented." in out
    assert "CHANGELOG" not in out


def test_main_check_flag_verifies_changelog_heading(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--check`` passes with the heading, fails without it, and reports a missing pyproject.toml."""
    root = _scratch_tree(tmp_path, version="4.2.1")
    monkeypatch.chdir(root)
    assert version_sync.main(["--check"]) == 0
    assert "✅ CHANGELOG.md carries a ## [4.2.1] heading." in capsys.readouterr().out

    stale = _scratch_tree(tmp_path / "stale", version="4.2.1", changelog_version="4.0.0")
    monkeypatch.chdir(stale)
    assert version_sync.main(["--check"]) == 1
    assert "❌ CHANGELOG.md has no ## [4.2.1] heading" in capsys.readouterr().out

    bare = tmp_path / "bare-check"
    bare.mkdir()
    monkeypatch.chdir(bare)
    assert version_sync.main(["--check"]) == 1
    assert "Error: pyproject.toml not found" in capsys.readouterr().err


def test_main_rejects_check_with_subcommand_and_requires_a_command() -> None:
    """``--check`` is standalone, and a bare invocation still demands a subcommand."""
    with pytest.raises(SystemExit):
        version_sync.main(["--check", "get"])
    with pytest.raises(SystemExit):
        version_sync.main([])
