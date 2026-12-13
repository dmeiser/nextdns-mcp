"""Regression tests for ``scripts/version_sync.py`` (issue #1035).

``apply_version`` must reject a tracked file whose version pattern matches
more than once instead of rewriting every match.
"""

from pathlib import Path

import pytest

from scripts.version_sync import VersionError, apply_version

_VERSIONED_FILES = (
    "pyproject.toml",
    "src/nextdns_mcp/__init__.py",
    "Dockerfile",
    "Dockerfile.alpine",
)


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _make_root(root: Path, *, pyproject_version_lines: list[str], docker_version: str = "1.0.0") -> Path:
    """A throwaway checkout holding the four tracked version files."""
    _write(root, "pyproject.toml", "[project]\n" + "".join(f'version = "{v}"\n' for v in pyproject_version_lines))
    _write(root, "src/nextdns_mcp/__init__.py", f'__version__ = "{pyproject_version_lines[0]}"\n')
    _write(root, "Dockerfile", f'FROM scratch\nLABEL org.opencontainers.image.version="{docker_version}"\n')
    _write(root, "Dockerfile.alpine", f'FROM scratch\nLABEL org.opencontainers.image.version="{docker_version}"\n')
    return root


def test_apply_version_rejects_duplicate_version_line(tmp_path: Path) -> None:
    """A second matching line is rejected and leaves the file untouched (the reported defect)."""
    root = _make_root(tmp_path, pyproject_version_lines=["1.0.0", "2.0.0"])
    before = (root / "pyproject.toml").read_text()

    with pytest.raises(VersionError, match="carries 2 versions"):
        apply_version(root, "2.0.0")

    assert (root / "pyproject.toml").read_text() == before


def test_apply_version_rejects_many_duplicate_lines(tmp_path: Path) -> None:
    """The count is reported, so a large accidental block is still caught."""
    root = _make_root(tmp_path, pyproject_version_lines=["1.0.0"] + ["2.0.0"] * 3)

    with pytest.raises(VersionError, match="carries 4 versions"):
        apply_version(root, "3.0.0")


def test_apply_version_rejects_missing_version(tmp_path: Path) -> None:
    """A file with no matching line still raises."""
    root = _make_root(tmp_path, pyproject_version_lines=["1.0.0"])
    _write(root, "pyproject.toml", '[project]\nname = "nextdns-mcp"\n')

    with pytest.raises(VersionError, match="carries no version"):
        apply_version(root, "2.0.0")


def test_apply_version_rewrites_single_match_in_every_file(tmp_path: Path) -> None:
    """The single-match path still rewrites all four tracked files."""
    root = _make_root(tmp_path, pyproject_version_lines=["4.3.1"])

    apply_version(root, "4.3.2")

    assert 'version = "4.3.2"' in (root / "pyproject.toml").read_text()
    assert '__version__ = "4.3.2"' in (root / "src/nextdns_mcp/__init__.py").read_text()
    for name in ("Dockerfile", "Dockerfile.alpine"):
        assert 'LABEL org.opencontainers.image.version="4.3.2"' in (root / name).read_text()

    for name in _VERSIONED_FILES:
        assert "4.3.1" not in (root / name).read_text()
