"""Unit tests for the Deno release-metadata resolver (scripts/deno_release_metadata.py).

Exercises version-file and release-manifest validation, per-architecture
checksum and Alpine revision lookup, and the CLI entry point against
synthetic inputs in a temporary directory.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from scripts import deno_release_metadata as drm

X86_HASH = "a" * 64
ARM_HASH = "b" * 64


def _write_inputs(
    tmp_path: Path,
    version: str = "2.7.4",
    manifest: object | None = None,
) -> tuple[Path, Path]:
    version_file = tmp_path / ".dvmrc"
    version_file.write_text(f"{version}\n", encoding="utf-8")
    if manifest is None:
        manifest = {
            "releases": {
                version: {
                    "alpine_revision": "r0",
                    "sha256": {"x86_64": X86_HASH, "aarch64": ARM_HASH},
                }
            }
        }
    release_file = tmp_path / ".deno-release.json"
    release_file.write_text(json.dumps(manifest), encoding="utf-8")
    return release_file, version_file


@pytest.fixture
def run_cli(monkeypatch: pytest.MonkeyPatch):
    def _run(*argv: str) -> int:
        monkeypatch.setattr(sys, "argv", ["deno_release_metadata.py", *argv])
        return drm.main()

    return _run


@pytest.mark.parametrize("field", ["version", "x86_64", "aarch64", "alpine_revision"])
def test_main_resolves_every_supported_field(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], run_cli, field: str
) -> None:
    release_file, version_file = _write_inputs(tmp_path)

    assert run_cli(str(release_file), str(version_file), field) == 0
    expected = {
        "version": "2.7.4",
        "x86_64": X86_HASH,
        "aarch64": ARM_HASH,
        "alpine_revision": "r0",
    }[field]
    assert capsys.readouterr().out.strip() == expected


def test_version_lookup_requires_release_metadata(tmp_path: Path, run_cli) -> None:
    """The version branch validates the release file before printing (issue #1265)."""
    version_file = tmp_path / ".dvmrc"
    version_file.write_text("2.7.4\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="cannot read Deno release metadata"):
        run_cli(str(tmp_path / "absent.json"), str(version_file), "version")


@pytest.mark.parametrize("content", ["v2.7.4\n", "2.7\n", "2.7.4.1\n", "\n"])
def test_invalid_version_file_fails_before_metadata_lookup(tmp_path: Path, content: str, run_cli) -> None:
    release_file, version_file = _write_inputs(tmp_path)
    version_file.write_text(content, encoding="utf-8")

    with pytest.raises(SystemExit, match="invalid Deno version"):
        run_cli(str(release_file), str(version_file), "x86_64")


def test_undecodable_version_file_names_the_path(tmp_path: Path, run_cli) -> None:
    release_file, version_file = _write_inputs(tmp_path)
    version_file.write_bytes("2.7.4\n".encode("utf-16"))

    with pytest.raises(SystemExit, match="cannot read Deno version file"):
        run_cli(str(release_file), str(version_file), "version")


def test_undecodable_release_file_names_the_path(tmp_path: Path, run_cli) -> None:
    release_file, version_file = _write_inputs(tmp_path)
    release_file.write_bytes(json.dumps({"releases": {}}).encode("utf-16"))

    with pytest.raises(SystemExit, match="cannot read Deno release metadata"):
        run_cli(str(release_file), str(version_file), "x86_64")


@pytest.mark.parametrize(
    ("manifest", "field", "match"),
    [
        (["not", "an", "object"], "x86_64", "expected a JSON object"),
        ({}, "x86_64", "missing Deno release metadata for version 2.7.4"),
        ({"releases": ["not-a-dict"]}, "x86_64", "missing Deno release metadata for version 2.7.4"),
        ({"releases": {"2.7.4": "not-a-dict"}}, "x86_64", "missing Deno release metadata for version 2.7.4"),
        (
            {"releases": {"2.7.4": {"sha256": "not-a-dict", "alpine_revision": "r0"}}},
            "x86_64",
            "invalid Deno x86_64 checksum metadata",
        ),
        (
            {"releases": {"2.7.4": {"sha256": {"x86_64": "A" * 64}}}},
            "x86_64",
            "invalid Deno x86_64 checksum metadata",
        ),
        (
            {"releases": {"2.7.4": {"sha256": {"x86_64": "a" * 63}}}},
            "x86_64",
            "invalid Deno x86_64 checksum metadata",
        ),
        (
            {"releases": {"2.7.4": {"sha256": {"x86_64": 42}}}},
            "x86_64",
            "invalid Deno x86_64 checksum metadata",
        ),
        (
            {"releases": {"2.7.4": {"sha256": {"x86_64": X86_HASH}, "alpine_revision": "0"}}},
            "alpine_revision",
            "invalid Alpine revision metadata",
        ),
        (
            {"releases": {"2.7.4": {"sha256": {"x86_64": X86_HASH}}}},
            "alpine_revision",
            "invalid Alpine revision metadata",
        ),
    ],
)
def test_invalid_release_metadata_fails_closed(
    tmp_path: Path, manifest: object, field: str, match: str, run_cli
) -> None:
    release_file, version_file = _write_inputs(tmp_path, manifest=manifest)
    with pytest.raises(SystemExit, match=match):
        run_cli(str(release_file), str(version_file), field)


def test_bumped_version_cannot_reuse_previous_release_metadata(tmp_path: Path, run_cli) -> None:
    release_file, version_file = _write_inputs(tmp_path)
    version_file.write_text("9.9.9\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="missing Deno release metadata for version 9.9.9"):
        run_cli(str(release_file), str(version_file), "alpine_revision")


def test_cli_rejects_unknown_field(tmp_path: Path, run_cli) -> None:
    release_file, version_file = _write_inputs(tmp_path)
    with pytest.raises(SystemExit) as exc:
        run_cli(str(release_file), str(version_file), "sha512")
    assert exc.value.code == 2
