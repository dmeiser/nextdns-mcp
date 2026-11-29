"""CI and image builds must resolve the same pinned ``uv`` release."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILES = (REPO_ROOT / "Dockerfile", REPO_ROOT / "Dockerfile.alpine")
ACTION = REPO_ROOT / ".github" / "actions" / "setup-python-uv" / "action.yml"

_UV_IMAGE = re.compile(r"COPY --from=ghcr\.io/astral-sh/uv:(?P<version>[^@]+)@sha256:(?P<digest>[0-9a-f]{64})")


def test_ci_uv_matches_the_digest_pinned_in_both_images() -> None:
    """A CI resolver must not drift from the ``uv`` shipped into published images."""
    images: list[tuple[str, str]] = []
    for dockerfile in DOCKERFILES:
        matches = list(_UV_IMAGE.finditer(dockerfile.read_text(encoding="utf-8")))
        assert matches, f"{dockerfile.name} does not copy a digest-pinned uv image"
        images.extend((match.group("version"), match.group("digest")) for match in matches)

    assert len(set(images)) == 1, f"the image builds do not use one digest-pinned uv release: {images}"

    action = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    action_version = action["inputs"]["uv-version"]["default"]
    assert action_version == images[0][0], (
        f"CI installs uv {action_version!r}, but the published images use {images[0][0]!r}"
    )

    setup_step = next(
        step for step in action["runs"]["steps"] if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
    )
    assert setup_step["with"]["version"] == "${{ inputs.uv-version }}", (
        "the action does not forward the pinned uv release"
    )

    python_step = next(step for step in action["runs"]["steps"] if step.get("name") == "Set up Python")
    assert 'echo "UV_PYTHON=$PYTHON_VERSION" >> "$GITHUB_ENV"' in python_step["run"], (
        "later uv commands may select a different runner interpreter"
    )
