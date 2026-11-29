"""CI and image builds must resolve the same pinned ``uv`` release."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILES = (REPO_ROOT / "Dockerfile", REPO_ROOT / "Dockerfile.alpine")
ACTION = REPO_ROOT / ".github" / "actions" / "setup-python-uv" / "action.yml"
RELEASE_FILE = REPO_ROOT / ".uv-release.json"

_UV_IMAGE = re.compile(
    r"^ARG UV_IMAGE=ghcr\.io/astral-sh/uv:(?P<version>[^@]+)@(?P<digest>sha256:(?P<raw_digest>[0-9a-f]{64}))$",
    re.MULTILINE,
)


def test_ci_uv_matches_the_digest_pinned_in_both_images() -> None:
    """A CI resolver must not drift from the ``uv`` shipped into published images."""
    images: list[tuple[str, str]] = []
    for dockerfile in DOCKERFILES:
        matches = list(_UV_IMAGE.finditer(dockerfile.read_text(encoding="utf-8")))
        assert matches, f"{dockerfile.name} does not declare a digest-pinned uv image argument"
        images.extend((match.group("version"), f"sha256:{match.group('raw_digest')}") for match in matches)

    assert len(set(images)) == 1, f"the image builds do not use one digest-pinned uv release: {images}"

    release = json.loads(RELEASE_FILE.read_text(encoding="utf-8"))
    assert (release["version"], release["digest"]) == images[0], (
        f"the CI release manifest resolves {release!r}, but the published images use {images[0]!r}"
    )

    action = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    assert action["inputs"]["uv-version"]["default"] == "", (
        "the action must not carry a second hand-maintained uv version default"
    )

    resolve_step = next(step for step in action["runs"]["steps"] if step.get("name") == "Resolve uv version")
    assert ".uv-release.json" in resolve_step["run"], "the action does not consume the shared uv release manifest"

    setup_step = next(
        step for step in action["runs"]["steps"] if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
    )
    assert setup_step["with"]["version"] == "${{ env.UV_VERSION }}", (
        "the action does not forward the resolved uv release"
    )
    assert setup_step["with"]["python-version"] == "${{ inputs.python-version }}", (
        "setup-uv can create its venv from an unintended runner interpreter"
    )

    python_step = next(step for step in action["runs"]["steps"] if step.get("name") == "Set up Python")
    assert 'echo "UV_PYTHON=$PYTHON_VERSION" >> "$GITHUB_ENV"' in python_step["run"], (
        "later uv commands may select a different runner interpreter"
    )
