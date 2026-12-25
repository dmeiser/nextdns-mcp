"""Health, catalog, response, Prefab, and schema validation for container E2E.

SPDX-License-Identifier: MIT

Pure classification and contract checks against the shipped OpenAPI document
and the served ``/health`` route. No MCP session state lives here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from mcp.types import ImageContent, TextContent

from nextdns_mcp.constants import is_write_operation
from nextdns_mcp.payload import has_error_field
from nextdns_mcp.payload import is_prefab_payload as is_prefab_mapping
from nextdns_mcp.server import (
    generative_ui_content_tool_names,
    generative_ui_data_tool_names,
    generative_ui_tool_names,
)
from scripts import ai_e2e_common, validate_schema
from scripts.container_e2e_config import (
    PROJECT_ROOT,
    RATE_LIMIT_STATUS,
    RATE_LIMIT_UPSTREAM_CODE,
)
from scripts.validate_schema import (
    assert_operation_coverage,
    load_openapi_spec,
    validate_tool_response,
)

__all__ = [
    "DENO_SANDBOX_ERROR",
    "GENERATIVE_UI_CONTENT_TOOLS",
    "GENERATIVE_UI_DATA_TOOLS",
    "GENERATIVE_UI_TOOLS",
    "PREFAB_UI_TOOL",
    "PREFAB_VIEW_CODE",
    "READ_ARGUMENT_DEFAULTS",
    "SEARCH_COMPONENTS_QUERY",
    "SEARCH_COMPONENTS_TOOL",
    "SPEC_PATH",
    "UNEXERCISED_WRITE_OPERATIONS",
    "WRITE_CASES",
    "WRITE_TAIL_OPERATIONS",
    "ResponseContent",
    "assert_operation_coverage",
    "check_health_endpoint",
    "content_missing_view",
    "expected_tools",
    "has_chart_content",
    "has_view_payload",
    "is_prefab_payload",
    "is_rate_limited",
    "load_openapi_spec",
    "parse_response_content",
    "prefab_candidates",
    "uncovered_write_operations",
    "validate_against_schema",
    "validate_tool_response",
]

_unwrap_id = ai_e2e_common._unwrap_id
_id_text = ai_e2e_common._id_text
_content_block_text = ai_e2e_common._content_block_text

SPEC_PATH = PROJECT_ROOT / "src" / "nextdns_mcp" / "nextdns-openapi.yaml"

# Key the memo by path so a monkeypatched SPEC_PATH cannot reuse a stale document.
_SPEC_MEMO: tuple[Path, dict[str, Any]] | None = None

READ_ARGUMENT_DEFAULTS: dict[str, Any] = {"from": "-1d", "to": "now", "limit": 10, "type": "countries"}

# The settings write cases walk the categories in the container suite's own
# order; the update operation ids come from the shared settings catalog
# (``ai_e2e_common._SETTINGS_OPS``) and the payloads from SETTINGS_CATEGORIES
# (issue #1009).
_SETTINGS_WRITE_ORDER: tuple[str, ...] = (
    "general",
    "logs",
    "blockpage",
    "performance",
    "privacy",
    "security",
    "parental",
)

UNEXERCISED_WRITE_OPERATIONS: dict[str, str] = {
    "createProfile": "the profile lifecycle is this script's own setup; it provisions the disposable profile over REST",
    "deleteProfile": "the same lifecycle: deleting the profile is the run's teardown, not a case to verify mid-run",
}

WRITE_TAIL_OPERATIONS: tuple[str, ...] = ("addRewrite", "deleteRewrite", "clearLogs")

GENERATIVE_UI_CONTENT_TOOLS = generative_ui_content_tool_names()
GENERATIVE_UI_DATA_TOOLS = generative_ui_data_tool_names()
GENERATIVE_UI_TOOLS = generative_ui_tool_names()
PREFAB_UI_TOOL = GENERATIVE_UI_CONTENT_TOOLS[0]
SEARCH_COMPONENTS_TOOL = GENERATIVE_UI_DATA_TOOLS[0]
SEARCH_COMPONENTS_QUERY = "Card"

# Prefab's sandbox bootstrap failure signature (issue #400): its presence in any
# answer means the image has no runnable Deno, whatever else the answer carried.
DENO_SANDBOX_ERROR = "Deno is required"

PREFAB_VIEW_CODE = 'with Column(gap=4) as view:\n    Text("hello")\napp = PrefabApp(view=view)'


def _assert_health_ok(body: Any, health_url: str) -> tuple[bool, str]:
    """Assert the 200 side of the contract: exactly ``{"status": "ok"}``."""
    if body != {"status": "ok"}:
        return False, f'expected {{"status": "ok"}} from {health_url}, got {body}'
    return True, f'GET {health_url} -> 200 {{"status": "ok"}}'


def _assert_health_failure(body: dict[str, Any], health_url: str) -> tuple[bool, str]:
    """Assert the 503 side: exactly ``{"status": "error"}``.

    The body once carried a failure class and a reason, which turned an
    unauthenticated route into an oracle for whether the configured API key is
    accepted (issue #603). Those fields are now part of the contract by
    absence: a 503 that carries them fails this check, it is not a bonus.
    """
    if body != {"status": "error"}:
        return False, f'expected {{"status": "error"}} from {health_url}, got {body}'
    return True, f'GET {health_url} -> 503 {{"status": "error"}}'


def _leaks_key(body_text: str, api_key: str) -> bool:
    """True when the configured key literally appears in a response body."""
    return bool(api_key) and api_key in body_text


def _health_expect_ok(response: httpx.Response, body: Any, health_url: str) -> tuple[bool, str]:
    """The 200 side: exactly {"status": "ok"}, or a contract violation naming what was seen."""
    if response.status_code != 200:
        return False, f"expected HTTP 200 from {health_url}, got {response.status_code}: {body}"
    return _assert_health_ok(body, health_url)


def _health_expect_unavailable(response: httpx.Response, body: Any, health_url: str) -> tuple[bool, str]:
    """The 503 side: exactly {"status": "error"}, or a contract violation naming what was seen."""
    if response.status_code != 503:
        return False, f"expected HTTP 503 from {health_url}, got {response.status_code}: {body}"
    if not isinstance(body, dict) or body.get("status") != "error":
        return False, f'expected status "error" in the {health_url} 503 body, got {body}'
    return _assert_health_failure(body, health_url)


def _health_verdict(response: httpx.Response, api_key: str, expect_ok: bool, health_url: str) -> tuple[bool, str]:
    """Apply the ``/health`` contract to whatever answer arrived.

    Shared by the readiness ladder and any standalone probe, so both assert the
    same contract and report the same violation.
    """
    if _leaks_key(response.text, api_key):
        return False, f"GET {health_url} leaked the API key in the response body"

    try:
        body = response.json()
    except ValueError:
        return False, f"GET {health_url} returned a non-JSON body (HTTP {response.status_code})"

    if expect_ok:
        return _health_expect_ok(response, body, health_url)
    return _health_expect_unavailable(response, body, health_url)


async def check_health_endpoint(
    health_url: str,
    api_key: str,
    expect_ok: bool,
    timeout: float = 15.0,
    client: httpx.AsyncClient | None = None,
) -> tuple[bool, str]:
    """Validate the served ``/health`` readiness endpoint over real HTTP.

    ``/health`` is a readiness probe, not a liveness constant, so this asserts the
    contract a client actually receives. ``expect_ok`` selects which side to
    assert: ``True`` for a server whose configured credentials work (200 with
    exactly ``{"status": "ok"}``), ``False`` for one whose credentials do not
    (503 with exactly ``{"status": "error"}`` — a body that names the failure
    class or the reason is a contract violation, because this transport is
    unauthenticated). Either way the response body must not contain the API key.

    Awaited, because every caller runs in the event loop: a synchronous request
    here would stall the run that is waiting on it. ``client`` lets the caller
    hand over the connection pool it already opened for the endpoint wait; the
    request still carries its own ``timeout``.

    Args:
        health_url: Absolute URL of the ``/health`` route to GET.
        api_key: The credential the server was configured with; used only to
            assert it never appears in the response.
        expect_ok: True to require 200, False to require 503.
        timeout: Seconds to wait for the HTTP response.
        client: An existing ``httpx.AsyncClient`` to send the probe on.

    Returns:
        A (passed, detail) pair; ``detail`` states what was observed or why the
        contract was not met.
    """
    try:
        if client is None:
            async with httpx.AsyncClient() as own_client:
                response = await own_client.get(health_url, timeout=timeout)
        else:
            response = await client.get(health_url, timeout=timeout)
    except httpx.HTTPError as exc:
        return False, f"GET {health_url} failed: {type(exc).__name__}"

    return _health_verdict(response, api_key, expect_ok, health_url)


def expected_tools(spec: dict[str, Any]) -> list[str]:
    """The catalog a container built from this spec has to advertise.

    Every operation in the document, under its own ``operationId``, except the ones
    withheld because the transport cannot carry them; plus the operations the server
    performs itself, which no endpoint describes. The spec is the source, so a
    container built from a different document fails the preflight instead of quietly
    testing a different surface. The unit test for this script pins the result to the
    server's own ``published_tool_names()``.
    """
    operations = set(validate_schema.spec_operations(spec)) - validate_schema.WITHHELD_OPERATIONS
    return sorted(operations | set(validate_schema.local_tool_names()))


def _settings_write_cases() -> list[tuple[str, dict[str, Any]]]:
    """The settings write cases: the shared catalog's update tool and payload per category."""
    return [
        (
            ai_e2e_common._SETTINGS_OPS[cat][1],
            {"profile_id": "{profile}", **ai_e2e_common.SETTINGS_CATEGORIES[cat]["set"]},
        )
        for cat in _SETTINGS_WRITE_ORDER
    ]


WRITE_CASES: list[tuple[str, dict[str, Any]]] = [
    ("updateProfile", {"profile_id": "{profile}", "name": "Updated E2E Profile {ts}"}),
    *_settings_write_cases(),
    ("addToDenylist", {"profile_id": "{profile}", "id": "e2e-{ts}-deny.example.com"}),
    ("updateDenylistEntry", {"profile_id": "{profile}", "entry_id": "e2e-{ts}-deny.example.com", "active": True}),
    ("removeFromDenylist", {"profile_id": "{profile}", "entry_id": "e2e-{ts}-deny.example.com"}),
    ("addToAllowlist", {"profile_id": "{profile}", "id": "e2e-{ts}-allow.example.com"}),
    ("updateAllowlistEntry", {"profile_id": "{profile}", "entry_id": "e2e-{ts}-allow.example.com", "active": True}),
    ("removeFromAllowlist", {"profile_id": "{profile}", "entry_id": "e2e-{ts}-allow.example.com"}),
    ("addSecurityTLD", {"profile_id": "{profile}", "id": "zip"}),
    ("removeSecurityTLD", {"profile_id": "{profile}", "entry_id": "zip"}),
    ("addPrivacyNative", {"profile_id": "{profile}", "id": "apple"}),
    ("removePrivacyNative", {"profile_id": "{profile}", "entry_id": "apple"}),
    ("addToParentalControlCategories", {"profile_id": "{profile}", "id": "gambling"}),
    ("updateParentalControlCategoryEntry", {"profile_id": "{profile}", "id": "gambling", "active": True}),
    ("removeFromParentalControlCategories", {"profile_id": "{profile}", "id": "gambling"}),
    ("addToParentalControlServices", {"profile_id": "{profile}", "id": "tiktok"}),
    ("updateParentalControlServiceEntry", {"profile_id": "{profile}", "id": "tiktok", "active": True}),
    ("removeFromParentalControlServices", {"profile_id": "{profile}", "id": "tiktok"}),
    ("addPrivacyBlocklist", {"profile_id": "{profile}", "id": "nextdns-recommended"}),
    ("removePrivacyBlocklist", {"profile_id": "{profile}", "entry_id": "nextdns-recommended"}),
    ("replaceDenylist", {"profile_id": "{profile}", "body": [{"id": "e2e-{ts}-replace.example.com"}]}),
    ("replaceDenylist", {"profile_id": "{profile}", "body": []}),
    ("replaceAllowlist", {"profile_id": "{profile}", "body": [{"id": "e2e-{ts}-replace-allow.example.com"}]}),
    ("replaceAllowlist", {"profile_id": "{profile}", "body": []}),
    ("replaceSecurityTLDs", {"profile_id": "{profile}", "body": [{"id": "zip"}]}),
    ("replaceSecurityTLDs", {"profile_id": "{profile}", "body": []}),
    ("replacePrivacyNatives", {"profile_id": "{profile}", "body": [{"id": "apple"}]}),
    ("replacePrivacyNatives", {"profile_id": "{profile}", "body": []}),
    ("replacePrivacyBlocklists", {"profile_id": "{profile}", "body": [{"id": "nextdns-recommended"}]}),
    ("replacePrivacyBlocklists", {"profile_id": "{profile}", "body": []}),
    ("replaceParentalControlCategories", {"profile_id": "{profile}", "body": [{"id": "gambling"}]}),
    ("replaceParentalControlCategories", {"profile_id": "{profile}", "body": []}),
    ("replaceParentalControlServices", {"profile_id": "{profile}", "body": [{"id": "tiktok"}]}),
    ("replaceParentalControlServices", {"profile_id": "{profile}", "body": []}),
]


def _write_operation_id(method: str, op: Any) -> str | None:
    """The operationId when (method, op) is a published write operation; None otherwise."""
    if not isinstance(op, dict) or not is_write_operation(method):
        return None
    op_id = op.get("operationId")
    return str(op_id) if op_id else None


def _spec_write_operations(spec: dict[str, Any]) -> set[str]:
    """operationIds of every state-changing operation in a parsed document."""
    found: set[str] = set()
    for method, op in validate_schema._iter_spec_operations(spec):
        if op_id := _write_operation_id(method, op):
            found.add(op_id)
    return found


def _load_spec_once(path: Path) -> dict[str, Any]:
    """Parse the OpenAPI document once per path (see ``_SPEC_MEMO``)."""
    global _SPEC_MEMO
    if _SPEC_MEMO is not None and _SPEC_MEMO[0] == path:
        return _SPEC_MEMO[1]
    spec = load_openapi_spec(str(path))
    _SPEC_MEMO = (path, spec)
    return spec


def uncovered_write_operations() -> list[str]:
    """Published write operations neither exercised nor excluded - the ARCH-3 gate."""
    exercised = {tool for tool, _ in WRITE_CASES} | set(WRITE_TAIL_OPERATIONS)
    return sorted(_spec_write_operations(_load_spec_once(SPEC_PATH)) - exercised - set(UNEXERCISED_WRITE_OPERATIONS))


def _parse_json_text(text: str) -> Any:
    """The decoded JSON payload, the raw text when it is not JSON, None when empty."""
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _is_text_content(block: Any) -> bool:
    """The container's SDK-object boundary: a TextContent, or a block whose type says text.

    Dict-shaped blocks are not admitted — a live tool result's blocks are SDK
    objects, and the field of an admitted block is read by the shared
    implementation rather than by a second copy here.
    """
    return isinstance(block, TextContent) or bool(getattr(block, "type", "") == "text")


@dataclass(frozen=True)
class ResponseContent:
    """A tool result read once: its text block, whether an image came with it, and the decoded JSON."""

    text: str = ""
    has_image: bool = False
    parsed: Any = None


def parse_response_content(result: Any) -> ResponseContent:
    """Split a tool result into its text, image presence, and decoded payload — once per result.

    The retry probe, the failure classifier, and the success recorder all
    consume the returned record rather than decoding the text block again.
    """
    response_text = ""
    has_image = False

    for content_block in getattr(result, "content", []):
        if isinstance(content_block, ImageContent) or getattr(content_block, "type", "") == "image":
            has_image = True
            continue
        if _is_text_content(content_block):
            response_text = _content_block_text(content_block)

    return ResponseContent(text=response_text, has_image=has_image, parsed=_parse_json_text(response_text))


def payload_error(parsed_json: Any) -> str | None:
    """Return the error message carried by a JSON payload, or None when there is none."""
    if has_error_field(parsed_json):
        return str(parsed_json["error"])
    return None


def prefab_candidates(result: Any, content: ResponseContent | None = None) -> list[Any]:
    """Gather the structured payloads that may carry a Prefab document."""
    candidates = [
        getattr(result, "structured_content", None),
        getattr(result, "structuredContent", None),
    ]
    parsed = content.parsed if content is not None else None
    if isinstance(parsed, (dict, list)):
        candidates.append(parsed)
    return candidates


def is_prefab_payload(result: Any, content: ResponseContent | None = None) -> bool:
    """True when the result carries a Prefab UI document.

    The document may arrive as ``structured_content`` on the result or as a
    JSON body in the text content, so both are checked.
    """
    return any(is_prefab_mapping(c) for c in prefab_candidates(result, content))


def has_view_payload(candidates: list[Any]) -> bool:
    """True when any candidate carries a Prefab document with a top-level view."""
    return any(is_prefab_mapping(candidate) and "view" in candidate for candidate in candidates)


def has_chart_content(result: Any, content: ResponseContent, tool_name: str = "") -> bool:
    """True when the response carries an image block, structured Prefab UI, or chart/dashboard summary."""
    if content.has_image:
        return True
    if tool_name == PREFAB_UI_TOOL:
        return is_prefab_payload(result, content)
    return has_view_payload(prefab_candidates(result, content))


def content_missing_view(tool_name: str, is_error: bool, result: Any, content: ResponseContent) -> bool:
    """True when an interactive visual tool succeeded without returning Prefab UI view or summary."""
    if tool_name not in validate_schema.CONTENT_TOOLS or is_error:
        return False
    return not has_chart_content(result, content, tool_name)


def _sandbox_reports_missing_deno(content: ResponseContent) -> bool:
    """True when the answer carries Prefab's sandbox bootstrap failure.

    The message arrives as plain text or inside an error payload, so both forms
    are read. It is the one failure this check exists to catch: an image whose
    Deno runtime is missing, unpinned, off PATH, or built for the wrong libc.
    """
    return DENO_SANDBOX_ERROR in content.text or DENO_SANDBOX_ERROR in json.dumps(content.parsed or {})


def _generative_ui_failure(result: Any, content: ResponseContent) -> str:
    """Why a generate_prefab_ui answer is not an executed Prefab UI document; '' when it is.

    A container without a runnable Deno answers with the sandbox RuntimeError
    instead of a ``$prefab`` document, which is the regression this check exists
    for; it is named explicitly so the CI log says so rather than "no payload".
    """
    if _sandbox_reports_missing_deno(content):
        return f"container sandbox reported {DENO_SANDBOX_ERROR!r}: the image has no runnable Deno"
    if getattr(result, "is_error", False):
        return f"{PREFAB_UI_TOOL} returned an error result"
    if not is_prefab_payload(result, content):
        return f"{PREFAB_UI_TOOL} returned no $prefab payload"
    return ""


def _view_rule_failure(tool_name: str, is_error: bool, result: Any, content: ResponseContent) -> str:
    """How a visual tool's answer fell short; '' when it carries its expected content.

    ``generate_prefab_ui`` is judged by its own rule rather than the generic
    missing-view one, so an image with an unusable Deno is reported as the image
    regression it is instead of as unexplained missing content. Non-Prefab
    visual tools fail when they succeed without returning their chart content.
    """
    if tool_name == PREFAB_UI_TOOL:
        return _generative_ui_failure(result, content)
    if is_error:
        return ""
    if content_missing_view(tool_name, False, result, content):
        return f"{tool_name} did not return interactive Prefab UI content"
    return ""


def _missing_generative_ui_tools(served: set[str]) -> list[str]:
    """Generative-UI tools absent from a container started with NEXTDNS_GENERATIVE_UI=on."""
    return sorted(set(GENERATIVE_UI_TOOLS) - served)


def _structured_payload(result: Any) -> Any:
    """The structured content a tool result carries, under either SDK attribute name.

    The MCP SDK renamed ``structuredContent`` to ``structured_content``, and a
    container can be built on either side of that rename, so both are read here —
    the same dual read ``prefab_candidates`` makes.
    """
    payload = getattr(result, "structured_content", None)
    if payload is not None:
        return payload
    return getattr(result, "structuredContent", None)


def _search_components_failure(result: Any) -> str:
    """Why a search_prefab_components answer fell short; '' when a structured payload arrived.

    The tool is judged on the payload the schema pin describes: FastMCP wraps its
    markdown answer as ``{"result": <markdown>}`` (``x-fastmcp-wrap-result``), so an
    error result or a missing structured payload is a container regression. Whether
    the payload matches the pin is the runner's schema validation.
    """
    if getattr(result, "is_error", False):
        return f"{SEARCH_COMPONENTS_TOOL} returned an error result"
    if _structured_payload(result) is None:
        return f"{SEARCH_COMPONENTS_TOOL} returned no structured payload"
    return ""


def _input_schema(tool: Any) -> dict[str, Any]:
    """A served tool's published input schema, under whichever name the SDK calls it.

    The MCP SDK renamed ``inputSchema`` to ``input_schema``, and a container can be
    built on either side of that rename. Reading one name alone fails with an
    AttributeError that looks like a server fault rather than a version skew, so both
    are read here.
    """
    schema = getattr(tool, "input_schema", None)
    if isinstance(schema, dict):
        return schema
    fallback = getattr(tool, "inputSchema", None)
    return fallback if isinstance(fallback, dict) else {}


def _skips_schema_validation(spec: dict[str, Any], parsed_json: Any) -> bool:
    """Nothing to validate: no spec loaded, no payload, or an empty-success answer."""
    return not spec or parsed_json is None or bool(parsed_json == {"success": True})


def validate_against_schema(spec: dict[str, Any], tool_name: str, parsed_json: Any) -> tuple[str, str]:
    """Validate a parsed payload against the OpenAPI spec.

    Returns a (status, error) pair, where status is SKIPPED when no spec is
    loaded or the payload is not schema-validated.
    """
    if _skips_schema_validation(spec, parsed_json):
        return "SKIPPED", ""
    status, err_lines = validate_tool_response(tool_name, parsed_json, spec)
    if status == "INVALID":
        return "INVALID", "; ".join(err_lines)
    return status, ""


def _catalog_drift(served: set[str], expected: list[str]) -> list[str]:
    """Error lines for tools the container failed to serve, and tools it should not.

    ``expected`` is the catalog derived from the document this run loaded, not
    an import-time snapshot: a caller pointing the run at another document
    (a test fixture, a checked-out release) must compare against that one.
    """
    missing = sorted(set(expected) - served)
    extra = sorted(served - set(expected))
    drift = [f"Missing expected tools: {missing}"] if missing else []
    drift += [f"Tools the shipped spec does not describe: {extra}"] if extra else []
    return drift


def _first_profile_id(result: Any) -> str:
    """The id of the first profile in a listProfiles answer, '' when there is none."""
    if not isinstance(result, dict) or not result.get("data"):
        return ""
    return _id_text(result["data"][0].get("id"))


def _document_reads(operations: dict[str, str]) -> list[str]:
    """The GET operations the document describes that the container must publish."""
    return sorted(
        name
        for name, method in operations.items()
        if method == "get" and name not in validate_schema.WITHHELD_OPERATIONS
    )


def is_rate_limited(payload: Any) -> bool:
    """True when a tool payload reports an upstream 429 rather than a real failure.

    The server reports over-quota as a normal result whose payload carries
    ``status_code: 429`` (and usually ``upstream_code: "rateLimit"``), not
    as an exception - which is why the exception retry alone let the first
    429 fail the whole run. This is the same condition, read from the
    payload.
    """
    if not isinstance(payload, dict):
        return False
    return bool(payload.get("status_code") == RATE_LIMIT_STATUS) or bool(
        payload.get("upstream_code") == RATE_LIMIT_UPSTREAM_CODE
    )
