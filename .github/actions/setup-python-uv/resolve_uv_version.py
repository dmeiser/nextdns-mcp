#!/usr/bin/env python3
"""Print the one release version selected by a uv metadata file."""

from __future__ import annotations

import json
import re
import sys

_VERSION = re.compile(r"[0-9][0-9A-Za-z.+-]*")


def main(argv: list[str]) -> int:
    manifest = argv[0] if argv else ""
    try:
        with open(manifest, encoding="utf-8") as handle:
            raw = json.loads(handle.read())["version"]
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"cannot read uv release metadata {manifest}: {error}", file=sys.stderr)
        return 1
    if not isinstance(raw, str) or not _VERSION.fullmatch(raw):
        print(f"cannot read uv release metadata {manifest}: invalid version {raw!r}", file=sys.stderr)
        return 1
    print(raw)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
