"""Keep the two Docker build inputs aligned with the uv release manifest."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RELEASE_FILE = REPO_ROOT / ".uv-release.json"
UV_IMAGE = re.compile(
    r"(?m)^ARG UV_IMAGE=ghcr\.io/astral-sh/uv:"
    r"(?P<version>[^@\s]+)@(?P<digest>sha256:[0-9a-f]{64})$",
)


def validate_release(version: str, digest: str) -> None:
    """Reject malformed values before they can become a Docker build argument."""
    if not re.fullmatch(r"[0-9A-Za-z.+-]+", version):
        raise ValueError(f"invalid uv version: {version!r}")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"invalid uv digest: {digest!r}")


def read_release(release_file: Path) -> tuple[str, str]:
    """Return the ``(version, digest)`` pair selected by the uv release manifest."""
    metadata = json.loads(release_file.read_text(encoding="utf-8"))
    version = str(metadata["version"])
    digest = str(metadata["digest"])
    validate_release(version, digest)
    return version, digest


def expected_reference(version: str, digest: str) -> str:
    return f"ghcr.io/astral-sh/uv:{version}@{digest}"


def sync_one(path: Path, expected: str, check: bool) -> bool:
    """Synchronize one Dockerfile. False means the generated argument was invalid."""
    source = path.read_text(encoding="utf-8")
    matches = list(UV_IMAGE.finditer(source))
    if len(matches) != 1:
        print(f"{path.name}: expected exactly one generated UV_IMAGE argument", file=sys.stderr)
        return False

    current = f"ghcr.io/astral-sh/uv:{matches[0].group('version')}@{matches[0].group('digest')}"
    if current == expected:
        return True
    if check:
        print(f"{path.name}: {current} != {expected}", file=sys.stderr)
        return False

    path.write_text(UV_IMAGE.sub(f"ARG UV_IMAGE={expected}", source, count=1), encoding="utf-8")
    print(f"{path.name}: updated to {expected}")
    return True


def sync(check: bool, repo_root: Path = REPO_ROOT) -> int:
    """Rewrite (or check) each Dockerfile's generated uv image argument."""
    version, digest = read_release(repo_root / ".uv-release.json")
    expected = expected_reference(version, digest)
    paths = (repo_root / "Dockerfile", repo_root / "Dockerfile.alpine")
    return 0 if all(sync_one(path, expected, check) for path in paths) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail instead of rewriting build inputs")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="repository whose inputs to sync")
    args = parser.parse_args(argv)
    return sync(args.check, args.repo_root)


if __name__ == "__main__":
    raise SystemExit(main())
