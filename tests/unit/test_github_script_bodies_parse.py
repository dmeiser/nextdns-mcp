"""Every ``actions/github-script`` body is wrapped in an async function at runtime."""

import os
import shutil
import subprocess
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]


def _walk_steps(value: object) -> list[dict[str, object]]:
    if isinstance(value, dict):
        result = []
        if isinstance(value.get("uses"), str) and value["uses"].startswith("actions/github-script@"):
            result.append(value)
        for nested in value.values():
            result.extend(_walk_steps(nested))
        return result
    if isinstance(value, list):
        result = []
        for nested in value:
            result.extend(_walk_steps(nested))
        return result
    return []


def _sources() -> list[tuple[Path, dict[str, object]]]:
    paths = [
        *_ROOT.glob(".github/workflows/*.yml"),
        *_ROOT.glob(".github/actions/*/action.yml"),
    ]
    sources = []
    for path in paths:
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            sources.append((path, parsed))
    return sources


def _script(step: dict[str, object]) -> str:
    config = step.get("with")
    if not isinstance(config, dict):
        return ""
    return str(config.get("script", ""))


def test_every_github_script_body_exists() -> None:
    """A fixture that silently loses its script would otherwise be a blind spot."""
    scripts = [_script(step) for _, source in _sources() for step in _walk_steps(source)]
    assert scripts, "no actions/github-script steps found"
    assert all(script.strip() for script in scripts)


def test_every_github_script_body_is_async_parseable() -> None:
    node = shutil.which("node")
    if node is None:
        assert os.environ.get("CI") is None, "GitHub-hosted runners provide Node, but this test skipped locally"
        return

    failures = []
    for path, source in _sources():
        for index, step in enumerate(_walk_steps(source), start=1):
            script = _script(step)
            wrapped = f"(async () => {{\n{script}\n}})();"
            result = subprocess.run(
                [node, "--check", "-"],
                input=wrapped,
                text=True,
                capture_output=True,
                check=False,
                timeout=30,
            )
            if result.returncode != 0:
                name = str(step.get("name") or f"step {index}")
                failures.append(f"{path.relative_to(_ROOT)}: {name}\n{result.stderr.strip()}")
    assert failures == [], "invalid actions/github-script JavaScript:\n" + "\n".join(failures)
