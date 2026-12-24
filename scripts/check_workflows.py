#!/usr/bin/env python3
"""Validate GitHub Actions workflow security invariants."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

PINNED_USES = re.compile(r"^(?:\./\S+|[^@\s]+@[0-9a-fA-F]{40})$")

EXPECTED_GATE_CONDITION = (
    "github.event_name == 'workflow_run' && "
    "github.event.workflow_run.event == 'push' && "
    "github.event.workflow_run.head_repository.full_name == github.repository"
)

EXPECTED_PUBLISH_CONDITION = (
    "always() && needs.variants.result == 'success' && needs.variants.outputs.publish == 'true' && "
    "!contains(github.event.workflow_run.head_commit.message || '', '[skip-docker]') && "
    "((github.event_name == 'workflow_run' && "
    "github.event.workflow_run.conclusion == 'success' && "
    "github.event.workflow_run.event == 'push' && "
    "github.event.workflow_run.head_repository.full_name == github.repository && "
    "github.event.workflow_run.head_branch == 'main' && "
    "needs.gate.outputs.is_release == 'true') || "
    "((github.event_name == 'workflow_dispatch' || github.event_name == 'schedule') && "
    "needs.quality.result == 'success'))"
)


def _as_map(node: yaml.Node | None) -> dict[str, yaml.Node]:
    if not isinstance(node, yaml.MappingNode):
        return {}
    return {key.value: value for key, value in node.value}


def _normalize_condition(expression: str) -> str:
    """Normalize whitespace shape only so genuine condition edits fail closed."""
    collapsed = " ".join(expression.split())
    collapsed = re.sub(r"\(\s+", "(", collapsed)
    return re.sub(r"\s+\)", ")", collapsed)


def _walk_yaml(current: yaml.Node, path: Path, errors: list[str]) -> None:
    if isinstance(current, yaml.MappingNode):
        for key, value in current.value:
            if key.value == "uses" and not PINNED_USES.match(value.value):
                errors.append(f"{path}:{value.start_mark.line + 1}: unpinned uses: {value.value!r}")
            if key.value == "permissions" and value.value == "write-all":
                errors.append(f"{path}:{value.start_mark.line + 1}: write-all permissions: {value.value!r}")
            _walk_yaml(value, path, errors)
    elif isinstance(current, yaml.SequenceNode):
        for item in current.value:
            _walk_yaml(item, path, errors)


def _extract_needs(publish_needs: yaml.Node | None) -> tuple[set[str], str]:
    if isinstance(publish_needs, yaml.SequenceNode):
        values = {n.value for n in publish_needs.value if isinstance(n, yaml.ScalarNode)}
        return values, ", ".join(sorted(values)) or "empty needs"
    if isinstance(publish_needs, yaml.ScalarNode):
        return {publish_needs.value}, str(publish_needs.value)
    return set(), "missing needs" if publish_needs is None else repr(publish_needs.value)


def _check_docker_publish(path: Path, top: dict[str, yaml.Node], errors: list[str]) -> None:
    perms = _as_map(top.get("permissions"))
    contents = perms.get("contents")
    if contents is None or contents.value != "read":
        line = top["permissions"].start_mark.line + 1 if "permissions" in top else 1
        actual = contents.value if contents is not None else "missing contents: read"
        errors.append(f"{path}:{line}: docker-publish top-level permissions.contents: {actual!r}")

    gate = _as_map(_as_map(top.get("jobs")).get("gate"))
    condition = gate.get("if")
    normalized = _normalize_condition(condition.value) if condition is not None else ""
    if normalized != EXPECTED_GATE_CONDITION:
        line = condition.start_mark.line + 1 if condition is not None else 1
        actual = condition.value if condition is not None else "missing gate if"
        errors.append(
            f"{path}:{line}: docker-publish gate if changed; it must stay the "
            f"mandatory conjunction {EXPECTED_GATE_CONDITION} (got {actual or 'missing if'!r})"
        )

    publish = _as_map(_as_map(top.get("jobs")).get("docker-publish"))
    publish_needs = publish.get("needs")
    needs_values, rendered_needs = _extract_needs(publish_needs)
    if not {"quality", "gate"} <= needs_values:
        line = publish_needs.start_mark.line + 1 if publish_needs is not None else 1
        errors.append(f"{path}:{line}: docker-publish job needs must include quality and gate: {rendered_needs!r}")

    publish_if = publish.get("if")
    publish_condition = _normalize_condition(publish_if.value) if publish_if is not None else ""
    if publish_condition != EXPECTED_PUBLISH_CONDITION:
        line = publish_if.start_mark.line + 1 if publish_if is not None else 1
        errors.append(
            f"{path}:{line}: docker-publish job if changed; the workflow_run branch "
            f"must keep requiring needs.gate.outputs.is_release == 'true' "
            f"(got {publish_condition or 'missing if'!r})"
        )


def check_workflows(root: Path) -> list[str]:
    """Return a list of security invariant violations under ``root`` (``.github``)."""
    errors: list[str] = []
    docker_publish_seen = False

    for path in sorted((*root.rglob("*.yml"), *root.rglob("*.yaml"))):
        node = yaml.compose(path.read_text(encoding="utf-8"))
        if node is None:
            continue
        _walk_yaml(node, path, errors)
        if path.parent != root / "workflows":
            continue
        top = _as_map(node)
        if "permissions" not in top:
            errors.append(f"{path}:1: missing top-level permissions block (got {sorted(top)!r})")
        if path.stem == "docker-publish":
            docker_publish_seen = True
            _check_docker_publish(path, top, errors)

    if not docker_publish_seen:
        errors.append(
            f"{root / 'workflows' / 'docker-publish.{yml,yaml}'}:1: "
            "docker-publish workflow is missing; fork-gate invariant cannot be verified"
        )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(".github"),
        help="Path to the .github directory (default: .github)",
    )
    args = parser.parse_args(argv)
    errors = check_workflows(args.root)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("Workflow security invariants passed.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    # Script entry point; main() is tested in-process.
    raise SystemExit(main())
