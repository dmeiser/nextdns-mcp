#!/usr/bin/env python3
"""Shared version CLI for the release workflows (issue #770).

Single owner of the version get/bump/check logic that used to be inlined,
with drift, across five workflows: ``version-bumper.yml``,
``weekly-maintenance.yml``, ``version-guard.yml``, ``docker-publish.yml``
and ``auto-release.yml``.

The release version lives in four tracked files (``uv.lock`` is re-locked by
the caller after a bump): ``pyproject.toml``, ``src/nextdns_mcp/__init__.py``,
``Dockerfile`` and ``Dockerfile.alpine``.

Subcommands:
    get    print the project version from pyproject.toml
    bump   compute the next version from a baseline and rewrite the four files
    check  verify the four files agree and are ahead of a baseline checkout

The ``check`` subcommand deliberately does not guard ``CHANGELOG.md``: the
automated release PRs (``version-bumper.yml``, ``weekly-maintenance.yml``)
bump only the four version files and ``uv.lock``, so a heading requirement
there would block every one of them forever. The standalone ``--check`` flag
verifies the other release-facing artifact: that ``CHANGELOG.md`` carries a
``## [<version>]`` heading for the current ``pyproject.toml`` version.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path


class VersionError(Exception):
    """A version could not be read, computed or applied."""


@dataclass(frozen=True)
class VersionFile:
    """One tracked file carrying the release version."""

    path: str
    pattern: re.Pattern[str]
    template: str


VERSION_FILES: tuple[VersionFile, ...] = (
    VersionFile(
        "pyproject.toml",
        re.compile(r'^version\s*=\s*"([^"]*)"', re.MULTILINE),
        'version = "{version}"',
    ),
    VersionFile(
        "src/nextdns_mcp/__init__.py",
        re.compile(r'__version__\s*=\s*["\']([^"\']+)["\']'),
        '__version__ = "{version}"',
    ),
    VersionFile(
        "Dockerfile",
        re.compile(r'LABEL org\.opencontainers\.image\.version=["\']([^"\']+)["\']'),
        'LABEL org.opencontainers.image.version="{version}"',
    ),
    VersionFile(
        "Dockerfile.alpine",
        re.compile(r'LABEL org\.opencontainers\.image\.version=["\']([^"\']+)["\']'),
        'LABEL org.opencontainers.image.version="{version}"',
    ),
)


def _load_pyproject(path: Path) -> dict[str, object]:
    """Parse ``path`` as TOML, raising ``VersionError`` on failure."""
    try:
        with path.open("rb") as handle:
            loaded: dict[str, object] = tomllib.load(handle)
            return loaded
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise VersionError(f"invalid TOML in {path}: {exc}") from exc


def _extract_project_version(data: object, path: Path) -> str:
    """Pull ``project.version`` out of a parsed pyproject dict."""
    if not isinstance(data, dict):
        raise VersionError(f"'project.version' not found in {path}")
    project = data.get("project")
    if not isinstance(project, dict):
        raise VersionError(f"'project.version' not found in {path}")
    version = project.get("version")
    if not isinstance(version, str) or not version.strip():
        raise VersionError("'project.version' is empty or not a string")
    stripped: str = version.strip()
    return stripped


def read_pyproject_version(root: Path) -> str:
    """The project version declared in ``root/pyproject.toml``."""
    path = root / "pyproject.toml"
    if not path.is_file():
        raise VersionError(f"pyproject.toml not found at {path}")
    data = _load_pyproject(path)
    return _extract_project_version(data, path)


def read_file_version(root: Path, version_file: VersionFile) -> str | None:
    """The version currently recorded in one tracked file, or None when absent."""
    match = version_file.pattern.search((root / version_file.path).read_text())
    found: str | None = match.group(1) if match else None
    return found


def _parse_semver(current: str) -> tuple[int, int, int]:
    """Parse ``current`` into (major, minor, patch), raising on failure."""
    parts = current.split(".")
    if len(parts) != 3:
        raise VersionError(f"cannot bump non-semver version {current!r}")
    try:
        return (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        raise VersionError(f"cannot bump non-semver version {current!r}") from None


def bump_version(current: str, label: str) -> str:
    """The next version for a ``bump-*`` label, applied to ``current``."""
    major, minor, patch = _parse_semver(current)
    if label == "bump-major":
        return f"{major + 1}.0.0"
    if label == "bump-minor":
        return f"{major}.{minor + 1}.0"
    if label == "bump-patch":
        return f"{major}.{minor}.{patch + 1}"
    raise VersionError(f"unknown bump label {label!r}")


def apply_version(root: Path, version: str) -> None:
    """Rewrite the release version in every tracked file under ``root``."""
    for version_file in VERSION_FILES:
        path = root / version_file.path
        old = path.read_text()
        matches = version_file.pattern.findall(old)
        if len(matches) == 0:
            raise VersionError(f"{version_file.path} carries no version matching {version_file.pattern.pattern!r}")
        if len(matches) != 1:
            raise VersionError(
                f"{version_file.path} carries {len(matches)} versions matching "
                f"{version_file.pattern.pattern!r}, expected exactly one"
            )
        replacement = version_file.template.format(version=version)
        new = version_file.pattern.sub(replacement, old, count=1)
        if old != new:
            path.write_text(new)
            print(f"✅ Updated {version_file.path}", file=sys.stderr)
        else:
            print(f"⚠️ No change needed for {version_file.path}", file=sys.stderr)


def normalize_version(version: str) -> tuple[int, int, int] | None:
    """(major, minor, patch) as integers; suffixes like ``-rc.1`` are ignored."""
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", version)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def changelog_has_version_heading(root: Path, version: str) -> bool:
    """True when ``root/CHANGELOG.md`` carries a ``## [<version>]`` release heading."""
    path = root / "CHANGELOG.md"
    if not path.is_file():
        return False
    heading = re.compile(r"^##\s*\[\s*" + re.escape(version) + r"\s*\]", re.MULTILINE)
    return heading.search(path.read_text(encoding="utf-8")) is not None


def is_greater(v1: str, v2: str) -> bool:
    """True when ``v1`` is a newer version than ``v2`` (string fallback when unparsable)."""
    t1, t2 = normalize_version(v1), normalize_version(v2)
    if t1 is None or t2 is None:
        return v1 > v2
    return t1 > t2


def cmd_get(args: argparse.Namespace) -> int:
    """Print the project version; the sole stdout line, for shell capture."""
    print(read_pyproject_version(Path(args.root)))
    return 0


def cmd_bump(args: argparse.Namespace) -> int:
    """Bump from the baseline version and rewrite the tracked files."""
    root = Path(args.root)
    baseline = Path(args.baseline) if args.baseline else root
    current = read_pyproject_version(baseline)
    next_version = bump_version(current, args.label)
    print(f"Bumping {current} -> {next_version} (due to {args.label})", file=sys.stderr)
    apply_version(root, next_version)
    print(next_version)
    return 0


def _collect_version_errors(project_version: str, baseline_version: str, versions: dict[str, str | None]) -> list[str]:
    """The list of guard failures for the given versions (empty when clean).

    ``CHANGELOG.md`` is deliberately not one of them: the automated release
    PRs bump the four version files without touching the changelog, and the
    standalone ``--check`` path owns the heading guard instead.
    """
    errors: list[str] = []
    if not is_greater(project_version, baseline_version):
        errors.append(f"Version in pyproject.toml ({project_version}) must be greater than main ({baseline_version}).")
    for path, version in versions.items():
        if version != project_version:
            errors.append(f"Mismatch: pyproject.toml ({project_version}) != {path} ({version})")
    return errors


def _extract_check_versions(root: Path, baseline: Path) -> tuple[str, str, dict[str, str | None]]:
    """Read baseline/PR versions, raising ``VersionError`` on failure."""
    baseline_version = read_pyproject_version(baseline)
    project_version = read_pyproject_version(root)
    versions = {
        version_file.path: read_file_version(root, version_file)
        for version_file in VERSION_FILES
        if version_file.path != "pyproject.toml"
    }
    return baseline_version, project_version, versions


def cmd_check(args: argparse.Namespace) -> int:
    """Verify the tracked files agree with each other and exceed the baseline."""
    root = Path(args.root)
    baseline = Path(args.baseline)
    try:
        baseline_version, project_version, versions = _extract_check_versions(root, baseline)
    except (OSError, VersionError) as exc:
        print(f"❌ Error extracting versions: {exc}")
        return 1

    print(f"Baseline Version: {baseline_version}")
    print(f"PR pyproject.toml: {project_version}")
    for path, version in versions.items():
        print(f"PR {path}: {version}")

    errors = _collect_version_errors(project_version, baseline_version, versions)

    if errors:
        print("\n🚨 Version Guard Failed:")
        for error in errors:
            print(f"  - {error}")
        print("\nAdd a 'bump-*' label to auto-fix or update manually.")
        return 1

    print("\n✅ All version strings are synced and incremented.")
    return 0


def cmd_check_changelog(root: Path) -> int:
    """Verify ``root/CHANGELOG.md`` carries a heading for the pyproject.toml version."""
    version = read_pyproject_version(root)
    if not changelog_has_version_heading(root, version):
        print(f"❌ CHANGELOG.md has no ## [{version}] heading for version {version}.")
        return 1
    print(f"✅ CHANGELOG.md carries a ## [{version}] heading.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="version_sync.py",
        description="Shared version get/bump/check CLI for the release workflows.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify CHANGELOG.md carries a heading for the pyproject.toml version in the current directory",
    )
    sub = parser.add_subparsers(dest="command")

    get = sub.add_parser("get", help="print the project version from pyproject.toml")
    get.add_argument("--root", default=".", help="checkout root to read (default: current directory)")
    get.set_defaults(func=cmd_get)

    bump = sub.add_parser("bump", help="bump the version and rewrite the tracked files")
    bump.add_argument("--label", required=True, choices=["bump-patch", "bump-minor", "bump-major"])
    bump.add_argument("--root", default=".", help="checkout root to rewrite (default: current directory)")
    bump.add_argument(
        "--baseline", default=None, help="checkout root to read the current version from (default: --root)"
    )
    bump.set_defaults(func=cmd_bump)

    check = sub.add_parser("check", help="verify the tracked files agree and exceed the baseline")
    check.add_argument("--root", default=".", help="checkout root to validate (default: current directory)")
    check.add_argument("--baseline", required=True, help="baseline checkout root the version must exceed")
    check.set_defaults(func=cmd_check)

    args = parser.parse_args(argv)
    try:
        if args.check:
            if args.command is not None:
                parser.error("--check runs standalone; do not combine it with a subcommand")
            return cmd_check_changelog(Path("."))
        if args.command is None:
            parser.error("the following arguments are required: command")
        return int(args.func(args))
    except (OSError, VersionError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover  # script entry point; main() is tested in-process
    sys.exit(main())
