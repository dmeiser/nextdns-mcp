"""The result ceilings are one definition and one measure (issue #1066).

The render path and the hand-written chart surface each carried their own copy
of ``MAX_RESULT_BYTES`` and measured a result with their own JSON separators,
so the same document could pass one ceiling and fail the other. The limits this
module pins are the consolidated ceiling, the single measure that counts
against it (held in ``generative_validation``), and the sandbox and search call
sites that now name their budgets.

SPDX-License-Identifier: MIT
"""

import ast
import inspect
import json
from typing import Any
from unittest.mock import MagicMock

import pytest
from prefab_ui.app import PrefabApp
from pydantic import TypeAdapter

from nextdns_mcp import chart_ui as chart_ui_module
from nextdns_mcp import constants
from nextdns_mcp import generative as generative_module
from nextdns_mcp import generative_sandbox as sandbox_module
from nextdns_mcp import tool_search as tool_search_module
from nextdns_mcp.generative_validation import result_size_bytes

CEILING_CONSUMERS = (chart_ui_module, generative_module, sandbox_module)


def _module_level_names(module: Any) -> set[str]:
    """Names the module assigns itself at module level (imports are not assignments)."""
    names: set[str] = set()
    for node in ast.parse(inspect.getsource(module)).body:
        if isinstance(node, ast.Assign):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_the_result_ceiling_is_one_definition():
    """Each consumer reads the shared ceiling; none re-declares it."""
    assert constants.MAX_RESULT_BYTES == 256 * 1024
    for module in CEILING_CONSUMERS:
        assert "MAX_RESULT_BYTES" not in _module_level_names(module), module.__name__
        assert module.MAX_RESULT_BYTES == constants.MAX_RESULT_BYTES, module.__name__


def test_the_sandbox_wire_cap_still_derives_from_the_ceiling():
    """The bounded stdout read stays the ceiling plus its framing slack."""
    assert sandbox_module.MAX_WIRE_LINE_BYTES == constants.MAX_RESULT_BYTES + sandbox_module.WIRE_LINE_SLACK


def test_wire_measure_matches_the_serializer_the_wire_uses():
    """``json_wire_bytes`` charges exactly what pydantic writes for the same payload."""
    # A finite float whose pydantic encoding differs from stdlib's (1e-5 -> 0.00001).
    payload = {"view": {"type": "Text", "props": {"n": 1e-5, "text": "café — 例え"}}}
    wire = TypeAdapter(Any).dump_json(payload)
    assert constants.json_wire_bytes(payload) == len(wire)
    # Pydantic writes the float as 0.00001 (7 bytes) where stdlib writes 1e-05 (5 bytes),
    # so the wire measure is strictly larger than the compact stdlib measure here.
    stdlib = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert constants.json_wire_bytes(payload) > len(stdlib)
    assert b"\\u" not in wire


def test_a_float_whose_encoding_differs_is_measured_in_wire_bytes():
    """A boundary regression: the float is charged pydantic's 7 bytes, not stdlib's 5."""
    assert constants.json_wire_bytes({"v": 1e-5}) == len(b'{"v":0.00001}')
    # The same payload under stdlib would be two bytes short of the truth.
    assert len(json.dumps({"v": 1e-5}, separators=(",", ":")).encode("utf-8")) == len(b'{"v":1e-05}')
    assert (
        constants.json_wire_bytes({"v": 1e-5}) - len(json.dumps({"v": 1e-5}, separators=(",", ":")).encode("utf-8"))
        == 2
    )


def test_both_render_ceilings_measure_the_same_bytes():
    """A render and a chart count the same document identically, non-ASCII included."""
    app = PrefabApp.from_json({"view": {"type": "Text", "props": {"n": 1e-5, "text": "café — 例え" * 40}}})
    assert result_size_bytes(app) == chart_ui_module.rendered_app_bytes(app)


def test_reap_waits_the_named_timeout(monkeypatch: pytest.MonkeyPatch):
    """The terminate grace period comes from ``SANDBOX_REAP_TIMEOUT``."""
    monkeypatch.setattr(sandbox_module, "SANDBOX_REAP_TIMEOUT", 7.0)
    proc = MagicMock(name="proc")
    proc.poll.return_value = None

    sandbox_module._reap_process(proc)

    proc.wait.assert_called_once_with(timeout=7.0)
    proc.kill.assert_not_called()


def test_startup_error_truncates_at_the_named_limits(monkeypatch: pytest.MonkeyPatch):
    """The startup failure report's cut and its kept edges are both named."""
    monkeypatch.setattr(sandbox_module, "MAX_STARTUP_ERROR_CHARS", 20)
    monkeypatch.setattr(sandbox_module, "STARTUP_ERROR_EDGE_CHARS", 5)

    message = str(sandbox_module._startup_error(["a" * 30]))

    assert message == "Pyodide sandbox failed to start:\naaaaa\n...\naaaaa"


def test_the_query_cap_is_named_at_its_slice():
    """``MAX_SEARCH_QUERY_CHARS`` is the cap the scoring path slices by."""
    assert "MAX_SEARCH_QUERY_CHARS" in _module_level_names(tool_search_module)
    assert tool_search_module.MAX_SEARCH_QUERY_CHARS == 512
    assert "query[:MAX_SEARCH_QUERY_CHARS]" in inspect.getsource(tool_search_module.FallbackBM25SearchTransform._search)
    assert "[:512]" not in inspect.getsource(tool_search_module)
