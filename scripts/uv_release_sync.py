"""Keep the two Docker build inputs aligned with the uv release manifest.

``.uv-release.json`` is the single source of truth for the pinned uv version
and digest. ``--check`` (run by ``scripts/validate.sh`` and the unit-test
workflow) fails on any drift, so a manifest bump that never reaches the
Dockerfiles cannot slip through.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))  # pragma: no cover  # scripts/ is on sys.path under pytest

if TYPE_CHECKING:
    from scripts import release_json
else:
    import release_json

RELEASE_FILENAME = ".uv-release.json"
UV_IMAGE = re.compile(
    r"(?m)^ARG UV_IMAGE=ghcr\.io/astral-sh/uv:"
    r"(?P<version>[^@\s]+)@(?P<digest>sha256:[0-9a-f]{64})$",
)


def validate_release(version: str, digest: str) -> None:
    """Reject malformed values before they can become a Docker build argument."""
    if not re.fullmatch(r"[0-9][0-9A-Za-z.+-]*", version):
        raise ValueError(f"invalid uv version: {version!r}")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"invalid uv digest: {digest!r}")


def _validate_release_metadata(version: str, digest: str, release_file: Path) -> None:
    try:
        validate_release(version, digest)
    except ValueError as error:
        raise SystemExit(f"invalid uv release metadata in {release_file}: {error}") from error


def read_release(release_file: Path) -> tuple[str, str]:
    metadata = release_json.load_release_object(release_file, "uv")
    version = metadata.get("version")
    digest = metadata.get("digest")
    if version is None or digest is None:
        raise SystemExit(f"invalid uv release metadata in {release_file}: version and digest are required")
    if not isinstance(version, str) or not isinstance(digest, str):
        raise SystemExit(f"invalid uv release metadata in {release_file}: version and digest must be strings")
    _validate_release_metadata(version, digest, release_file)
    return version, digest


def expected_reference(version: str, digest: str) -> str:
    return f"ghcr.io/astral-sh/uv:{version}@{digest}"


def _read_dockerfile_matches(path: Path, source: str) -> re.Match[str] | None:
    matches = list(UV_IMAGE.finditer(source))
    if len(matches) != 1:
        print(f"{path.name}: expected exactly one generated UV_IMAGE argument", file=sys.stderr)
        return None
    return matches[0]


def _compare_dockerfile(path: Path, source: str, match: re.Match[str], expected: str, check: bool) -> bool:
    current = f"ghcr.io/astral-sh/uv:{match.group('version')}@{match.group('digest')}"
    if current == expected:
        return True
    if check:
        print(f"{path.name}: {current} != {expected}", file=sys.stderr)
        return False

    new_source = UV_IMAGE.sub(f"ARG UV_IMAGE={expected}", source, count=1)
    try:
        path.write_text(new_source, encoding="utf-8")
    except OSError as error:
        print(f"{path.name}: cannot write build input: {error}", file=sys.stderr)
        return False
    print(f"{path.name}: updated to {expected}")
    return True


def sync_one(path: Path, expected: str, check: bool) -> bool:
    """Synchronize one Dockerfile; False on any failure (read, match, check,
    or write) so the run fails closed instead of raising."""
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as error:
        print(f"{path.name}: cannot read build input: {error}", file=sys.stderr)
        return False
    match = _read_dockerfile_matches(path, source)
    return False if match is None else _compare_dockerfile(path, source, match, expected, check)


def sync(check: bool, repo_root: Path | None = None) -> int:
    root = repo_root or REPO_ROOT
    version, digest = read_release(root / RELEASE_FILENAME)
    expected = expected_reference(version, digest)
    paths = (root / "Dockerfile", root / "Dockerfile.alpine")
    results = [sync_one(path, expected, check) for path in paths]
    return 0 if all(results) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail instead of rewriting build inputs")
    parser.add_argument("--print-version", action="store_true", help="print the validated version instead of syncing")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="repository whose inputs to sync")
    args = parser.parse_args(argv)
    if args.print_version:
        version, _digest = read_release(args.repo_root / RELEASE_FILENAME)
        print(version)
        return 0
    return sync(args.check, args.repo_root)


if __name__ == "__main__":  # pragma: no cover  # script entry point; main() is tested in-process
    raise SystemExit(main())
