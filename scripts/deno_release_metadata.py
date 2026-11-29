#!/usr/bin/env python3
"""Resolve the release metadata selected by ``.dvmrc``.

``.dvmrc`` chooses the Deno release used by the images and CI. The per-asset
checksums and Alpine package revision are release-specific inputs, so they are
kept in ``.deno-release.json`` under the version rather than as independent
build arguments. Bumping ``.dvmrc`` without adding its metadata therefore fails
at the beginning of the image build with a precise error instead of fetching an
archive and failing at the checksum comparison.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

_EXACT_VERSION = re.compile(r"\A[0-9]+\.[0-9]+\.[0-9]+\Z")
_SHA256 = re.compile(r"\A[0-9a-f]{64}\Z")
_ALPINE_REVISION = re.compile(r"\Ar[0-9]+\Z")


def _read_version(version_file: Path) -> str:
    try:
        version = version_file.read_text(encoding="utf-8").strip()
    except (OSError, ValueError) as error:
        raise SystemExit(f"cannot read Deno version file {version_file}: {error}") from error

    if not _EXACT_VERSION.fullmatch(version):
        raise SystemExit(f"invalid Deno version in {version_file}: {version!r} (expected X.Y.Z)")
    return version


def _read_release_file(release_file: Path) -> dict[str, object]:
    try:
        documents = json.loads(release_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SystemExit(f"cannot read Deno release metadata {release_file}: {error}") from error
    if not isinstance(documents, dict):
        raise SystemExit(f"invalid Deno release metadata in {release_file}: expected a JSON object")
    return documents


def _release_for_version(release_file: Path, version: str) -> dict[str, object]:
    releases = _read_release_file(release_file).get("releases")
    release = releases.get(version) if isinstance(releases, dict) else None
    if not isinstance(release, dict):
        raise SystemExit(f"missing Deno release metadata for version {version} in {release_file}")
    return release


def _resolve_value(release: dict[str, object], field: str) -> object:
    if field == "alpine_revision":
        return release.get(field)
    hashes = release.get("sha256")
    return hashes.get(field) if isinstance(hashes, dict) else None


def _validate_value(value: object, field: str, version: str) -> str:
    is_revision = field == "alpine_revision"
    pattern = _ALPINE_REVISION if is_revision else _SHA256
    label = "Alpine revision" if is_revision else f"Deno {field} checksum"
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise SystemExit(f"invalid {label} metadata for version {version}: {value!r}")
    return value


def _lookup(release_file: Path, version: str, field: str) -> str:
    release = _release_for_version(release_file, version)
    return _validate_value(_resolve_value(release, field), field, version)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release_file", type=Path)
    parser.add_argument("version_file", type=Path)
    parser.add_argument("field", choices=("version", "x86_64", "aarch64", "alpine_revision"))
    args = parser.parse_args()

    version = _read_version(args.version_file)
    if args.field == "version":
        print(version)
        return 0

    print(_lookup(args.release_file, version, args.field))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
