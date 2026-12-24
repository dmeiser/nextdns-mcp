#!/usr/bin/env python3
"""Shared Docker base-image CLI for ``docker-publish.yml`` (issue #1013).

Single owner of the build variant manifest, Dockerfile base ARG
parsing/normalization (ADR 0006), Docker Hub multi-arch index resolution, and
BuildKit provenance verification — previously duplicated across JavaScript
(``pin-drift``) and Bash/curl/inline Python (``docker-publish``).

Subcommands:
    matrix   print the GitHub Actions build matrix JSON from ``VARIANTS``
    resolve  resolve a variant's floating base for a nightly build leg
    drift    compare floating base digests against the pins on main
    record   verify BuildKit provenance and write a nightly base record
"""

from __future__ import annotations

import argparse
import email.message
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DOCKER_HUB_HOSTS: frozenset[str] = frozenset({"docker.io", "index.docker.io", "registry-1.docker.io"})
DOCKER_HUB_AUTH_URL = "https://auth.docker.io/token"
DOCKER_HUB_REGISTRY_URL = "https://registry-1.docker.io/v2"
INDEX_ACCEPT = "application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.index.v1+json"
REQUEST_TIMEOUT_SECONDS = 30

DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
HEX_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
INDEX_MEDIA_TYPE_PATTERN = re.compile(
    r"^application/vnd\.(?:docker\.distribution\.manifest\.list|oci\.image\.index)\.v\d+\+json$"
)


class BaseConfigError(Exception):
    """A Dockerfile or workflow input defect; never registry weather."""


class RegistryWeatherError(Exception):
    """Transient registry/network failure (connection, timeout, 408, 429, 5xx)."""


class RegistryPermanentError(Exception):
    """A registry reply that will not fix itself (4xx, missing token/digest, non-index)."""


@dataclass(frozen=True)
class Variant:
    """One published image variant and its base pin and tags.

    The floating/nightly tag names live here, next to the Dockerfile and base
    ARG, so adding a variant cannot silently inherit another variant's tags
    in the workflow.
    """

    variant: str
    dockerfile: str
    base_arg: str
    floating_tag: str
    nightly_tag: str
    tag_suffix: str


VARIANTS: tuple[Variant, ...] = (
    Variant("slim", "Dockerfile", "SLIM_BASE", "latest", "nightly", ""),
    Variant("alpine", "Dockerfile.alpine", "ALPINE_BASE", "alpine", "nightly-alpine", "-alpine"),
)


@dataclass(frozen=True)
class BaseReference:
    """A base reference normalized to Docker Hub's naming rules."""

    reference: str
    scope: str
    tag: str
    old_digest: str


@dataclass(frozen=True)
class PinnedBase:
    """A variant's global ARG assignment and its parsed base reference."""

    variant: Variant
    arg_line: str
    arg_value: str
    original: str
    base: BaseReference


IndexResolver = Callable[[str, str], str]


def matrix_payload() -> dict[str, list[dict[str, str]]]:
    """The GitHub Actions ``matrix.include`` table for all variants."""
    return {
        "include": [
            {
                "variant": v.variant,
                "dockerfile": v.dockerfile,
                "base_arg": v.base_arg,
                "floating_tag": v.floating_tag,
                "nightly_tag": v.nightly_tag,
                "tag_suffix": v.tag_suffix,
            }
            for v in VARIANTS
        ]
    }


def _split_hub_name(raw_name: str, arg: str) -> str:
    """Strip a Docker Hub host qualifier and reject foreign registries."""
    if "/" not in raw_name:
        return raw_name
    host, _, remainder = raw_name.partition("/")
    if host in DOCKER_HUB_HOSTS:
        return remainder
    if ":" in host or "." in host:
        raise BaseConfigError(f"{arg} default names another registry ({raw_name}); this job reads Docker Hub only")
    return raw_name


def _strip_official_namespace(name: str) -> str:
    """Fold Docker Hub's two-segment ``library/<image>`` namespace to ``<image>``."""
    if name.startswith("library/") and name.count("/") == 1:
        return name[len("library/") :]
    return name


def normalize_base_reference(reference: str, old_digest: str, arg: str) -> BaseReference:
    """Normalize ``name:tag`` per ADR 0006 (shared host and ``library/`` rules)."""
    addressed = re.fullmatch(r"(.+):([^:/]+)", reference)
    if not addressed:
        raise BaseConfigError(f"{arg} default is not a name:tag reference: {reference}")
    raw_name, tag = addressed.groups()
    name = _strip_official_namespace(_split_hub_name(raw_name, arg))
    if not name:
        raise BaseConfigError(f"{arg} default has no repository after its host: {reference}")
    scope = name if "/" in name else f"library/{name}"
    return BaseReference(reference=f"{name}:{tag}", scope=scope, tag=tag, old_digest=old_digest)


def parse_pinned_base(original: str, variant: Variant) -> PinnedBase:
    """Read and validate the global ``ARG <BASE_ARG>=<ref>@sha256:<digest>`` line."""
    match = re.search(rf"^ARG {re.escape(variant.base_arg)}=(\S+)$", original, re.MULTILINE)
    if not match:
        raise BaseConfigError(f"{variant.dockerfile} has no global ARG {variant.base_arg}")
    arg_value = match.group(1)
    reference, _, digest = arg_value.rpartition("@sha256:")
    if not reference or not HEX_DIGEST_PATTERN.fullmatch(digest):
        raise BaseConfigError(f"{variant.base_arg} default is not digest-pinned")
    base = normalize_base_reference(reference, f"sha256:{digest}", variant.base_arg)
    return PinnedBase(variant, match.group(0), arg_value, original, base)


def is_multi_arch_index(media_type: str) -> bool:
    """Whether a Content-Type names a multi-arch index, ignoring media-type parameters."""
    base_type = media_type.split(";", 1)[0].strip().lower()
    return INDEX_MEDIA_TYPE_PATTERN.fullmatch(base_type) is not None


def _is_transient_status(status: int) -> bool:
    return status in (408, 429) or status >= 500


def _open(url: str, headers: dict[str, str]) -> http.client.HTTPResponse:
    """Open a bounded GET request, splitting weather from permanent HTTP errors."""
    request = urllib.request.Request(url, headers=headers)
    try:
        response: http.client.HTTPResponse = urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS)
        return response
    except urllib.error.HTTPError as exc:
        if _is_transient_status(exc.code):
            raise RegistryWeatherError(f"HTTP {exc.code}") from exc
        raise RegistryPermanentError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise RegistryWeatherError(str(exc)) from exc


def _fetch_headers(url: str, headers: dict[str, str]) -> email.message.Message:
    """Read response headers only: the manifest body is never needed, and reading a
    truncated body would fail after the digest and media type were already known."""
    with _open(url, headers) as response:
        return response.headers


def _fetch_json_body(url: str, headers: dict[str, str]) -> Any:
    """Read a JSON body, classifying truncated or aborted transport reads as weather."""
    try:
        with _open(url, headers) as response:
            body = response.read()
    except (http.client.HTTPException, OSError) as exc:
        raise RegistryWeatherError(f"incomplete response: {exc}") from exc
    try:
        return json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RegistryPermanentError("response was not valid JSON") from exc


def fetch_pull_token(scope: str) -> str:
    """Fetch an anonymous Docker Hub pull token scoped to ``scope``."""
    url = f"{DOCKER_HUB_AUTH_URL}?service=registry.docker.io&scope=repository:{scope}:pull"
    try:
        payload = _fetch_json_body(url, {})
        if not isinstance(payload, dict):
            raise RegistryPermanentError("authentication reply was not a JSON object")
        token = payload.get("token")
    except RegistryPermanentError as exc:
        raise RegistryPermanentError(f"Docker Hub authentication for {scope}: {exc}") from exc
    if not token:
        raise RegistryPermanentError(f"Docker Hub authentication for {scope} returned no token")
    return str(token)


def _require_index_digest(scope: str, tag: str, headers: email.message.Message) -> str:
    digest = headers.get("docker-content-digest") or ""
    if not DIGEST_PATTERN.fullmatch(digest):
        raise RegistryPermanentError(f"{scope}:{tag} resolved without a sha256 content digest")
    return digest


def _require_index_media_type(scope: str, tag: str, headers: email.message.Message) -> None:
    media = headers.get("content-type") or ""
    if not is_multi_arch_index(media):
        raise RegistryPermanentError(f"{scope}:{tag} served {media or 'no media type'} instead of a multi-arch index")


def _validate_index_headers(scope: str, tag: str, headers: email.message.Message) -> str:
    """Validate the manifest digest and multi-arch media type headers."""
    digest = _require_index_digest(scope, tag, headers)
    _require_index_media_type(scope, tag, headers)
    return digest


def fetch_index_digest(scope: str, tag: str) -> str:
    """Resolve ``scope:tag`` to the sha256 digest of its multi-arch index on Docker Hub."""
    token = fetch_pull_token(scope)
    url = f"{DOCKER_HUB_REGISTRY_URL}/{scope}/manifests/{tag}"
    headers = _fetch_headers(url, {"Accept": INDEX_ACCEPT, "Authorization": f"Bearer {token}"})
    return _validate_index_headers(scope, tag, headers)


def _append_github_output(path: str | None, lines: list[str]) -> None:
    """Append key=value lines to ``$GITHUB_OUTPUT`` (or print them when unset)."""
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.writelines(f"{line}\n" for line in lines)
    else:
        for line in lines:
            print(line)


def cmd_matrix(args: argparse.Namespace) -> int:
    """Print the build matrix JSON as the sole stdout line."""
    print(json.dumps(matrix_payload()))
    return 0


def _find_variant(name: str) -> Variant:
    """Return the manifest entry for ``name`` or raise ``BaseConfigError``."""
    for variant in VARIANTS:
        if variant.variant == name:
            return variant
    known = ", ".join(v.variant for v in VARIANTS)
    raise BaseConfigError(f"unknown variant {name!r}; known variants: {known}")


def _lookup_variant(name: str, dockerfile: str, arg: str) -> Variant:
    """Look a variant up in the manifest and reject inputs disagreeing with it.

    The workflow's matrix rows come from ``VARIANTS`` too, so a disagreement can
    only come from a hand-written caller; refusing it keeps ``--dockerfile`` and
    ``--arg`` from naming a file and pin ARG that the variant does not use.
    """
    variant = _find_variant(name)
    if dockerfile != variant.dockerfile:
        raise BaseConfigError(
            f"--dockerfile {dockerfile!r} is not the Dockerfile of variant {name!r} ({variant.dockerfile})"
        )
    if arg != variant.base_arg:
        raise BaseConfigError(f"--arg {arg!r} is not the pin ARG of variant {name!r} ({variant.base_arg})")
    return variant


def cmd_resolve(args: argparse.Namespace) -> int:
    """Record a build leg's floating reference and pre-build index digest.

    Registry failures warn and leave ``digest`` empty so the build proceeds on
    the bare tag and the notifier makes no claim about unpublished bytes; a
    malformed Dockerfile fails the leg before anything is pushed.
    """
    try:
        variant = _lookup_variant(args.variant, args.dockerfile, args.arg)
        pin = parse_pinned_base(Path(args.dockerfile).read_text(encoding="utf-8"), variant)
    except (OSError, BaseConfigError) as exc:
        print(f"::error::{exc}")
        return 1

    output = args.github_output or os.environ.get("GITHUB_OUTPUT") or None
    _append_github_output(output, [f"reference={pin.base.reference}"])
    try:
        digest = fetch_index_digest(pin.base.scope, pin.base.tag)
    except (RegistryWeatherError, RegistryPermanentError) as exc:
        print(f"::warning::could not resolve {pin.base.reference}; building the bare tag: {exc}")
        _append_github_output(output, ["digest="])
        return 0

    _append_github_output(output, [f"digest={digest}"])
    print(f"Resolved {pin.base.reference} to the multi-arch index {digest}; that is the digest the pin PR will name.")
    return 0


def _load_built_bases(raw: str) -> dict[str, str]:
    """Validate the fan-in mapping of built references to digests."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    if not isinstance(parsed, dict) or not parsed:
        raise BaseConfigError(
            "the nightly recorded no base digests for this run, so drift cannot be tied to bytes "
            "the unstable channel published; the record step, the artifact or the fan-in job is broken"
        )
    return {str(key): str(value) for key, value in parsed.items()}


def _evaluate_pin(
    pin: PinnedBase, built_bases: dict[str, str], resolver: IndexResolver, warnings: list[str]
) -> tuple[dict[str, str] | None, str | None, str | None]:
    """Compare one pin against the build record and live registry.

    Returns ``(change, new_digest, unavailable_label)``. A permanent registry
    failure raises ``RegistryPermanentError``; weather and build/resolve
    disagreement mark the pin unavailable without failing its sibling variants.
    """
    label = f"{pin.base.scope}:{pin.base.tag}"
    try:
        floating = resolver(pin.base.scope, pin.base.tag)
    except RegistryWeatherError as exc:
        warnings.append(f"Docker Hub resolution failed for {label}; that pin stays as it is: {exc}")
        return None, None, label

    built = built_bases.get(pin.base.reference)
    if not built:
        warnings.append(
            f"{label}: the nightly resolved no digest for it, so drift cannot be tied to the bytes "
            "this run built against; nothing reported tonight."
        )
        return None, None, label
    if built != floating:
        warnings.append(
            f"{label}: the float moved between the build ({built}) and this comparison ({floating}); "
            "not reporting drift for it tonight."
        )
        return None, None, label
    if floating == pin.base.old_digest:
        return None, None, None

    rewritten = pin.arg_value.replace(pin.base.old_digest, floating, 1)
    content = pin.original.replace(pin.arg_line, f"ARG {pin.variant.base_arg}={rewritten}", 1)
    return {"path": pin.variant.dockerfile, "content": content}, floating, None


def _unavailable_pin_payload(pin: PinnedBase) -> dict[str, str]:
    return {
        "dockerfile": pin.variant.dockerfile,
        "arg": pin.variant.base_arg,
        "reference": pin.base.reference,
        "scope": pin.base.scope,
        "tag": pin.base.tag,
        "old_digest": pin.base.old_digest,
        "arg_line": pin.arg_line,
        "original": pin.original,
    }


@dataclass
class _DriftAccumulator:
    changes: list[dict[str, str]]
    details: list[str]
    unavailable: list[str]
    unavailable_pins: list[dict[str, str]]
    warnings: list[str]

    def collect(self, pin: PinnedBase, built_bases: dict[str, str], resolver: IndexResolver) -> None:
        change, new_digest, missing_label = _evaluate_pin(pin, built_bases, resolver, self.warnings)
        if missing_label is not None:
            self.unavailable.append(missing_label)
            self.unavailable_pins.append(_unavailable_pin_payload(pin))
        if change is not None and new_digest is not None:
            self.changes.append(change)
            self.details.append(f"- `{pin.variant.dockerfile}`: `{pin.base.old_digest}` -> `{new_digest}`")

    def summarize(self, total: int) -> bool:
        all_unavailable = len(self.unavailable) == total
        if all_unavailable:
            self.warnings.append("Docker Hub resolution failed for every pin; the pins stay as they are.")
        elif self.unavailable:
            self.warnings.append(
                "Reporting drift only for the pins whose current digest matches what the nightly resolved; "
                f"unresolved: {', '.join(self.unavailable)}."
            )
        return all_unavailable


def build_drift_report(root: Path, base_sha: str, raw_built_bases: str, resolver: IndexResolver) -> dict[str, Any]:
    """Build the drift report consumed by the notifier's GitHub API step."""
    built_bases = _load_built_bases(raw_built_bases)
    acc = _DriftAccumulator([], [], [], [], [])
    for variant in VARIANTS:
        pin = parse_pinned_base((root / variant.dockerfile).read_text(encoding="utf-8"), variant)
        acc.collect(pin, built_bases, resolver)
    all_unavailable = acc.summarize(len(VARIANTS))
    return {
        "base_sha": base_sha,
        "changes": acc.changes,
        "details": acc.details,
        "unavailable": acc.unavailable,
        "unavailable_pins": acc.unavailable_pins,
        "warnings": acc.warnings,
        "all_unavailable": all_unavailable,
    }


def cmd_drift(args: argparse.Namespace) -> int:
    """Compare main's base pins with the registry and write a JSON report."""
    root = Path(args.root)
    try:
        report = build_drift_report(root, args.base_sha, args.built_bases, fetch_index_digest)
    except (OSError, BaseConfigError, RegistryPermanentError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    for warning in report["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    try:
        Path(args.output).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    print(f"Wrote drift report to {args.output} ({len(report['changes'])} changed pin(s)).")
    return 0


def _is_provenance_key(key: str) -> bool:
    return key == "buildx.build.provenance" or key.startswith("buildx.build.provenance/")


def _provenance_blobs(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect single- and multi-platform BuildKit provenance blobs."""
    blobs = [blob for key, blob in metadata.items() if _is_provenance_key(key)]
    if not blobs:
        keys = ", ".join(sorted(metadata)) or "none"
        raise BaseConfigError(
            f"the build recorded no provenance at all, so nothing proves which base bytes it built against "
            f"(metadata keys: {keys})"
        )
    return blobs


def _parse_material_subject(uri: str, name: str, tag: str) -> str | None:
    """Return the query string when ``uri`` is a ``pkg:docker`` material for ``name:tag``."""
    if not uri.startswith("pkg:docker/"):
        return None
    subject, _, query = uri[len("pkg:docker/") :].partition("?")
    subject_name, at, subject_version = subject.rpartition("@")
    if at and subject_name == name and subject_version == tag:
        return query
    return None


def _platform_query_param(query: str) -> str:
    return (urllib.parse.parse_qs(query).get("platform") or [""])[0]


def _material_platform_digest(material: dict[str, Any], name: str, tag: str) -> tuple[str, str] | None:
    """Return ``(platform, digest)`` when ``material`` names ``name:tag``, else None."""
    query = _parse_material_subject(material.get("uri") or "", name, tag)
    if query is None:
        return None
    digest = (material.get("digest") or {}).get("sha256")
    if not digest:
        return None
    return _platform_query_param(query), f"sha256:{digest}"


def _iter_materials(blobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [material for blob in blobs for material in (blob or {}).get("materials") or []]


def _record_observed(observed: dict[str, str], reference: str, platform: str, value: str) -> None:
    if platform in observed and observed[platform] != value:
        raise BaseConfigError(
            f"the build provenance names two digests for {reference} on {platform}: {observed[platform]} and {value}"
        )
    observed[platform] = value


def _observed_platform_digests(blobs: list[dict[str, Any]], name: str, tag: str) -> dict[str, str]:
    """Read per-platform base digests for ``name:tag`` from provenance materials."""
    observed: dict[str, str] = {}
    for material in _iter_materials(blobs):
        entry = _material_platform_digest(material, name, tag)
        if entry is not None:
            _record_observed(observed, f"{name}:{tag}", entry[0], entry[1])
    return observed


def _require_all_platforms(observed: dict[str, str], reference: str, platforms: list[str]) -> None:
    missing = [p for p in platforms if p not in observed]
    if missing:
        found = ", ".join(sorted(observed)) or "no platform"
        raise BaseConfigError(
            f"the build recorded no base digest for {reference} on {', '.join(missing)}; it named one for {found}"
        )


def _uniform_digest(observed: dict[str, str], reference: str, platforms: list[str]) -> str:
    if len({observed[p] for p in platforms}) != 1:
        per_platform = ", ".join(f"{p}={observed[p]}" for p in platforms)
        raise BaseConfigError(f"the build resolved {reference} to a different digest per platform: {per_platform}")
    return observed[platforms[0]]


def _require_uniform_platforms(observed: dict[str, str], reference: str, platforms: list[str]) -> str:
    """Require every wanted platform present and naming the same digest."""
    _require_all_platforms(observed, reference, platforms)
    return _uniform_digest(observed, reference, platforms)


def extract_build_digest(metadata_json: str, reference: str, resolved: str, platforms: list[str]) -> str:
    """Verify BuildKit built every platform from one base digest matching the pre-build read."""
    metadata = json.loads(metadata_json or "{}")
    if not isinstance(metadata, dict):
        raise BaseConfigError("the build metadata was not a JSON object")
    name, _, tag = reference.partition(":")
    observed = _observed_platform_digests(_provenance_blobs(metadata), name, tag)
    used = _require_uniform_platforms(observed, reference, platforms)
    if resolved and resolved != used:
        raise BaseConfigError(
            f"the registry served {resolved} for {reference} before the build, but BuildKit built against {used}: "
            "the float moved underneath this run, so no pin may be claimed from it"
        )
    return used


def cmd_record(args: argparse.Namespace) -> int:
    """Verify BuildKit provenance and write the leg's base record artifact."""
    platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
    output = Path(args.output)
    try:
        used = extract_build_digest(args.metadata, args.reference, args.resolved, platforms)
        if not args.resolved:
            print("::warning::the pre-build registry read failed; the record is BuildKit's own observation alone")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(
                {
                    "reference": args.reference,
                    "digest": used,
                    "platforms": platforms,
                    "source": "buildx.build.provenance.materials",
                }
            ),
            encoding="utf-8",
        )
    except (json.JSONDecodeError, BaseConfigError, OSError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    print(f"BuildKit built {args.reference} against {used}; that is the digest a pin PR may name.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI parser."""
    parser = argparse.ArgumentParser(
        prog="docker_base.py",
        description="Shared Docker base variant, parsing, index resolution, and provenance CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    matrix = sub.add_parser("matrix", help="print the GitHub Actions build matrix JSON")
    matrix.set_defaults(func=cmd_matrix)

    resolve = sub.add_parser("resolve", help="resolve a variant's floating base for a nightly build leg")
    resolve.add_argument("--variant", required=True)
    resolve.add_argument("--dockerfile", required=True)
    resolve.add_argument("--arg", required=True)
    resolve.add_argument("--github-output", default="", help="output file (default: $GITHUB_OUTPUT env var, or stdout)")
    resolve.set_defaults(func=cmd_resolve)

    drift = sub.add_parser("drift", help="compare main's base pins against floating registry digests")
    drift.add_argument("--root", required=True, help="checkout root of main to read Dockerfiles from")
    drift.add_argument("--base-sha", required=True, help="commit SHA of the main checkout")
    drift.add_argument("--built-bases", required=True, help="JSON mapping of built references to digests")
    drift.add_argument("--output", required=True, help="path to write the drift report JSON")
    drift.set_defaults(func=cmd_drift)

    record = sub.add_parser("record", help="verify BuildKit provenance and write a base record")
    record.add_argument("--metadata", required=True, help="build-push-action metadata JSON")
    record.add_argument("--reference", required=True)
    record.add_argument("--resolved", default="", help="pre-build registry digest (empty on weather fallback)")
    record.add_argument("--platforms", required=True, help="comma-separated platform list")
    record.add_argument("--output", required=True)
    record.set_defaults(func=cmd_record)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (RegistryWeatherError, RegistryPermanentError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover  # script entry point; main() is tested in-process
    sys.exit(main())
