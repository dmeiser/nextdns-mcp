"""Regression tests for sanitizing untrusted strings in generate_prefab_ui data (WORK-628 / #1243)."""

import json
from typing import Any

import pytest

from nextdns_mcp.constants import sanitize_template_text
from nextdns_mcp.generative_validation import GENERATE_DOC, MAX_DATA_BYTES, WirePayload, validated_payload


def test_sanitize_template_text_strips_controls_bidi_and_splits_brace_runs() -> None:
    raw = "bad\x00\r\n\x1b\u202e\u200b\u2028\ufeff\U000e0001{{ secret }} {{{x}}}"
    assert sanitize_template_text(raw) == "bad{ { secret } } { { {x} } }"


def test_sanitize_template_text_does_not_truncate_long_values() -> None:
    long_value = "a" * 500
    assert sanitize_template_text(long_value) == long_value


def test_validated_payload_sanitizes_dict_values_keys_and_nested_containers() -> None:
    raw: dict[Any, Any] = {
        "qname": "{{ state.token }}",
        "{{ key }}": "val\u202e\x07",
        "rows": [{"name": "{{{ $event | json }}}"}, ("ok\n", 42, 3.5, True, None)],
        "nested": {"inner": {"deep": "{{ item }}"}},
        1: "int-key\u200b",
    }
    snapshot = repr(raw)

    guarded = validated_payload("print(1)", raw)

    assert isinstance(guarded, WirePayload)
    # Caller's dict and nested containers must never be mutated in place.
    assert repr(raw) == snapshot
    expected = {
        "qname": "{ { state.token } }",
        "{ { key } }": "val",
        "rows": [{"name": "{ { { $event | json } } }"}, ("ok", 42, 3.5, True, None)],
        "nested": {"inner": {"deep": "{ { item } }"}},
        1: "int-key",
    }
    assert guarded == expected
    assert json.loads(guarded.json_text) == {
        "qname": "{ { state.token } }",
        "{ { key } }": "val",
        "rows": [{"name": "{ { { $event | json } } }"}, ["ok", 42, 3.5, True, None]],
        "nested": {"inner": {"deep": "{ { item } }"}},
        "1": "int-key",
    }


def test_validated_payload_sanitizes_json_string_data() -> None:
    raw = json.dumps({"qname": "{{ state.secret }}\u202e\n", "long": "x" * 300})
    guarded = validated_payload("print(1)", raw)

    assert isinstance(guarded, WirePayload)
    assert guarded["qname"] == "{ { state.secret } }"
    assert guarded["long"] == "x" * 300
    assert json.loads(guarded.json_text) == guarded


def test_validated_payload_enforces_max_data_bytes_after_brace_splitting() -> None:
    # Each "{" doubles in serialized size when split ("{{" -> "{ {"), so a raw
    # payload under MAX_DATA_BYTES can exceed the cap after sanitization.
    overhead = len(json.dumps({"k": ""}))
    # Fill with pairs of "{{" so raw fits under MAX_DATA_BYTES by a few bytes.
    pair_count = (MAX_DATA_BYTES - overhead) // 2 - 2
    raw = {"k": "{" * (pair_count * 2)}
    assert len(json.dumps(raw).encode("utf-8")) < MAX_DATA_BYTES

    with pytest.raises(ValueError, match="data exceeds maximum size"):
        validated_payload("print(1)", raw)


def test_validated_payload_does_not_alter_code_template_expressions() -> None:
    code = 'with PrefabApp(state={"x": 1}) as app:\n    Text("{{ x }}")\n'
    guarded = validated_payload(code, {"label": "{{ attack }}"})
    assert isinstance(guarded, WirePayload)
    assert guarded == {"label": "{ { attack } }"}


def test_generate_doc_warns_against_untrusted_strings_in_markdown_and_mermaid() -> None:
    assert "Markdown" in GENERATE_DOC
    assert "Mermaid" in GENERATE_DOC
    assert "untrusted" in GENERATE_DOC.lower()
    # The warning must also survive tool-search truncation to the first 1400
    # chars: it sits in the `data` bullet near the top of the doc.
    head = GENERATE_DOC[:1400]
    assert "untrusted" in head.lower()
    assert "Markdown" in head and "Mermaid" in head


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Two keys sanitize to the same key, both holding tuples: last write wins.
        ({"a\x00": (1,), "a": (2,)}, {"a": (2,)}),
        ({"a": (2,), "a\x00": (1,)}, {"a": (1,)}),
        # Tuple first, plain value colliding after it: the plain value must not
        # be resurrected into a tuple by bottom-up restoration.
        ({"a\x00": (1,), "a": "plain"}, {"a": "plain"}),
        # Plain value first, tuple colliding after it: the tuple must survive.
        ({"a": "plain", "a\x00": (1,)}, {"a": (1,)}),
        # Nested tuple inside a colliding key is still restored.
        ({"a\x00": (1,), "a": ([("x\n",)],)}, {"a": ([("x",)],)}),
    ],
)
def test_validated_payload_sanitized_key_collisions_keep_last_write(
    raw: dict[Any, Any], expected: dict[Any, Any]
) -> None:
    guarded = validated_payload("print(1)", raw)
    assert guarded == expected
