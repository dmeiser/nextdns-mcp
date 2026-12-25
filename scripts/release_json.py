"""Shared JSON-object release-file loader.

SPDX-License-Identifier: MIT

This module holds the one implementation of loading a JSON-object release file
used by ``uv_release_sync.py`` (the uv manifest) and ``deno_release_metadata.py``
(the Deno manifest). It is stdlib-only so it runs before ``uv`` is installed.

The Docker build copies ``scripts/deno_release_metadata.py`` into ``./`` and runs
it directly, so this module is copied alongside it and imported as a top-level
``release_json`` module inside the container. In the repository it is imported as
``scripts.release_json`` by the unit tests and the container runner.
"""

from __future__ import annotations

import json
from pathlib import Path


def load_release_object(release_file: Path, label: str) -> dict[str, object]:
    """Load the JSON object in ``release_file``, or fail closed naming ``label``."""
    try:
        metadata = json.loads(release_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SystemExit(f"cannot read {label} release metadata {release_file}: {error}") from error
    if not isinstance(metadata, dict):
        raise SystemExit(f"invalid {label} release metadata in {release_file}: expected a JSON object")
    loaded: dict[str, object] = metadata
    return loaded
