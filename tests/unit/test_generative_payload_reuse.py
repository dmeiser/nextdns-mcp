"""Payload-reuse probes for the generate_prefab_ui request and response paths (WORK-354).

One payload crosses three readers on a render: the size guard, the sandbox
request frame, and — on the response — the result cap, generated-tree
validation, and FastMCP's Prefab conversion. These tests pin that each payload
is serialized once and that the wire bytes and cap behaviour stay unchanged.
"""

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from prefab_ui.app import PrefabApp

from nextdns_mcp import chart_ui
from nextdns_mcp import generative as generative_module
from nextdns_mcp import generative_sandbox as sandbox_module
from nextdns_mcp.constants import json_wire_bytes
from nextdns_mcp.generative import PrefabGenerativeUI
from nextdns_mcp.generative_sandbox import MAX_RESULT_BYTES
from nextdns_mcp.generative_validation import MAX_DATA_BYTES, WirePayload, validated_payload
from tests.unit._generative_support import (
    stub_worker as _stub_worker,
)
from tests.unit._generative_support import (
    tool_map as _tool_map,
)
from tests.unit.test_generative_sandbox import _attach_worker, _StubProcess

_WIRE_VIEW = {"type": "Text", "props": {"text": "hello"}}



def _resolver_double() -> Callable[..., Any]:
    """A tool_resolver double that records every reference it was asked about."""

    def resolve(ref: Any) -> Any:
        resolve.seen.append(ref)  # type: ignore[attr-defined]
        return SimpleNamespace(name="__h_peer", local_name="peer", unwrap_result=False)

    resolve.seen = []  # type: ignore[attr-defined]
    return resolve


def test_guard_object_data_hands_on_the_buffer_it_measured():
    """The measured serialization is the one the request frame needs, not a throwaway."""
    payload = {"k": "v", "nested": {"n": [1, 2]}}
    guarded = validated_payload("print(1)", payload)
    assert isinstance(guarded, WirePayload)
    assert guarded == payload, "the payload must stay equal to the dict the tool was given"
    assert guarded.json_text == json.dumps(payload, allow_nan=False)


def test_guard_string_data_hands_on_the_buffer_it_measured():
    """The JSON-text form is charged on the same text the frame carries, and hands it on.

    Parsing and re-serializing is what the text form costs, so the guard measures
    that serialization instead of the argument's UTF-8 length: charging the input
    text hid the ``ensure_ascii`` expansion and let the frame carry a payload past
    the cap the dict form is refused at.
    """
    document = {"k": "é", "nested": {"n": [1, 2]}}
    guarded = validated_payload("print(1)", json.dumps(document))
    assert isinstance(guarded, WirePayload)
    assert guarded == document, "the payload must stay equal to the parsed document"
    assert guarded.json_text == json.dumps(document, allow_nan=False)


def test_string_data_frame_bytes_are_the_legacy_whole_frame_bytes():
    """Splicing the text form's buffer changes the passes over it, not the wire bytes."""
    payload = validated_payload("print(1)", '{"k": "é"}')
    request_id = "0" * 32
    code = "print('hi')"
    legacy = (json.dumps({"id": request_id, "code": code, "data": {"k": "é"}}, allow_nan=False) + "\n").encode()
    assert sandbox_module._request_frame(request_id, code, payload) == legacy


def test_guard_object_data_still_enforces_the_byte_cap():
    oversize = {"k": "b" * (MAX_DATA_BYTES + 1)}
    with pytest.raises(ValueError, match="data exceeds maximum size"):
        validated_payload("print(1)", oversize)


@pytest.mark.parametrize(
    "data",
    [
        None,
        {"k": "v"},
        WirePayload({"k": "v"}, '{"k": "v"}'),
    ],
)
def test_request_frame_bytes_are_unchanged_by_the_reused_payload(data: dict[str, Any] | None) -> None:
    """Splicing the payload's text into the frame changes the passes, not the wire bytes."""
    request_id = "0" * 32
    code = "print('hi')"
    legacy = (json.dumps({"id": request_id, "code": code, "data": data or {}}, allow_nan=False) + "\n").encode()
    assert sandbox_module._request_frame(request_id, code, data) == legacy


@pytest.mark.asyncio
async def test_run_does_not_serialize_a_guarded_payload_a_second_time(monkeypatch) -> None:
    """Oracle: the request path serializes `data` once, in the size guard.

    Pre-fix, ``_exchange`` walked the payload again to build the frame, so a
    ``json.dumps`` over the payload dict was unavoidable on every request. With
    the guard's buffer carried on the payload, any dict serialization on this
    path is the duplicate this ticket names.
    """
    real_dumps = json.dumps

    def _no_dict_dumps(obj: Any, *args: Any, **kwargs: Any) -> str:
        assert not isinstance(obj, dict), "the data payload was serialized a second time"
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(sandbox_module, "json", SimpleNamespace(dumps=_no_dict_dumps, loads=json.loads))
    sandbox = sandbox_module.DenoPyodideSandbox()
    proc = _StubProcess()
    _attach_worker(sandbox, proc)

    assert await sandbox.run("print(1)", data=WirePayload({"k": "v"}, '{"k": "v"}')) == {"view": "ok"}
    assert proc.requests[0]["data"] == {"k": "v"}


@pytest.mark.asyncio
async def test_generate_ui_serializes_the_response_payload_once():
    """The cap, tree validation and FastMCP conversion share one serialized response."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    real_to_json = PrefabApp.to_json
    calls: list[bool] = []

    def counting_to_json(self: PrefabApp, *, tool_resolver: Any = None) -> dict[str, Any]:
        calls.append(tool_resolver is not None)
        return real_to_json(self, tool_resolver=tool_resolver)

    with (
        patch.object(generative_module.prefab_generative, "execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
        patch.object(PrefabApp, "to_json", counting_to_json),
    ):
        mock_exec.return_value = PrefabApp.from_json({"view": _WIRE_VIEW})
        rendered = await gen_tool.fn(code="print(1)")
        result = gen_tool.convert_result(rendered)

    assert len(calls) == 1, f"the response payload serialized {len(calls)} times"
    assert isinstance(rendered, chart_ui.RenderedApp)
    assert result.structured_content == rendered.to_json()
    assert result.structured_content["view"]["children"][0]["type"] == "Text"


def test_wire_built_payload_ignores_the_tool_resolver():
    """The shortcut RenderedApp takes rests here: nothing in a wire-built app resolves."""
    wire = {
        "view": {"type": "Button", "props": {"label": "go", "action": {"action": "toolCall", "tool": "peer"}}},
        "tools": [{"name": "peer", "description": "d", "result": {"type": "string"}}],
    }
    untagged = PrefabApp.from_json(wire)
    tagged = chart_ui.rendered_app(PrefabApp.from_json(wire))
    resolve = _resolver_double()

    # Ask Prefab's own serializer first: the premise is only pinned if the base
    # app is the one that actually sees the resolver.
    resolver_aware = untagged.to_json(tool_resolver=resolve)
    assert resolve.seen == [], "a wire-built app handed the resolver something to rewrite"
    assert resolver_aware["tools"][0]["name"] == "peer"

    guarded = tagged.to_json()
    assert guarded == resolver_aware
    assert tagged.to_json(tool_resolver=resolve) == resolver_aware


def test_tagged_app_forwards_the_resolver_before_the_cache_exists():
    """A resolver on a cache miss reaches Prefab's serializer and is not cached."""
    app = chart_ui.rendered_app(PrefabApp.from_json({"view": _WIRE_VIEW}))
    resolve = _resolver_double()
    real_to_json = PrefabApp.to_json
    seen: list[Any] = []

    def spy(self: PrefabApp, *, tool_resolver: Any = None) -> dict[str, Any]:
        seen.append(tool_resolver)
        return real_to_json(self, tool_resolver=tool_resolver)

    with patch.object(PrefabApp, "to_json", spy):
        app.to_json(tool_resolver=resolve)
        app.to_json(tool_resolver=resolve)
        assert seen == [resolve, resolve]
        app.to_json()
        app.to_json(tool_resolver=resolve)
    assert seen == [resolve, resolve, None]


def test_cached_payload_is_copied_for_each_reader():
    """Metadata a consumer attaches to its payload cannot pollute a later reader."""
    app = chart_ui.rendered_app(PrefabApp.from_json({"view": _WIRE_VIEW}))

    first = app.to_json()
    first["_meta"] = {"fastmcp": {"toolNames": {"x": "y"}}}

    assert "_meta" not in app.to_json()


def test_rendered_app_copies_fields_without_mutating_the_input_and_hands_on_anything_else():
    """The wrapper carries the app's fields without re-tagging the input or writing its ``__dict__``."""
    app = PrefabApp.from_json({"view": _WIRE_VIEW, "state": {"n": 1}, "mode": "dark"})
    before = app.model_dump(by_alias=True)
    fields_set = app.model_fields_set
    app_dict_before = dict(app.__dict__)
    wire = app.to_json()

    tagged = chart_ui.rendered_app(app)

    assert isinstance(tagged, chart_ui.RenderedApp)
    assert tagged is not app
    assert type(app) is PrefabApp
    assert app.__dict__ == app_dict_before
    assert tagged.model_dump(by_alias=True) == before
    assert tagged.model_fields_set == fields_set
    assert tagged.to_json() == wire
    assert "_wire_payload" not in tagged.__dict__, "the cached payload must live in Pydantic private state"
    assert tagged._wire_payload == wire
    assert chart_ui.rendered_app(tagged) is tagged
    stub = object()
    assert chart_ui.rendered_app(stub) is stub  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(("delta", "accepted"), [(0, True), (1, False)])
async def test_result_cap_boundary_holds_for_a_rendered_app(delta: int, accepted: bool):
    """The shared payload does not move MAX_RESULT_BYTES: at the cap passes, one byte over fails."""
    # A float whose pydantic encoding differs from stdlib's (1e-5 -> 0.00001)
    # travels with the payload so the boundary is exercised on the wire measure.
    probe = PrefabApp.from_json({"view": {"type": "Text", "props": {"n": 1e-5, "text": "x"}}})
    overhead = json_wire_bytes(probe.to_json()) - 1
    text = "x" * (MAX_RESULT_BYTES - overhead + delta)
    app = PrefabApp.from_json({"view": {"type": "Text", "props": {"n": 1e-5, "text": text}}})
    assert json_wire_bytes(app.to_json()) == MAX_RESULT_BYTES + delta

    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    with (
        patch.object(generative_module.prefab_generative, "execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
    ):
        mock_exec.return_value = app
        result = await gen_tool.fn(code="print(1)")

    if accepted:
        assert isinstance(result, chart_ui.RenderedApp)
    else:
        assert result.is_error is True
        assert result.structured_content["code"] == "response_too_large"
        assert "result exceeds maximum size" in result.structured_content["error"]
