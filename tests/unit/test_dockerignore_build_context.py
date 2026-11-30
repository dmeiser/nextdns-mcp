"""Build-context hygiene tests for ``.dockerignore`` (issue #282).

The whole build context is uploaded to the Docker daemon on every
``docker build`` regardless of which ``COPY`` lines run, and the context
tarball is what the layer cache is keyed on. A local ``mypy`` run leaves
hundreds of ``.db`` files under ``.mypy_cache/`` (32 in a single worktree)
and ``ruff`` leaves its own cache under ``.ruff_cache/``; neither directory
is referenced by any ``COPY`` line, so those bytes are transferred on every
build, never used, and an unrelated type-check run invalidates the layer
cache and forces a full dependency re-install. ``workflow-ref/`` matters for
the same reason: the publish jobs stage a second checkout there, and its
``.git/config`` carries a credential that must never enter the context.

These tests do not grep the raw file for one literal string. They resolve
``.dockerignore`` into a typed pattern list, apply Docker's documented
matching rules to concrete build-context paths, and assert that the two
cache directories (and the files inside them) are excluded from the context
while every path the Dockerfiles actually copy is not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERIGNORE_PATH = REPO_ROOT / ".dockerignore"
DOCKERFILES = (REPO_ROOT / "Dockerfile", REPO_ROOT / "Dockerfile.alpine")

# Local dependency and cache directories that must stay out of the build context.
TOOL_CACHE_DIRS = (
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "**/node_modules/",
    ".npmrc",
    "**/.npmrc",
    ".npmrc.local",
    "**/.npmrc.local",
    "npm-debug.log*",
    "**/npm-debug.log*",
)

# Local npm configuration and logs can contain registry credentials; like the
# tool caches, they are never inputs to an image build.
LOCAL_NPM_PATHS = (
    ".npmrc",
    "**/.npmrc",
    ".npmrc.local",
    "**/.npmrc.local",
    "npm-debug.log*",
    "**/npm-debug.log*",
)

# Representative files a local tool run leaves behind (see the issue).
TOOL_CACHE_FILES = (
    ".mypy_cache/3.12/nextdns_mcp/server.data.db",
    ".ruff_cache/0.14.0/CACHEDIR.TAG",
    ".mypy_cache/CACHEDIR.TAG",
    "node_modules/@stoplight/spectral-cli/package.json",
    "web/node_modules/@stoplight/spectral-cli/package.json",
    ".npmrc",
    "web/.npmrc",
    ".npmrc.local",
    "web/.npmrc.local",
    "npm-debug.log",
    "web/npm-debug.log",
)

# Files in the second checkout staged by docker-publish.yml; that checkout
# must stay out of the build context entirely, including its git credential.
WORKFLOW_REF_PATHS = (
    "workflow-ref/scripts/version_sync.py",
    "workflow-ref/.git/config",
    "workflow-ref/.git/objects/ab/cdef",
)

# Files the image build genuinely needs; excluding a cache dir must not
# exclude any of these.
REQUIRED_CONTEXT_PATHS = (
    "src/nextdns_mcp/server.py",
    "src/nextdns_mcp/nextdns-openapi.yaml",
    "pyproject.toml",
    "uv.lock",
    ".dvmrc",
    ".deno-release.json",
    "scripts/deno_release_metadata.py",
)


@dataclass(frozen=True)
class Pattern:
    """One ``.dockerignore`` line resolved against Docker's matching rules."""

    raw: str
    negated: bool
    #: ``.mypy_cache/`` -- trailing slash restricts the match to a directory.
    dir_only: bool
    #: ``.mypy_cache`` -- the literal or glob the path is matched against.
    body: str


def parse_patterns(text: str) -> list[Pattern]:
    """Resolve ``.dockerignore`` text into patterns, dropping blanks/comments."""
    patterns: list[Pattern] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        negated = stripped.startswith("!")
        body = stripped[1:] if negated else stripped
        dir_only = body.endswith("/")
        patterns.append(Pattern(raw=stripped, negated=negated, dir_only=dir_only, body=body.rstrip("/")))
    return patterns


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a Dockerignore glob, including multi-segment ``**`` support."""
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**", index):
            parts.append(".*")
            index += 2
        elif pattern[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(parts))


def is_excluded(patterns: list[Pattern], path: str) -> bool:
    """True when ``path`` is excluded from the build context.

    Docker matches a pattern against the path relative to the context root:
    a pattern matches the path itself or anything beneath it. A trailing
    slash restricts the pattern to directories, so it never matches a file.
    The last matching pattern wins, which is what makes ``!`` re-includes work.
    """
    excluded = False
    for pattern in patterns:
        regex = _glob_to_regex(pattern.body)
        if pattern.dir_only:
            matched = re.fullmatch(regex.pattern + r"(?:/.*)?", path) is not None
        else:
            matched = regex.fullmatch(path) is not None
        if matched:
            excluded = not pattern.negated
    return excluded


def copied_paths(dockerfile: Path) -> set[str]:
    """Every context path a Dockerfile copies (from ``COPY``/``ADD`` sources)."""
    sources: set[str] = set()
    for raw in dockerfile.read_text().splitlines():
        line = raw.split(" #", 1)[0].strip()
        if line.upper().startswith("COPY ") or line.upper().startswith("ADD "):
            parts = line.split()[1:]
            if not parts:
                continue
            for source in parts[:-1]:  # the last token is the destination
                if not source.startswith("--"):
                    sources.add(source.lstrip("./").rstrip("/"))
    return sources


def test_tool_cache_files_are_excluded_from_the_build_context() -> None:
    """Issue #282: the two local tool caches must not enter the build context."""
    patterns = parse_patterns(DOCKERIGNORE_PATH.read_text())

    leaked = [path for path in TOOL_CACHE_FILES if not is_excluded(patterns, path)]

    assert not leaked, (
        f".dockerignore does not exclude {leaked}; every build uploads these "
        "unused bytes and an unrelated mypy/ruff run invalidates the layer cache"
    )


def test_tool_cache_omission_is_what_the_test_detects() -> None:
    """Guard the guard: dropping the two lines must make the check fail.

    Proves ``is_excluded`` really reports the pre-fix behavior, so a passing
    run means the patterns are present rather than a vacuous assertion.
    """
    text = DOCKERIGNORE_PATH.read_text()
    pre_fix_patterns = tuple(pattern.rstrip("/") for pattern in (*TOOL_CACHE_DIRS, *LOCAL_NPM_PATHS))
    pre_fix = "\n".join(line for line in text.splitlines() if line.strip().rstrip("/") not in pre_fix_patterns)
    patterns = parse_patterns(pre_fix)

    leaked = {path for path in TOOL_CACHE_FILES if not is_excluded(patterns, path)}

    assert leaked == set(TOOL_CACHE_FILES), f"pre-fix behavior regressed: {leaked}"


def test_required_context_files_are_not_excluded() -> None:
    """Excluding cache directories must not drop files the image needs."""
    patterns = parse_patterns(DOCKERIGNORE_PATH.read_text())

    missing = [path for path in REQUIRED_CONTEXT_PATHS if is_excluded(patterns, path)]

    assert not missing, f".dockerignore excludes build inputs: {missing}"


def test_workflow_ref_checkout_is_excluded_from_the_build_context() -> None:
    """The helper checkout carries a second .git/config; exclude the whole tree."""
    patterns = parse_patterns(DOCKERIGNORE_PATH.read_text())

    leaked = [path for path in WORKFLOW_REF_PATHS if not is_excluded(patterns, path)]

    assert not leaked, f".dockerignore does not exclude {leaked}; the build uploads a second repo and its credentials"


def test_workflow_ref_omission_is_what_the_test_detects() -> None:
    """Guard the guard: dropping the workflow-ref line must leak the checkout."""
    text = DOCKERIGNORE_PATH.read_text()
    pre_fix = "\n".join(line for line in text.splitlines() if line.strip().rstrip("/") != "workflow-ref")
    patterns = parse_patterns(pre_fix)

    leaked = [path for path in WORKFLOW_REF_PATHS if not is_excluded(patterns, path)]

    assert len(leaked) == len(WORKFLOW_REF_PATHS), f"expected the pre-fix .dockerignore to leak {WORKFLOW_REF_PATHS}"


def test_no_dockerfile_copies_a_tool_cache_directory() -> None:
    """The exclusions are safe because no ``COPY`` line references a cache dir."""
    for dockerfile in DOCKERFILES:
        offending = sorted(src for src in copied_paths(dockerfile) if src in TOOL_CACHE_DIRS)

        assert not offending, f"{dockerfile.name} copies ignored cache directories: {offending}"
