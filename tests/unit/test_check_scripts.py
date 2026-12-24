"""Unit tests for the standalone CI validator scripts using synthetic fixtures."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import check_coverage, check_invariants, check_workflows

# --- check_coverage -------------------------------------------------------


def _summary(
    *,
    num_statements: int = 10,
    covered_lines: int = 10,
    num_branches: int = 4,
    covered_branches: int = 4,
    display: str = "100",
) -> dict[str, Any]:
    return {
        "num_statements": num_statements,
        "covered_lines": covered_lines,
        "num_branches": num_branches,
        "covered_branches": covered_branches,
        "percent_covered_display": display,
    }


def _write_report(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_check_coverage_passes_and_emits_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_file = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    report = _write_report(
        tmp_path / "coverage.json",
        {
            "meta": {"branch_coverage": True},
            "totals": _summary(),
            "files": {"src/a.py": {"summary": _summary()}},
        },
    )
    assert check_coverage.main([str(report)]) == 0
    assert out_file.read_text(encoding="utf-8") == "coverage=100\n"


def test_check_coverage_reports_failures_and_escapes_filenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out_file = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    report = _write_report(
        tmp_path / "coverage.json",
        {
            "meta": {"branch_coverage": True},
            "totals": _summary(covered_lines=9, covered_branches=3, display="86"),
            "files": {
                "src/ok.py": {"summary": _summary()},
                "src/bad\r\n.py": {"summary": _summary(covered_lines=9, covered_branches=3, display="86")},
            },
        },
    )
    assert check_coverage.check_coverage(report) == 1
    lines = out_file.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "coverage=86"
    assert lines[1].startswith("failed_files=")
    decoded = base64.b64decode(lines[1].split("=", 1)[1]).decode("utf-8")
    assert decoded == "- src/bad\\r\\n.py: 86%"
    assert "src/bad\\r\\n.py" in capsys.readouterr().out


def test_check_coverage_overall_miss_with_clean_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    report = _write_report(
        tmp_path / "coverage.json",
        {
            "meta": {"branch_coverage": True},
            "totals": _summary(covered_lines=9, display="95"),
            "files": {"src/ok.py": {"summary": _summary()}},
        },
    )
    assert check_coverage.check_coverage(report) == 1


def test_check_coverage_rejects_invalid_reports(tmp_path: Path) -> None:
    assert check_coverage.check_coverage(tmp_path / "missing.json") == 1

    non_mapping = _write_report(tmp_path / "non_mapping.json", {"totals": [], "files": {}})
    assert check_coverage.check_coverage(non_mapping) == 1

    empty_files = _write_report(tmp_path / "empty_files.json", {"totals": {}, "files": {}})
    assert check_coverage.check_coverage(empty_files) == 1

    no_branches = _write_report(
        tmp_path / "no_branches.json",
        {"meta": {"branch_coverage": False}, "totals": {}, "files": {"a.py": {"summary": _summary()}}},
    )
    assert check_coverage.check_coverage(no_branches) == 1

    malformed = _write_report(
        tmp_path / "malformed.json",
        {
            "meta": {"branch_coverage": True},
            "totals": _summary(),
            "files": {
                "missing_summary.py": "not-a-dict",
                "bad_types.py": {
                    "summary": {
                        "num_statements": True,
                        "covered_lines": 1,
                        "num_branches": 1,
                        "percent_covered_display": 100,
                    }
                },
            },
        },
    )
    assert check_coverage.check_coverage(malformed) == 1


def test_check_coverage_rejects_bad_meta_and_branch_arcs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    files = {"src/a.py": {"summary": _summary()}}

    for name, meta in (("null_meta.json", None), ("list_meta.json", ["branch_coverage"])):
        report = _write_report(
            tmp_path / name,
            {"meta": meta, "totals": _summary(), "files": files},
        )
        assert check_coverage.check_coverage(report) == 1
        assert "has no branch columns" in capsys.readouterr().err

    non_dict_files = _write_report(tmp_path / "list_files.json", {"totals": {}, "files": []})
    assert check_coverage.check_coverage(non_dict_files) == 1
    assert "no usable totals/files mapping" in capsys.readouterr().err

    totals_no_num = _summary()
    del totals_no_num["num_branches"]
    missing_num_branches = _write_report(
        tmp_path / "missing_num_branches.json",
        {"meta": {"branch_coverage": True}, "totals": totals_no_num, "files": files},
    )
    assert check_coverage.check_coverage(missing_num_branches) == 1
    assert "has no branch columns" in capsys.readouterr().err

    untaken_only = _write_report(
        tmp_path / "untaken_only.json",
        {
            "meta": {"branch_coverage": True},
            "totals": _summary(covered_branches=3, display="97"),
            "files": {"src/a.py": {"summary": _summary()}},
        },
    )
    assert check_coverage.check_coverage(untaken_only) == 1
    out = capsys.readouterr().out
    assert "0 missed statement(s), 1 untaken branch(es)" in out


# --- check_workflows ------------------------------------------------------


def _valid_docker_publish_yaml() -> str:
    return (
        "permissions:\n"
        "  contents: read\n"
        "jobs:\n"
        "  gate:\n"
        f"    if: >-\n      {check_workflows.EXPECTED_GATE_CONDITION}\n"
        "    steps:\n"
        "      - uses: actions/checkout@0123456789abcdef0123456789abcdef01234567\n"
        "  docker-publish:\n"
        "    needs: [quality, gate]\n"
        f"    if: {check_workflows.EXPECTED_PUBLISH_CONDITION}\n"
        "    steps:\n"
        "      - uses: ./local-action\n"
    )


def test_check_workflows_passes_on_valid_fixture(tmp_path: Path) -> None:
    root = tmp_path / ".github"
    wf = root / "workflows"
    wf.mkdir(parents=True)
    (wf / "docker-publish.yml").write_text(_valid_docker_publish_yaml(), encoding="utf-8")
    (wf / "empty.yml").write_text("", encoding="utf-8")
    (root / "action.yml").write_text("name: helper\nruns:\n  steps:\n    - uses: ./sub\n", encoding="utf-8")
    assert check_workflows.main(["--root", str(root)]) == 0


def test_check_workflows_catches_all_security_violations(tmp_path: Path) -> None:
    root = tmp_path / ".github"
    wf = root / "workflows"
    wf.mkdir(parents=True)
    assert check_workflows.main(["--root", str(root)]) == 1

    (wf / "ci.yml").write_text(
        "jobs:\n  build:\n    permissions: write-all\n    steps:\n      - uses: actions/checkout@v4\n",
        encoding="utf-8",
    )
    (wf / "docker-publish.yml").write_text(
        "jobs:\n"
        "  gate:\n"
        "    if: github.event_name == 'push'\n"
        "  docker-publish:\n"
        "    needs: quality\n"
        "    if: always()\n",
        encoding="utf-8",
    )
    errors = check_workflows.check_workflows(root)
    assert any("unpinned uses" in err for err in errors)
    assert any("write-all permissions" in err for err in errors)
    assert any("missing top-level permissions block" in err for err in errors)
    assert any("permissions.contents" in err for err in errors)
    assert any("gate if changed" in err for err in errors)
    assert any("job needs must include quality and gate" in err for err in errors)
    assert any("job if changed" in err for err in errors)


def test_check_workflows_helper_branches() -> None:
    assert check_workflows._as_map(None) == {}
    assert check_workflows._extract_needs(None) == (set(), "missing needs")
    seq = yaml.compose("[a, b]")
    assert check_workflows._extract_needs(seq) == ({"a", "b"}, "a, b")
    mapping = yaml.compose("{a: 1}")
    assert check_workflows._extract_needs(mapping)[0] == set()


def test_check_workflows_gate_publish_and_needs_variants(tmp_path: Path) -> None:
    base = _valid_docker_publish_yaml()

    def errors_for(name: str, content: str) -> list[str]:
        root = tmp_path / name
        wf = root / "workflows"
        wf.mkdir(parents=True)
        (wf / "docker-publish.yml").write_text(content, encoding="utf-8")
        return check_workflows.check_workflows(root)

    write_perms = errors_for("write_perms", base.replace("contents: read", "contents: write"))
    assert any("permissions.contents: 'write'" in err for err in write_perms)

    gate_block = f"    if: >-\n      {check_workflows.EXPECTED_GATE_CONDITION}\n"
    missing_gate_if = errors_for("missing_gate_if", base.replace(gate_block, ""))
    assert any("missing gate if" in err for err in missing_gate_if)

    publish_if_line = f"    if: {check_workflows.EXPECTED_PUBLISH_CONDITION}\n"
    missing_publish_if = errors_for("missing_publish_if", base.replace(publish_if_line, ""))
    assert any("job if changed" in err and "missing if" in err for err in missing_publish_if)

    empty_needs = errors_for("empty_needs", base.replace("needs: [quality, gate]", "needs: []"))
    assert any("empty needs" in err for err in empty_needs)

    non_scalar_needs = errors_for(
        "non_scalar_needs", base.replace("needs: [quality, gate]", "needs: [quality, {a: 1}]")
    )
    assert any("job needs must include quality and gate: 'quality'" in err for err in non_scalar_needs)

    mixed_needs = errors_for("mixed_needs", base.replace("needs: [quality, gate]", "needs: [quality, {a: 1}, gate]"))
    assert not any("job needs must include" in err for err in mixed_needs)


# --- check_invariants -----------------------------------------------------


def _write_valid_repo(root: Path) -> None:
    src = root / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "transport.py").write_text("async def f():\n    return await _api_request('GET', '/x')\n", encoding="utf-8")
    (src / "ok.py").write_text(
        "def f() -> None:  # pragma: no cover  # justified\n"
        "    return None\n"
        "def g() -> None:  # pragma: no cover\n"
        "    # justified on next line\n"
        "    return None\n",
        encoding="utf-8",
    )
    (root / "AGENT.md").write_text("# AGENT\n\nConcise rules.\n", encoding="utf-8")
    adr_dir = root / "docs" / "architecture"
    adr_dir.mkdir(parents=True)
    (adr_dir / "README.md").write_text("# Index\n", encoding="utf-8")
    (adr_dir / "0001-sample.md").write_text(
        "# ADR 0001\n\nStatus: accepted\n\n## Context\n\nA.\n\n## Decision\n\nB.\n\n## Consequences\n\nC.\n",
        encoding="utf-8",
    )


def test_check_invariants_passes_on_valid_fixture_and_empty_root(tmp_path: Path) -> None:
    assert check_invariants.check_invariants(tmp_path / "empty") == []
    _write_valid_repo(tmp_path)
    assert check_invariants.main(["--root", str(tmp_path)]) == 0


def test_check_invariants_reports_all_violation_classes(tmp_path: Path) -> None:
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "bad.py").write_text(
        "from prefab_ui.sandbox._pyodide import RUNNER_JS\n"
        "def f(x):\n"
        "    assert x\n"
        "    _api_request('GET', '/x')\n"
        "    x._api_request('GET', '/y')\n"
        "    _ = x._ssl_context\n"
        "    x.__class__ = int\n"
        "    return x  # pragma: no cover\n",
        encoding="utf-8",
    )
    (tmp_path / "AGENT.md").write_text("line\n" * 45 + "x" * 5001, encoding="utf-8")
    adr_dir = tmp_path / "docs" / "architecture"
    adr_dir.mkdir(parents=True)
    (adr_dir / "0002-bad.md").write_text(
        "# ADR 0002\n\n## History\n\n> **Amendment** bad\n\nSee foo.py:42.\n",
        encoding="utf-8",
    )
    assert check_invariants.main(["--root", str(tmp_path)]) == 1
    errors = check_invariants.check_invariants(tmp_path)
    assert any("assert statement forbidden" in err for err in errors)
    assert any("direct _api_request call" in err for err in errors)
    assert any("banned private upstream attribute" in err for err in errors)
    assert any("banned private import" in err for err in errors)
    assert any("forbidden __class__ reassignment" in err for err in errors)
    assert any("missing adjacent reason comment" in err for err in errors)
    assert any("lines exceeds budget" in err for err in errors)
    assert any("bytes exceeds budget" in err for err in errors)
    assert any("ADR status lines must be exactly" in err for err in errors)
    assert any("ADR headings must be exactly" in err and "## History" in err for err in errors)
    assert any("forbidden amendment banner" in err for err in errors)
    assert any("file.py:NN reference outside inline code" in err for err in errors)


def test_check_invariants_private_pyodide_import_forms_and_calls(tmp_path: Path) -> None:
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "imports.py").write_text(
        "import prefab_ui.sandbox._pyodide\n"
        "import prefab_ui.sandbox._pyodide.sub\n"
        "import os, prefab_ui.sandbox._pyodide\n"
        "from prefab_ui.sandbox._pyodide import RUNNER_JS\n"
        "from prefab_ui.sandbox._pyodide.sub import X\n"
        "from prefab_ui.sandbox import _pyodide as p\n"
        "from prefab_ui.sandbox import other, _pyodide\n"
        "import os, prefab_ui\n"
        "from prefab_ui.sandbox import other\n"
        "from other.module import thing\n"
        "from . import sibling\n"
        "other_func()\n"
        "obj.other_method()\n",
        encoding="utf-8",
    )
    (src / "pragmas.py").write_text(
        "a = 1  # pragma: no cover\nb = 2\nc = 3  # pragma: no cover #\n# reason on next line\n",
        encoding="utf-8",
    )
    errors = check_invariants.check_invariants(tmp_path)
    import_errors = [err for err in errors if "banned private import" in err]
    assert len(import_errors) == 7
    assert sum("missing adjacent reason comment" in err for err in errors) == 1
    assert not any("direct _api_request call" in err for err in errors)


def test_check_invariants_strict_adr_status_headings_and_inline_code(tmp_path: Path) -> None:
    adr_dir = tmp_path / "docs" / "architecture"
    adr_dir.mkdir(parents=True)
    body = "## Context\n\nA.\n\n## Decision\n\nB.\n\n## Consequences\n\nC.\n"
    (adr_dir / "0001-proposed.md").write_text(
        f"# ADR 1\n\nStatus: proposed\n\nInline `Status: accepted` does not count.\n\n{body}",
        encoding="utf-8",
    )
    (adr_dir / "0002-extra.md").write_text(f"# ADR 2\n\nStatus: accepted\n\n{body}\n## Extra\n", encoding="utf-8")
    (adr_dir / "0003-duplicate.md").write_text(
        f"# ADR 3\n\nStatus: accepted\nStatus: accepted\n\n{body}", encoding="utf-8"
    )
    (adr_dir / "0004-inline.md").write_text(
        f"# ADR 4\n\nStatus: accepted\n\nInline `## History`, `## Status`, and `foo.py:42` are fine.\n\n{body}",
        encoding="utf-8",
    )

    errors = check_invariants.check_invariants(tmp_path)
    assert sum("0001-proposed.md" in err and "ADR status lines" in err for err in errors) == 1
    assert sum("0002-extra.md" in err and "ADR headings" in err for err in errors) == 1
    assert sum("0003-duplicate.md" in err and "ADR status lines" in err for err in errors) == 1
    assert not any("0004-inline.md" in err for err in errors)


def test_check_invariants_phase1_environ_restriction(tmp_path: Path) -> None:
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    for allowed in ("config.py", "__main__.py", "profile_access.py"):
        (src / allowed).write_text(
            "import os\nx = os.environ.get('A')\ny = os.getenv('B')\n",
            encoding="utf-8",
        )
    (src / "allowed_lookalikes.py").write_text(
        "import os\na = os.name\nb = os.path\nc = other.environ\nd = obj.getenv('X')\n"
        "class Holder:\n    environ = {}\n",
        encoding="utf-8",
    )
    (src / "bad_env.py").write_text(
        "import os\nvals = list(os.environ.items())\nv = os.getenv('KEY')\n",
        encoding="utf-8",
    )
    (src / "bad_getenv.py").write_text(
        "import os\ndef f() -> str:\n    return os.getenv('X', '')\n",
        encoding="utf-8",
    )
    errors = check_invariants.check_invariants(tmp_path)
    env_errors = [err for err in errors if "os.environ/os.getenv forbidden" in err]
    assert len(env_errors) == 3
    assert any("bad_env.py:2:" in err for err in env_errors)
    assert any("bad_env.py:3:" in err for err in env_errors)
    assert any("bad_getenv.py:3:" in err for err in env_errors)
    assert not any("allowed_lookalikes.py" in err for err in env_errors)
    assert not any("config.py" in err for err in env_errors)


def test_check_invariants_phase2_bans_runtime_jsonschema_imports(tmp_path: Path) -> None:
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "bad_import.py").write_text("import jsonschema\n", encoding="utf-8")
    (src / "bad_from.py").write_text("from jsonschema.validators import Draft202012Validator\n", encoding="utf-8")
    (src / "ok.py").write_text("import json\n", encoding="utf-8")
    errors = check_invariants.check_invariants(tmp_path)
    js_errors = [err for err in errors if "jsonschema" in err]
    assert len(js_errors) == 2
    assert any("bad_import.py:1:" in err for err in js_errors)
    assert any("bad_from.py:1:" in err for err in js_errors)


def test_check_invariants_bans_private_search_hooks_and_fn_reassignment(tmp_path: Path) -> None:
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "hooks.py").write_text(
        "def f(transform, tool):\n"
        "    transform._make_search_tool()\n"
        "    x = transform._make_call_tool\n"
        "    y = transform._search_result_serializer\n"
        "    tool.fn = lambda: None\n"
        "    tool.fn: object = None\n"
        "    tool.fn += 1\n"
        "    z = tool.fn\n"
        "    plain = 1\n"
        "    obj.other = 2\n"
        "    return x, y, z, plain\n",
        encoding="utf-8",
    )
    errors = check_invariants.check_invariants(tmp_path)
    private_attrs = [err for err in errors if "banned private upstream attribute" in err]
    assert len(private_attrs) == 3
    for attr in ("_make_search_tool", "_make_call_tool", "_search_result_serializer"):
        assert any(attr in err for err in private_attrs)
    fn_errors = [err for err in errors if "FunctionTool.fn reassignment" in err]
    assert len(fn_errors) == 3


def test_assignment_target_helper_forms() -> None:
    import ast

    assign = ast.parse("a = b = 1\n").body[0]
    ann = ast.parse("x: int = 1\n").body[0]
    aug = ast.parse("x += 1\n").body[0]
    assert isinstance(assign, ast.Assign)
    assert isinstance(ann, ast.AnnAssign)
    assert isinstance(aug, ast.AugAssign)
    assert len(check_invariants._assignment_targets(assign)) == 2
    assert len(check_invariants._assignment_targets(ann)) == 1
    assert len(check_invariants._assignment_targets(aug)) == 1
