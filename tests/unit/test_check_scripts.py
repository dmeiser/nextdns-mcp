"""Unit tests for the standalone CI validator scripts using synthetic fixtures."""

from __future__ import annotations

import ast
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


def _expression(source: str) -> ast.expr:
    """The single expression statement of ``source``, for helper-level probes."""
    stmt = ast.parse(source).body[0]
    assert isinstance(stmt, ast.Expr)
    return stmt.value


def _call(source: str) -> ast.Call:
    """The single call expression of ``source``, for helper-level probes."""
    value = _expression(source)
    assert isinstance(value, ast.Call)
    return value


def test_check_invariants_logger_call_helper_forms() -> None:
    """Only INFO-or-above log calls on logger-shaped receivers are log calls."""
    assert check_invariants._logger_call_method(_call("logger.info('x')")) == "info"
    assert check_invariants._logger_call_method(_call("app_logger.warning('x')")) == "warning"
    assert check_invariants._logger_call_method(_call("logger.exception('x')")) == "exception"
    assert check_invariants._logger_call_method(_call("logger.warn('x')")) == "warn"
    assert check_invariants._logger_call_method(_call("logger.fatal('x')")) == "fatal"
    # ``debug`` is the ADR 0010 §5 door: never a log call here.
    assert check_invariants._logger_call_method(_call("logger.debug('x', url)")) is None
    # ``log`` counts unless its first level argument is the DEBUG door.
    assert check_invariants._logger_call_method(_call("logger.log(logging.INFO, 'x')")) == "log"
    assert check_invariants._logger_call_method(_call("logger.log(logging.DEBUG, 'x')")) is None
    assert check_invariants._logger_call_method(_call("logger.log(10, 'x')")) is None
    assert check_invariants._logger_call_method(_call("logger.log()")) == "log"
    # The logging module itself and its getLogger() are logger receivers.
    assert check_invariants._logger_call_method(_call("logging.info('x')")) == "info"
    assert check_invariants._logger_call_method(_call("logging.getLogger(__name__).info('x')")) == "info"
    # Attribute receivers: self.logger and *.logger shapes.
    assert check_invariants._logger_call_method(_call("self.logger.warning('x')")) == "warning"
    assert check_invariants._logger_call_method(_call("app.logger.error('x')")) == "error"
    assert check_invariants._logger_call_method(_call("self.app.info('x')")) is None
    assert check_invariants._logger_call_method(_call("make_logger().info('x')")) is None
    assert check_invariants._logger_call_method(_call("obj.factory().info('x')")) is None
    assert check_invariants._logger_call_method(_call("choices[0].info('x')")) is None
    # A non-logger receiver never counts, however the method is spelled.
    assert check_invariants._logger_call_method(_call("task.exception()")) is None
    assert check_invariants._logger_call_method(_call("task.log(20, 'x')")) is None
    # A method outside the INFO-or-above set is not a log call.
    assert check_invariants._logger_call_method(_call("obj.other_method()")) is None
    # A bare-name call is not an attribute call at all.
    assert check_invariants._logger_call_method(_call("_api_request('GET', '/x')")) is None


def test_check_invariants_debug_level_helper_forms() -> None:
    """Only the literal 10 and ``logging.DEBUG`` open the debug door."""
    assert check_invariants._is_debug_level(_expression("10"))
    assert check_invariants._is_debug_level(_expression("logging.DEBUG"))
    assert not check_invariants._is_debug_level(_expression("20"))
    assert not check_invariants._is_debug_level(_expression("logging.INFO"))
    assert not check_invariants._is_debug_level(_expression("level"))


def test_check_invariants_url_masking_helper_forms() -> None:
    """``redacted(...)``/``log_safe_error(...)`` mask; nothing else does."""
    assert check_invariants._is_url_masking_call(_call("redacted(url)"))
    assert check_invariants._is_url_masking_call(_call("client_mod.log_safe_error(e)"))
    assert not check_invariants._is_url_masking_call(_call("helper(url)"))
    assert not check_invariants._is_url_masking_call(_call("client_mod.other(e)"))
    assert not check_invariants._is_url_masking_call(_call("choices[0](url)"))
    # A non-call expression is never a masking call.
    assert not check_invariants._is_url_masking_call(_expression("url"))
    assert not check_invariants._is_url_masking_call(_expression("response.url"))


def test_check_invariants_unredacted_url_helper_forms() -> None:
    """Raw URL identifiers trip the walk unless a masker wraps them."""
    assert check_invariants._carries_unredacted_url(_expression("url"))
    assert check_invariants._carries_unredacted_url(_expression("raw_url"))
    assert check_invariants._carries_unredacted_url(_expression("request_url"))
    assert check_invariants._carries_unredacted_url(_expression("target_url"))
    assert check_invariants._carries_unredacted_url(_expression("download_url"))
    assert check_invariants._carries_unredacted_url(_expression("url_str"))
    assert check_invariants._carries_unredacted_url(_expression("response.url"))
    assert check_invariants._carries_unredacted_url(_expression("f'{url}'"))
    assert check_invariants._carries_unredacted_url(_call("helper(url)"))
    assert check_invariants._carries_unredacted_url(_call("client_mod.other(url)"))
    assert not check_invariants._carries_unredacted_url(_call("redacted(url)"))
    assert not check_invariants._carries_unredacted_url(_call("client_mod.log_safe_error(e)"))
    assert not check_invariants._carries_unredacted_url(_expression("f'{redacted(url)}'"))
    assert not check_invariants._carries_unredacted_url(_expression("logged_path"))
    assert not check_invariants._carries_unredacted_url(_expression("url_path"))
    assert not check_invariants._carries_unredacted_url(_expression("urlish"))
    assert not check_invariants._carries_unredacted_url(_expression("snapshot.api_base"))
    assert not check_invariants._carries_unredacted_url(_expression("1"))


def test_check_invariants_flags_unredacted_url_log_arguments(tmp_path: Path) -> None:
    """Every INFO-or-above log argument carrying a raw URL identifier is flagged.

    Covers every logger-receiver shape (bare/``*_logger`` names, ``self.logger``,
    ``*.logger``, the ``logging`` module, and ``logging.getLogger(...)``), the
    extended method set (``warn``/``fatal``), the ``log()`` level door, and the
    broadened raw-URL names (``url_str`` and any ``*_url``).
    """
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "loggers.py").write_text(
        """\
import logging

import client_mod

logger = logging.getLogger(__name__)
app_logger = logging.getLogger(__name__)


class Holder:
    'Holds a logger attribute for the receiver-shape probes.'

    def report(self, url, url_str, download_url):
        self.logger.error("r", url)
        self.logger.warning("s", url_str)
        self.logger.info("t", download_url)
        self.app.info("u", url)
        return None


def collect(url, raw_url, request_url, target_url, response, snapshot, logged_path, helpers, choices):
    logger.info("a", url)
    app_logger.warning("b", raw_url)
    logger.error("c", url=url)
    logger.critical("d", request_url)
    logger.exception("e", target_url)
    logger.info("f", response.url)
    logger.info("g", helpers(url))
    logger.info("h", client_mod.other(url))
    logger.info("i", choices[0](url))
    logger.info("j", f"{url}")
    logger.info("q", url=url, request_url=request_url)
    logger.info("k", redacted(url))
    logger.info("l", client_mod.log_safe_error(response))
    logger.info("m", f"{redacted(url)}")
    logger.info("n", snapshot.api_base)
    logger.info("o", logged_path)
    logger.debug("p", url)
    logger.warn("v", target_url)
    logger.fatal("w", request_url)
    logger.log(logging.INFO, "x", url)
    logger.log(10, "y", url)
    logger.log(logging.DEBUG, "z", url)
    logging.info("aa", url)
    logging.getLogger(__name__).warning("bb", url)
    holder = Holder()
    holder.report(url, url, url)
    logger.exception()
    return None
""",
        encoding="utf-8",
    )
    errors = check_invariants.check_invariants(tmp_path)
    url_errors = [err for err in errors if "unredacted URL argument" in err]
    # The flagged arguments sit on lines 13-15 (the Holder receiver shapes) and
    # lines 21-31, 38-40, 43-44 (line 31 counts twice: both keyword values);
    # every masked, debug-gated, non-logger-receiver, and non-URL-identifier
    # argument stays clean.
    flagged_lines = sorted(int(err.split(":")[1]) for err in url_errors)
    assert flagged_lines == [13, 14, 15, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 31, 38, 39, 40, 43, 44]
    assert any("logger.info()" in err for err in url_errors)
    assert any("logger.warning()" in err for err in url_errors)
    assert any("logger.error()" in err for err in url_errors)
    assert any("logger.critical()" in err for err in url_errors)
    assert any("logger.exception()" in err for err in url_errors)
    assert any("logger.warn()" in err for err in url_errors)
    assert any("logger.fatal()" in err for err in url_errors)
    assert any("logger.log()" in err for err in url_errors)
    assert not any("debug" in err for err in errors)


def test_check_invariants_ticket_reference_budget(tmp_path: Path) -> None:
    """Ticket references in ``src/`` are counted across every file, budget 10."""
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "at_budget.py").write_text(
        "# issue #1\n# issue #2\n# WORK-3\n# WORK-4\n# PR #5\n"
        "# PR #6\n# issue #7\n# WORK-8\n# PR #9\n# issue #10\nx = 1\n",
        encoding="utf-8",
    )
    assert check_invariants.check_invariants(tmp_path) == []

    (src / "one_over.py").write_text("# issue #11\nx = 2\n", encoding="utf-8")
    errors = check_invariants.check_invariants(tmp_path)
    assert any("11 ticket references, over the budget of 10" in err for err in errors)


def test_check_invariants_ticket_reference_budget_scopes_to_prose(tmp_path: Path) -> None:
    """Only comment tokens and docstrings count; code strings never do.

    Ten references in prose (module, class, and async docstrings plus comment
    tokens) sit exactly at the budget. The code strings below carry two more
    ``issue #`` shapes that would tip it over if counted, plus a hex color, a
    single digit, and a markdown heading that the regex itself must reject.
    """
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "prose.py").write_text(
        '"""Module docstring: closes Issue #101."""\n'
        'note = "issue #998 and issue #999"\n'
        "color = '#10b981'\n"
        "tag = '#1'\n"
        "heading = '## Notes'\n"
        "class Thing:\n"
        '    """Class docstring: see PR #45."""\n'
        "    async def go(self):\n"
        '        """Async docstring: (#766) landed."""\n'
        "        return None\n"
        "    def plain(self):\n"
        "        return None\n"
        "# issue #7 and WORK-8\n"
        "# PR #9 (#10)\n"
        "# WORK-12\n"
        "# issue #13\n"
        "def f():\n"
        "    # (#11) in a comment\n"
        "    return None\n",
        encoding="utf-8",
    )
    assert check_invariants.check_invariants(tmp_path) == []

    (src / "one_over_prose.py").write_text("# a bare (#12) reference\nx = 1\n", encoding="utf-8")
    errors = check_invariants.check_invariants(tmp_path)
    assert any("11 ticket references, over the budget of 10" in err for err in errors)
