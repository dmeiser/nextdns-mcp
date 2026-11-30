#!/usr/bin/env python3
"""Print the one release version selected by a uv metadata file."""

from __future__ import annotations

import json
import re
import sys

_VERSION = re.compile(r"[0-9][0-9A-Za-z.+-]*")


def main(argv: list[str]) -> int:
    manifest = argv[0] if argv else ""
    value = ""
    try:
        with open(manifest, encoding="utf-8") as handle:
            raw = json.loads(handle.read())["version"]
        if isinstance(raw, str):
            value = raw
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"cannot read uv release metadata {manifest}: {error}", file=sys.stderr)
    if not _VERSION.fullmatch(value):
        return 0
    print(value)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
