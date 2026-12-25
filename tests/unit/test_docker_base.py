"""Unit tests for scripts/docker_base.py.

Pure-Python coverage of the variant manifest, Dockerfile ARG parsing, Docker
Hub naming rules, HTTP weather-vs-permanent classification, resolve/drift
commands, and BuildKit provenance verification — no registry or container
needed.
"""

from __future__ import annotations

import argparse
import email.message
import http.client
import io
import json
import urllib.error
from pathlib import Path
from typing import Any, Self

import pytest

from scripts import docker_base as db

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
HEX_A = "a" * 64
HEX_B = "b" * 64


class _Response:
    def __init__(self, body: bytes | Exception = b"{}", headers: dict[str, str] | None = None) -> None:
        self._body = body
        msg = email.message.Message()
        for key, value in (headers or {}).items():
            msg[key] = value
        self.headers = msg

    def read(self) -> bytes:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://registry-1.docker.io", code, "err", email.message.Message(), io.BytesIO(b""))


def _slim_pin_text() -> str:
    return f"# syntax=docker/dockerfile:1\nARG SLIM_BASE=python:3.14-slim@{DIGEST_A}\nFROM ${{SLIM_BASE}}\n"


def _alpine_pin_text() -> str:
    return f"ARG ALPINE_BASE=alpine:3.22@{DIGEST_A}\nFROM ${{ALPINE_BASE}}\n"


def _write_checkout(root: Path) -> None:
    (root / "Dockerfile").write_text(_slim_pin_text(), encoding="utf-8")
    (root / "Dockerfile.alpine").write_text(_alpine_pin_text(), encoding="utf-8")


def test_matrix_payload_and_variant_lookup() -> None:
    payload = db.matrix_payload()
    assert [row["variant"] for row in payload["include"]] == ["slim", "alpine"]
    assert payload["include"][1] == {
        "variant": "alpine",
        "dockerfile": "Dockerfile.alpine",
        "base_arg": "ALPINE_BASE",
        "floating_tag": "alpine",
        "nightly_tag": "nightly-alpine",
        "tag_suffix": "-alpine",
    }
    assert db._find_variant("slim") is db.VARIANTS[0]
    with pytest.raises(db.BaseConfigError, match="unknown variant"):
        db._find_variant("windows")

    assert db._lookup_variant("slim", "Dockerfile", "SLIM_BASE") is db.VARIANTS[0]
    with pytest.raises(db.BaseConfigError, match="not the Dockerfile"):
        db._lookup_variant("slim", "Dockerfile.alpine", "SLIM_BASE")
    with pytest.raises(db.BaseConfigError, match="not the pin ARG"):
        db._lookup_variant("slim", "Dockerfile", "ALPINE_BASE")


def test_normalize_and_parse_pinned_base() -> None:
    ref = db.normalize_base_reference("docker.io/library/python:3.14-slim", DIGEST_A, "SLIM_BASE")
    assert (ref.reference, ref.scope, ref.tag, ref.old_digest) == (
        "python:3.14-slim",
        "library/python",
        "3.14-slim",
        DIGEST_A,
    )
    org_ref = db.normalize_base_reference("myorg/python:3.14-slim", DIGEST_A, "SLIM_BASE")
    assert (org_ref.reference, org_ref.scope) == ("myorg/python:3.14-slim", "myorg/python")

    for bad in ("python", ":3.14"):
        with pytest.raises(db.BaseConfigError, match="not a name:tag"):
            db.normalize_base_reference(bad, DIGEST_A, "SLIM_BASE")
    with pytest.raises(db.BaseConfigError, match="no repository"):
        db.normalize_base_reference("docker.io/:3.14-slim", DIGEST_A, "SLIM_BASE")
    with pytest.raises(db.BaseConfigError, match="another registry"):
        db.normalize_base_reference("ghcr.io/org/python:3.14-slim", DIGEST_A, "SLIM_BASE")
    with pytest.raises(db.BaseConfigError, match="another registry"):
        db.normalize_base_reference("localhost:5000/python:3.14-slim", DIGEST_A, "SLIM_BASE")
    # A non-registry-looking namespace is kept as a repository name.
    assert db._split_hub_name("python:3.14-slim", "SLIM_BASE") == "python:3.14-slim"
    assert db._split_hub_name("docker.io/python:3.14-slim", "SLIM_BASE") == "python:3.14-slim"
    assert db._strip_official_namespace("library/org/python") == "library/org/python"

    pin = db.parse_pinned_base(_slim_pin_text(), db.VARIANTS[0])
    assert pin.arg_line == f"ARG SLIM_BASE=python:3.14-slim@{DIGEST_A}"
    assert pin.base.old_digest == DIGEST_A

    with pytest.raises(db.BaseConfigError, match="has no global ARG"):
        db.parse_pinned_base("FROM python:3.14-slim\n", db.VARIANTS[0])
    with pytest.raises(db.BaseConfigError, match="not digest-pinned"):
        db.parse_pinned_base("ARG SLIM_BASE=python:3.14-slim\n", db.VARIANTS[0])
    with pytest.raises(db.BaseConfigError, match="not digest-pinned"):
        db.parse_pinned_base("ARG SLIM_BASE=python:3.14-slim@sha256:deadbeef\n", db.VARIANTS[0])


def test_index_media_types_and_transient_status() -> None:
    assert db.is_multi_arch_index("application/vnd.oci.image.index.v1+json; charset=utf-8")
    assert db.is_multi_arch_index("application/vnd.docker.distribution.manifest.list.v2+json")
    assert not db.is_multi_arch_index("application/vnd.oci.image.manifest.v1+json")
    assert not db.is_multi_arch_index("")

    for code in (408, 429, 500, 503):
        assert db._is_transient_status(code) is True
    for code in (400, 401, 404):
        assert db._is_transient_status(code) is False


def test_open_fetch_headers_and_json_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "scripts.docker_base.urllib.request.urlopen", lambda req, timeout: _Response(b'{"token": "tok"}')
    )
    assert db._fetch_json_body("https://example", {}) == {"token": "tok"}
    with db._open("https://example", {}) as resp:
        assert resp.headers.get("docker-content-digest") is None
    msg = db._fetch_headers("https://example", {})
    assert isinstance(msg, email.message.Message)

    for err in (
        urllib.error.URLError("down"),
        TimeoutError("slow"),
        OSError("reset"),
        http.client.HTTPException("bad"),
    ):
        monkeypatch.setattr(
            "scripts.docker_base.urllib.request.urlopen", lambda req, timeout, e=err: (_ for _ in ()).throw(e)
        )
        with pytest.raises(db.RegistryWeatherError):
            db._fetch_json_body("https://example", {})

    monkeypatch.setattr(
        "scripts.docker_base.urllib.request.urlopen", lambda req, timeout: (_ for _ in ()).throw(_http_error(503))
    )
    with pytest.raises(db.RegistryWeatherError):
        db._fetch_headers("https://example", {})
    monkeypatch.setattr(
        "scripts.docker_base.urllib.request.urlopen", lambda req, timeout: (_ for _ in ()).throw(_http_error(404))
    )
    with pytest.raises(db.RegistryPermanentError):
        db._fetch_headers("https://example", {})

    # Truncated transport reads are weather; malformed JSON is permanent.
    monkeypatch.setattr(
        "scripts.docker_base.urllib.request.urlopen", lambda req, timeout: _Response(http.client.HTTPException("cut"))
    )
    with pytest.raises(db.RegistryWeatherError, match="incomplete response"):
        db._fetch_json_body("https://example", {})
    for bad_body in (b"{not-json", b"\xff\xfe"):
        monkeypatch.setattr("scripts.docker_base.urllib.request.urlopen", lambda req, timeout, b=bad_body: _Response(b))
        with pytest.raises(db.RegistryPermanentError, match="not valid JSON"):
            db._fetch_json_body("https://example", {})


def test_token_and_index_header_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "_fetch_json_body", lambda url, headers: [])
    with pytest.raises(db.RegistryPermanentError, match="not a JSON object"):
        db.fetch_pull_token("library/python")
    monkeypatch.setattr(db, "_fetch_json_body", lambda url, headers: {"access_token": "x"})
    with pytest.raises(db.RegistryPermanentError, match="returned no token"):
        db.fetch_pull_token("library/python")
    monkeypatch.setattr(db, "_fetch_json_body", lambda url, headers: {"token": "tok"})
    assert db.fetch_pull_token("library/python") == "tok"

    headers = email.message.Message()
    with pytest.raises(db.RegistryPermanentError, match="sha256 content digest"):
        db._require_index_digest("library/python", "3.14-slim", headers)
    headers["docker-content-digest"] = DIGEST_A
    assert db._require_index_digest("library/python", "3.14-slim", headers) == DIGEST_A

    with pytest.raises(db.RegistryPermanentError, match="no media type"):
        db._require_index_media_type("library/python", "3.14-slim", headers)
    headers["content-type"] = "application/vnd.oci.image.index.v1+json"
    db._require_index_media_type("library/python", "3.14-slim", headers)
    assert db._validate_index_headers("library/python", "3.14-slim", headers) == DIGEST_A

    monkeypatch.setattr(db, "fetch_pull_token", lambda scope: "tok")
    monkeypatch.setattr(db, "_fetch_headers", lambda url, hdrs: headers)
    assert db.fetch_index_digest("library/python", "3.14-slim") == DIGEST_A


def test_github_output_and_cmd_matrix(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_file = tmp_path / "out.txt"
    db._append_github_output(str(out_file), ["a=1", "b=2"])
    assert out_file.read_text(encoding="utf-8") == "a=1\nb=2\n"
    db._append_github_output(None, ["c=3"])
    assert capsys.readouterr().out == "c=3\n"

    assert db.cmd_matrix(argparse.Namespace()) == 0
    assert json.loads(capsys.readouterr().out) == db.matrix_payload()


def test_cmd_resolve_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(tmp_path)
    dockerfile = Path("Dockerfile")
    dockerfile.write_text(_slim_pin_text(), encoding="utf-8")
    out = tmp_path / "gh_out.txt"

    # Unknown variant -> config error, exit 1.
    args = argparse.Namespace(variant="bad", dockerfile=str(dockerfile), arg="SLIM_BASE", github_output=str(out))
    assert db.cmd_resolve(args) == 1
    assert "::error::unknown variant" in capsys.readouterr().out

    # Registry failure -> warning, empty digest, exit 0.
    def _weather(scope: str, tag: str) -> str:
        raise db.RegistryWeatherError("timeout")

    monkeypatch.setattr(db, "fetch_index_digest", _weather)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    args = argparse.Namespace(variant="slim", dockerfile=str(dockerfile), arg="SLIM_BASE", github_output="")
    assert db.cmd_resolve(args) == 0
    captured = capsys.readouterr().out
    assert "::warning::" in captured
    assert "reference=python:3.14-slim\n" in captured
    assert "digest=\n" in captured

    # Success via GITHUB_OUTPUT env var.
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(db, "fetch_index_digest", lambda scope, tag: DIGEST_B)
    assert db.cmd_resolve(args) == 0
    text = out.read_text(encoding="utf-8")
    assert "reference=python:3.14-slim\n" in text
    assert f"digest={DIGEST_B}\n" in text
    assert "Resolved python:3.14-slim" in capsys.readouterr().out

    # Missing Dockerfile -> exit 1.
    args.dockerfile = str(tmp_path / "absent")
    assert db.cmd_resolve(args) == 1
    assert "::error::" in capsys.readouterr().out


def test_load_built_bases_and_evaluate_pin() -> None:
    for bad in ("not json", "[]", "{}"):
        with pytest.raises(db.BaseConfigError, match="recorded no base digests"):
            db._load_built_bases(bad)
    assert db._load_built_bases('{"python:3.14-slim": "' + HEX_A + '"}') == {"python:3.14-slim": HEX_A}

    pin = db.parse_pinned_base(_slim_pin_text(), db.VARIANTS[0])
    built = {"python:3.14-slim": DIGEST_A}
    warnings: list[str] = []

    def _weather(scope: str, tag: str) -> str:
        raise db.RegistryWeatherError("down")

    assert db._evaluate_pin(pin, built, _weather, warnings) == (None, None, "library/python:3.14-slim")
    assert "Docker Hub resolution failed" in warnings[-1]

    # Build recorded nothing for this reference.
    assert db._evaluate_pin(pin, {}, lambda s, t: DIGEST_A, warnings) == (None, None, "library/python:3.14-slim")
    assert "resolved no digest" in warnings[-1]

    # Float moved between build and comparison.
    assert db._evaluate_pin(pin, built, lambda s, t: DIGEST_B, warnings) == (None, None, "library/python:3.14-slim")
    assert "float moved" in warnings[-1]

    # Unchanged pin.
    assert db._evaluate_pin(pin, built, lambda s, t: DIGEST_A, warnings) == (None, None, None)

    # Real drift: build and float agree on DIGEST_B, main's pin still names DIGEST_A.
    drift_built = {"python:3.14-slim": DIGEST_B}
    change, new_digest, unavailable = db._evaluate_pin(pin, drift_built, lambda s, t: DIGEST_B, warnings)
    assert unavailable is None and new_digest == DIGEST_B
    assert change is not None and change["path"] == "Dockerfile"
    assert f"ARG SLIM_BASE=python:3.14-slim@{DIGEST_B}" in change["content"]
    assert f"ARG SLIM_BASE=python:3.14-slim@{DIGEST_A}" not in change["content"]


def test_drift_accumulator_and_build_drift_report(tmp_path: Path) -> None:
    _write_checkout(tmp_path)
    pin = db.parse_pinned_base(_slim_pin_text(), db.VARIANTS[0])

    # All unavailable -> global warning.
    acc = db._DriftAccumulator([], [], [], [], [])
    acc.collect(pin, {}, lambda s, t: (_ for _ in ()).throw(db.RegistryWeatherError("down")))
    assert acc.summarize(1) is True
    assert "every pin" in acc.warnings[-1]
    assert acc.unavailable_pins[0]["dockerfile"] == "Dockerfile"

    # Partially unavailable -> scoped warning.
    acc2 = db._DriftAccumulator([], [], [], [], [])
    acc2.collect(pin, {}, lambda s, t: (_ for _ in ()).throw(db.RegistryWeatherError("down")))
    acc2.collect(
        db.parse_pinned_base(_alpine_pin_text(), db.VARIANTS[1]), {"alpine:3.22": DIGEST_B}, lambda s, t: DIGEST_B
    )
    assert acc2.summarize(2) is False
    assert "unresolved: library/python:3.14-slim" in acc2.warnings[-1]

    # Fully available with no unavailable pins.
    acc3 = db._DriftAccumulator([], [], [], [], [])
    acc3.collect(pin, {"python:3.14-slim": DIGEST_A}, lambda s, t: DIGEST_A)
    assert acc3.summarize(1) is False and acc3.warnings == []

    # End-to-end report: slim drifts to DIGEST_B, alpine hits registry weather.
    built = json.dumps({"python:3.14-slim": DIGEST_B, "alpine:3.22": DIGEST_B})

    def _mixed(scope: str, tag: str) -> str:
        if scope == "library/alpine":
            raise db.RegistryWeatherError("down")
        return DIGEST_B

    report = db.build_drift_report(tmp_path, "deadbeef", built, _mixed)
    assert report["base_sha"] == "deadbeef"
    assert len(report["changes"]) == 1 and report["all_unavailable"] is False
    assert report["unavailable"] == ["library/alpine:3.22"]


def test_cmd_drift(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_checkout(tmp_path)
    out = tmp_path / "report.json"

    args = argparse.Namespace(root=str(tmp_path), base_sha="abc", built_bases="{}", output=str(out))
    assert db.cmd_drift(args) == 1
    assert "::error::the nightly recorded no base digests" in capsys.readouterr().err

    built = json.dumps({"python:3.14-slim": DIGEST_B, "alpine:3.22": DIGEST_B})
    args = argparse.Namespace(root=str(tmp_path), base_sha="abc", built_bases=built, output=str(out))
    # Registry weather on both pins -> all unavailable, still writes report.
    import unittest.mock as mock

    with mock.patch.object(db, "fetch_index_digest", side_effect=db.RegistryWeatherError("down")):
        assert db.cmd_drift(args) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["all_unavailable"] is True
    assert "warning:" in capsys.readouterr().err

    # Output path that cannot be written -> exit 1.
    args.output = str(tmp_path)
    with mock.patch.object(db, "fetch_index_digest", return_value=DIGEST_A):
        assert db.cmd_drift(args) == 1
    assert "::error::" in capsys.readouterr().err


def _metadata_blob(
    platform: str = "linux/amd64", digest: str = HEX_A, name: str = "python", tag: str = "3.14-slim"
) -> dict[str, Any]:
    return {
        "buildx.build.provenance/linux/amd64": {
            "materials": [
                {"uri": f"pkg:docker/{name}@{tag}?platform={platform}", "digest": {"sha256": digest}},
                {"uri": "https://example.com/other", "digest": {"sha256": HEX_B}},
            ]
        }
    }


def test_provenance_extraction_and_validation() -> None:
    assert db._is_provenance_key("buildx.build.provenance")
    assert db._is_provenance_key("buildx.build.provenance/linux/amd64")
    assert not db._is_provenance_key("buildx.build.ref")

    with pytest.raises(db.BaseConfigError, match="no provenance at all"):
        db._provenance_blobs({"foo": 1})
    with pytest.raises(db.BaseConfigError, match="keys: none"):
        db._provenance_blobs({})
    assert db._provenance_blobs(_metadata_blob())

    assert db._parse_material_subject("https://example.com", "python", "3.14-slim") is None
    assert (
        db._parse_material_subject("pkg:docker/python@3.14-slim?platform=linux/amd64", "python", "3.14-slim")
        == "platform=linux/amd64"
    )
    assert (
        db._parse_material_subject("pkg:docker/python@3.14-alpine?platform=linux/amd64", "python", "3.14-slim") is None
    )
    assert db._platform_query_param("platform=linux/arm64") == "linux/arm64"
    assert db._platform_query_param("") == ""

    # Material naming another image or missing a digest is ignored.
    blobs: list[Any] = [
        {"materials": [{"uri": "pkg:docker/other@3.14-slim", "digest": {"sha256": HEX_A}}]},
        {"materials": [{"uri": "pkg:docker/python@3.14-slim?platform=linux/amd64", "digest": {}}]},
        None,
    ]
    assert db._observed_platform_digests(blobs, "python", "3.14-slim") == {}
    assert db._iter_materials([None]) == []  # type: ignore[list-item]

    observed: dict[str, str] = {}
    db._record_observed(observed, "python:3.14-slim", "linux/amd64", HEX_A)
    db._record_observed(observed, "python:3.14-slim", "linux/amd64", HEX_A)
    with pytest.raises(db.BaseConfigError, match="two digests"):
        db._record_observed(observed, "python:3.14-slim", "linux/amd64", HEX_B)

    with pytest.raises(db.BaseConfigError, match="no base digest"):
        db._require_all_platforms({}, "python:3.14-slim", ["linux/amd64"])
    with pytest.raises(db.BaseConfigError, match="no base digest"):
        db._require_all_platforms({"linux/amd64": HEX_A}, "python:3.14-slim", ["linux/amd64", "linux/arm64"])
    with pytest.raises(db.BaseConfigError, match="different digest per platform"):
        db._uniform_digest(
            {"linux/amd64": HEX_A, "linux/arm64": HEX_B}, "python:3.14-slim", ["linux/amd64", "linux/arm64"]
        )
    assert db._require_uniform_platforms(observed, "python:3.14-slim", ["linux/amd64"]) == HEX_A


def test_extract_build_digest_and_cmd_record(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = json.dumps(_metadata_blob())
    assert db.extract_build_digest(good, "python:3.14-slim", f"sha256:{HEX_A}", ["linux/amd64"]) == f"sha256:{HEX_A}"
    with pytest.raises(db.BaseConfigError, match="no provenance at all"):
        db.extract_build_digest("", "python:3.14-slim", "", ["linux/amd64"])
    with pytest.raises(json.JSONDecodeError):
        db.extract_build_digest("{not-json", "python:3.14-slim", "", ["linux/amd64"])
    with pytest.raises(db.BaseConfigError, match="not a JSON object"):
        db.extract_build_digest("[]", "python:3.14-slim", "", ["linux/amd64"])
    with pytest.raises(db.BaseConfigError, match="float moved"):
        db.extract_build_digest(good, "python:3.14-slim", DIGEST_B, ["linux/amd64"])

    out = tmp_path / "nested" / "record.json"
    args = argparse.Namespace(
        metadata=good,
        reference="python:3.14-slim",
        resolved=f"sha256:{HEX_A}",
        platforms=" linux/amd64 , ",
        output=str(out),
    )
    assert db.cmd_record(args) == 0
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record == {
        "reference": "python:3.14-slim",
        "digest": f"sha256:{HEX_A}",
        "platforms": ["linux/amd64"],
        "source": "buildx.build.provenance.materials",
    }
    assert "BuildKit built python:3.14-slim" in capsys.readouterr().out

    # Weather fallback: empty resolved digest emits a warning but still records.
    args.resolved = ""
    assert db.cmd_record(args) == 0
    assert "::warning::the pre-build registry read failed" in capsys.readouterr().out

    # Bad metadata -> exit 1.
    args.metadata = "{not-json"
    assert db.cmd_record(args) == 1
    assert "::error::" in capsys.readouterr().err


def test_parser_and_main_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out.json"
    assert db.main(["matrix"]) == 0
    capsys.readouterr()
    assert (
        db.main(
            [
                "record",
                "--metadata",
                "{}",
                "--reference",
                "python:3.14-slim",
                "--platforms",
                "linux/amd64",
                "--output",
                str(out),
            ]
        )
        == 1
    )
    assert "::error::the build recorded no provenance at all" in capsys.readouterr().err

    monkeypatch.setattr(db, "cmd_drift", lambda args: (_ for _ in ()).throw(db.RegistryWeatherError("weather")))
    assert db.main(["drift", "--root", ".", "--base-sha", "abc", "--built-bases", "{}", "--output", str(out)]) == 1
    assert "::error::weather" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        db.main(["unknown-subcommand"])
    assert exc.value.code == 2
    capsys.readouterr()


def test_main_guard_is_a_thin_sys_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Importing the module under pytest never runs the __main__ guard; verify
    # the pragma-marked tail stays the single entry-point delegation.
    source = Path(db.__file__).read_text(encoding="utf-8")
    assert '__name__ == "__main__"' in source and "sys.exit(main())" in source
    assert "sys" in vars(db)
