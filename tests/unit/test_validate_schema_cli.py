"""Unit tests for the schema validator CLI and reference-resolution edges.

Covers validate_schema.py's path/operation indexing, non-consuming ref-cycle
guards, unresolvable/recursive schema failures, CLI argument handling, and
exit codes without requiring a container.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from referencing.exceptions import Unresolvable

from scripts import validate_schema as vs


def test_iter_path_items_and_duplicate_operation_ids() -> None:
    assert list(vs._iter_path_items({"paths": "not-a-dict"})) == []
    assert list(vs._iter_path_items({"paths": {"/x": "not-a-dict"}})) == []

    spec = {
        "paths": {
            "/a": {
                "get": {
                    "operationId": "dup",
                    "responses": {"200": {"content": {"application/json": {"schema": {"type": "string"}}}}},
                },
                "post": {
                    "operationId": "dup",
                    "responses": {"200": {"content": {"application/json": {"schema": {"type": "int"}}}}},
                },
                "put": {"responses": {"200": {"content": {"application/json": {"schema": {"type": "int"}}}}}},
            }
        }
    }
    assert vs.get_operation_response_schema(spec, "dup") == {"type": "string"}
    assert vs.spec_operations(spec) == {"dup": "post"}


def test_validation_errors_handles_non_dict_unresolvable_and_recursion(monkeypatch: pytest.MonkeyPatch) -> None:
    spec: dict[str, Any] = {"components": {"schemas": {}}}
    non_dict_schema: Any = "not-a-dict"
    assert vs._validation_errors(spec, "nonDict", non_dict_schema, {}) == []

    class _UnresolvableValidator:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def iter_errors(self, data: Any) -> Any:
            raise Unresolvable("missing target")

    monkeypatch.setattr("scripts.validate_schema.jsonschema.Draft202012Validator", _UnresolvableValidator)
    assert vs._validation_errors(spec, "unresolvable", {"$ref": "#/missing"}, {}) == [
        "$: unresolvable schema reference: missing target"
    ]

    class _RecursiveValidator:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def iter_errors(self, data: Any) -> Any:
            raise RecursionError("cycle")

    monkeypatch.setattr("scripts.validate_schema.jsonschema.Draft202012Validator", _RecursiveValidator)
    assert vs._validation_errors(spec, "recursive", {"type": "object"}, {}) == [
        "$: schema reference recurses back to itself without descending into the instance"
    ]


def test_same_instance_members_and_body_ref_cycles() -> None:
    schema = {
        "allOf": [{"type": "object"}],
        "dependentSchemas": {"a": {"type": "string"}, "b": {"type": "int"}},
        "not": {"type": "null"},
    }
    members = list(vs._same_instance_members(schema))
    assert len(members) == 4

    cyclic_spec = {
        "components": {"schemas": {"A": {"$ref": "#/components/schemas/B"}, "B": {"$ref": "#/components/schemas/A"}}}
    }
    assert vs._resolve_body_schema(cyclic_spec, {"$ref": "#/components/schemas/A"}) == {}
    assert vs._resolve_body_schema(cyclic_spec, {"$ref": 42}) == {}
    target = vs._resolve_body_schema(cyclic_spec, {"$ref": "#/components/schemas/Missing"})
    assert target == {}


def test_validate_tool_response_skips_empty_success() -> None:
    assert vs.validate_tool_response("anyTool", {"success": True}, {}) == ("SKIPPED", [])


def test_load_spec_and_response_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("paths: [\n")
    with pytest.raises(SystemExit) as exc:
        vs._load_spec_and_response(bad_yaml, "{}")
    assert exc.value.code == 1
    assert "Failed to parse OpenAPI spec" in capsys.readouterr().err

    good_spec = tmp_path / "spec.yaml"
    good_spec.write_text("paths: {}\n")
    with pytest.raises(SystemExit) as exc:
        vs._load_spec_and_response(good_spec, "{not-json")
    assert exc.value.code == 1
    assert "Failed to parse JSON response" in capsys.readouterr().err


def test_report_verdict_all_statuses(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        vs._report_verdict("t", "SKIPPED", ["no schema"])
    assert exc.value.code == 0
    assert "WARNING: no schema" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        vs._report_verdict("t", "SKIPPED", [])
    assert exc.value.code == 0
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc:
        vs._report_verdict("t", "VALID", [])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == "VALID"

    with pytest.raises(SystemExit) as exc:
        vs._report_verdict("t", "INVALID", ["op:", "  - bad type"])
    assert exc.value.code == 1
    assert "SCHEMA_ERRORS" in capsys.readouterr().err


def test_main_cli_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("sys.argv", ["validate_schema.py"])
    with pytest.raises(SystemExit) as exc:
        vs.main()
    assert exc.value.code == 1
    assert "Usage: validate_schema.py" in capsys.readouterr().err

    missing = tmp_path / "absent.yaml"
    monkeypatch.setattr(vs, "SPEC_PATH", missing)
    monkeypatch.setattr("sys.argv", ["validate_schema.py", "listProfiles", "{}"])
    with pytest.raises(SystemExit) as exc:
        vs.main()
    assert exc.value.code == 1
    assert "OpenAPI spec not found" in capsys.readouterr().err

    spec_file = tmp_path / "spec.yaml"
    spec_file.write_text(
        "paths:\n"
        "  /things:\n"
        "    get:\n"
        "      operationId: getThings\n"
        "      responses:\n"
        "        '200':\n"
        "          content:\n"
        "            application/json:\n"
        "              schema:\n"
        "                type: object\n"
        "                required: [name]\n"
        "                properties:\n"
        "                  name: {type: string}\n"
    )
    monkeypatch.setattr(vs, "SPEC_PATH", spec_file)
    monkeypatch.setattr("sys.argv", ["validate_schema.py", "getThings", '{"name": "ok"}'])
    with pytest.raises(SystemExit) as exc:
        vs.main()
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == "VALID"

    monkeypatch.setattr("sys.argv", ["validate_schema.py", "getThings", '{"name": 123}'])
    with pytest.raises(SystemExit) as exc:
        vs.main()
    assert exc.value.code == 1
