"""Shared, pure (network-free) helpers for the NextDNS MCP E2E harness.

SPDX-License-Identifier: MIT

This module holds the deterministic building blocks used by the E2E harness
(``ai_e2e_harness.py``) and its unit tests:

* the result model (``CheckResult`` / ``Report``) and result classification
  (``check_from_call`` and the ``_is_*`` / ``_*_reason`` detectors);
* the constant tables describing the server surface (the 7 settings
  categories, the 7 list types, the analytics/plot metrics, the run sections);
* the MCP content-block readers both runners use to pull text out of a tool
  result (``_content_blocks`` / ``_content_block_text`` / ``_content_texts``);
* the REST read-back helpers the *measuring* half uses to independently verify
  server state via the raw NextDNS REST API (never via the MCP tool response).

Nothing in this module opens a network connection, builds the MCP server, or
starts a subprocess. The package modules it imports from the server are
``nextdns_mcp.config``, for the shared API-base resolver,
``nextdns_mcp.apps.metrics``, the typed literal the plot tool validates its
metric against, and - since issue #804 - ``nextdns_mcp.payload``, the shared
error-field predicates, and ``nextdns_mcp.private_fs``, the fail-closed
private-file open - dependency-free helpers that would otherwise be copies of
something the server already owns. The harness entry point puts the
repository root on ``sys.path`` so it is importable as
``scripts.ai_e2e_common`` everywhere else.
"""

from __future__ import annotations

import os
import random
import string
import time
from dataclasses import dataclass, field
from typing import Any, get_args

from nextdns_mcp.apps.metrics import PlotMetric
from nextdns_mcp.config import get_api_base as get_api_base
from nextdns_mcp.payload import error_field_text
from nextdns_mcp.private_fs import open_private_file


def api_base() -> str:
    """The NextDNS API base, read when it is used rather than when it is imported.

    The harness loads its ``.env`` (or ``--env-file``) *after* importing this
    module, so a snapshot taken here at import time would keep ``NEXTDNS_API_BASE``
    out of both the MCP server's environment and the measuring client — the two
    halves would then talk to different hosts and every contract check would come
    back looking like a server fault rather than an env fault. Resolving through
    the server's own getter keeps the harness and the server on one rule for the
    default, trailing slashes and the https-only check.

    Raises:
        ValueError: If the configured base is not ``https://``. This function is
            the choke point every path that sends ``X-Api-Key`` passes through
            (the profile-protection probe, the measuring client, the MCP server's
            env default), so refusing here keeps the key off a plaintext wire:
            an ``http`` base fails before any request is constructed.
    """
    return get_api_base()


SECTIONS: dict[str, str] = {
    "profiles": "profile create/list/get/update/delete",
    "settings": "7 settings categories (read + update + REST verify)",
    "lists": "7 list types (get/replace/add/update/remove + REST verify)",
    "rewrites": "3 rewrite record types (add/delete + REST verify)",
    "analytics": "aggregate + series for every analytics metric",
    "doh": "dohLookup DNS resolution via the test profile",
    "logs": "get / download / clear query logs",
    "plots": "9 plot-analytics metrics (interactive chart)",
    "dashboard": "NextDNS overview dashboard & specialized analytics widgets (interactive Prefab UI)",
}

SETTINGS_CATEGORIES: dict[str, dict[str, Any]] = {
    "general": {
        "path": "/settings",
        "set": {"web3": True},
        "assert": {"web3": True},
        "restore": {"web3": False},
        "assert_restore": {"web3": False},
    },
    "privacy": {
        "path": "/privacy",
        "set": {"disguisedTrackers": True, "allowAffiliate": False},
        "assert": {"disguisedTrackers": True, "allowAffiliate": False},
        "restore": {"disguisedTrackers": False},
        "assert_restore": {"disguisedTrackers": False},
    },
    "security": {
        "path": "/security",
        # ``cryptojacking`` rather than ``googleSafeBrowsing``: live NextDNS API
        # diagnostics show PATCH /profiles/{pid}/security returns 204 while
        # silently leaving ``googleSafeBrowsing`` as False on new profiles,
        # whereas ``cryptojacking`` toggles False -> True -> False cleanly.
        "set": {"threatIntelligenceFeeds": True, "cryptojacking": True},
        "assert": {"threatIntelligenceFeeds": True, "cryptojacking": True},
        "restore": {"threatIntelligenceFeeds": False, "cryptojacking": False},
        "assert_restore": {"threatIntelligenceFeeds": False, "cryptojacking": False},
    },
    "parental": {
        "path": "/parentalControl",
        "set": {"safeSearch": True, "youtubeRestrictedMode": True},
        "assert": {"safeSearch": True, "youtubeRestrictedMode": True},
        "restore": {"safeSearch": False, "youtubeRestrictedMode": False},
        "assert_restore": {"safeSearch": False, "youtubeRestrictedMode": False},
    },
    "performance": {
        "path": "/settings/performance",
        "set": {"ecs": True, "cacheBoost": True},
        "assert": {"ecs": True, "cacheBoost": True},
        "restore": {"ecs": False, "cacheBoost": False},
        "assert_restore": {"ecs": False, "cacheBoost": False},
    },
    "logs": {
        "path": "/settings/logs",
        "set": {"enabled": True, "retention": 604800},
        "assert": {"enabled": True},
        "restore": {"enabled": False},
        "assert_restore": {"enabled": False},
    },
    "blockpage": {
        "path": "/settings/blockPage",
        "set": {"enabled": False},
        "assert": {"enabled": False},
        "restore": {"enabled": True},  # restore the default (block page on)
        "assert_restore": {"enabled": True},
    },
}

# The read/update tool pair for each settings category, keyed exactly like
# ``SETTINGS_CATEGORIES`` above. The checklist builder pairs a category's
# payload with these tool names, and the container runner exercises the write
# half of the same pair, so the operation ids live here once (issue #1009).
_SETTINGS_OPS: dict[str, tuple[str, str]] = {
    "general": ("getSettings", "updateSettings"),
    "logs": ("getLogsSettings", "updateLogsSettings"),
    "blockpage": ("getBlockPageSettings", "updateBlockPageSettings"),
    "performance": ("getPerformanceSettings", "updatePerformanceSettings"),
    "security": ("getSecuritySettings", "updateSecuritySettings"),
    "privacy": ("getPrivacySettings", "updatePrivacySettings"),
    "parental": ("getParentalControlSettings", "updateParentalControlSettings"),
}

# Analytics metrics and the tool that answers each one, in one table: the
# metric keys are the analytics list itself (mirrors queryAnalytics' literal)
# and the values are the published tools, so the checklist and the metric
# inventory cannot drift from each other.
_ANALYTICS_TOOLS: dict[str, str] = {
    "status": "getAnalyticsStatus",
    "domains": "getAnalyticsDomains",
    "queryTypes": "getAnalyticsQueryTypes",
    "reasons": "getAnalyticsReasons",
    "ips": "getAnalyticsIPs",
    "dnssec": "getAnalyticsDNSSEC",
    "encryption": "getAnalyticsEncryption",
    "ipVersions": "getAnalyticsIPVersions",
    "protocols": "getAnalyticsProtocols",
    "devices": "getAnalyticsDevices",
    "destinations": "getAnalyticsDestinations",
}

AGGREGATE_METRICS = list(_ANALYTICS_TOOLS)
SERIES_METRICS = [metric for metric in AGGREGATE_METRICS if metric != "domains"]  # no series for domains
# The nine chartable metrics, read from the server's own typed literal — the very
# set ``plotAnalytics`` validates its argument against — so the checklist cannot
# drift from the surface it exercises. ``get_args`` keeps the literal's declaration
# order, which is what pins the step numbering a targeted ``--steps`` selection
# refers to; iterating the frozenset beside it would reshuffle the checklist
# between runs.
PLOT_METRICS: list[str] = list(get_args(PlotMetric))

_LIST_SPECS: list[dict[str, Any]] = [
    {"name": "allowlist", "path": "/allowlist", "updatable": True},
    {"name": "denylist", "path": "/denylist", "updatable": True},
    {"name": "privacy_blocklists", "path": "/privacy/blocklists", "updatable": False, "restore": "nextdns-recommended"},
    {"name": "privacy_natives", "path": "/privacy/natives", "updatable": False},
    {"name": "security_tlds", "path": "/security/tlds", "updatable": False},
    {"name": "parental_categories", "path": "/parentalControl/categories", "updatable": True},
    {"name": "parental_services", "path": "/parentalControl/services", "updatable": True},
]

# The published tool for each list operation, keyed by the list-type names of
# ``_LIST_SPECS``. Closed-enums carry no add/update row because the API has no
# such operation for them (see ``_list_added``).
_LIST_TOOLS: dict[str, dict[str, str]] = {
    "allowlist": {
        "get": "getAllowlist",
        "replace": "replaceAllowlist",
        "add": "addToAllowlist",
        "update": "updateAllowlistEntry",
        "remove": "removeFromAllowlist",
    },
    "denylist": {
        "get": "getDenylist",
        "replace": "replaceDenylist",
        "add": "addToDenylist",
        "update": "updateDenylistEntry",
        "remove": "removeFromDenylist",
    },
    "privacy_blocklists": {
        "get": "getPrivacyBlocklists",
        "replace": "replacePrivacyBlocklists",
        "remove": "removePrivacyBlocklist",
    },
    "privacy_natives": {
        "get": "getPrivacyNatives",
        "replace": "replacePrivacyNatives",
        "remove": "removePrivacyNative",
    },
    "security_tlds": {
        "get": "getSecurityTLDs",
        "replace": "replaceSecurityTLDs",
        "remove": "removeSecurityTLD",
    },
    "parental_categories": {
        "get": "getParentalControlCategories",
        "replace": "replaceParentalControlCategories",
        "update": "updateParentalControlCategoryEntry",
        "remove": "removeFromParentalControlCategories",
    },
    "parental_services": {
        "get": "getParentalControlServices",
        "replace": "replaceParentalControlServices",
        "update": "updateParentalControlServiceEntry",
        "remove": "removeFromParentalControlServices",
    },
}


LIST_ENTRIES: dict[str, str] = {
    "allowlist": "ai-e2e-allow-{tag}.example.com",
    "denylist": "ai-e2e-deny-{tag}.example.com",
    "privacy_blocklists": "nextdns-recommended",
    "privacy_natives": "alexa",
    "security_tlds": "zip",
    "parental_categories": "gambling",
    "parental_services": "tiktok",
}


def _random_tag(n: int = 6) -> str:
    """Return a short random alphanumeric tag for unique resource names."""
    return "e2eh" + "".join(random.choices(string.ascii_lowercase + string.digits, k=n))


_RUN_SUFFIX = f"{random.randrange(0x100000000):08x}"


def _resolve_profile_name(template: str | None = None) -> str:
    """Resolve a profile-name template into a concrete name.

    Supports the ``{date}`` placeholder (``YYYYMMDD``), ``{timestamp}``
    (``YYYYMMDDHHMMSS``) and ``{run}`` (a per-process random suffix). The
    default carries ``{run}`` on purpose: the harness may only delete what
    this run proved it created, and a name unique to the run is what turns
    "found by this exact name" into such proof. An operator who pins the
    name via ``NEXTDNS_E2E_PROFILE_NAME`` reclaims the name - and with it
    the responsibility for what shares it.
    """
    if template is None:
        template = os.environ.get("NEXTDNS_E2E_PROFILE_NAME", "TEST_PROFILE_{date}_{run}")
    return template.format(
        date=time.strftime("%Y%m%d"),
        timestamp=time.strftime("%Y%m%d%H%M%S"),
        run=_RUN_SUFFIX,
    )


def make_profile_name(template: str | None = None) -> str:
    """The test profile name: date-scoped and run-scoped (overridable)."""
    return _resolve_profile_name(template)


def write_private_text(path: Any, text: str) -> None:
    """Write a harness artifact 0600, or refuse: reports and configs quote account data.

    The run report names profile ids, entry names and call arguments; the
    generated MCP config carries the server env. Both must not be readable
    by other users of the CI machine the way a umask-default 0644 would be.
    Fail closed: the tightening ``fchmod`` covers a pre-existing permissive
    file; if it fails, nothing is written and the error propagates - an
    artifact that cannot be made private is an artifact not written.
    """
    with open_private_file(path, "w") as fh:
        fh.write(text)


# The one status -> tag map both renderers use: the live per-step feedback
# line and the text report print the same three-letter tags (issue #1009).
STATUS_TAG: dict[str, str] = {"passed": "PASS", "skipped": "SKIP", "failed": "FAIL"}


def _join_selection(steps: str, span: str) -> str:
    """One selection string from the ``--steps`` entries and a ``start-end`` range."""
    return ",".join(part for part in (steps, span) if part)


# A selection longer than this is named by its endpoints instead of its ids.
_SELECTION_INLINE_MAX = 12


def _selection_ids_text(chosen: list[tuple[int, Any]]) -> str:
    """How a targeted selection is named on a progress line: ids, or first .. last."""
    if len(chosen) <= _SELECTION_INLINE_MAX:
        return ", ".join(str(step.id) for _, step in chosen)
    return f"{chosen[0][1].id} .. {chosen[-1][1].id}"


@dataclass
class CheckResult:
    """Outcome of a single harness check."""

    id: str
    section: str
    description: str
    status: str
    mcp_tool: str | None = None
    mcp_request: dict[str, Any] | None = None
    mcp_response: Any = None
    rest_verification: Any = None
    reason: str = ""
    error: str = ""
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "section": self.section,
            "description": self.description,
            "status": self.status,
            "mcp_tool": self.mcp_tool,
            "mcp_request": self.mcp_request,
            "mcp_response": self.mcp_response,
            "rest_verification": self.rest_verification,
            "reason": self.reason,
            "error": self.error,
            "duration_ms": self.duration_ms,
        }


@dataclass
class Report:
    started_at: float = 0.0
    finished_at: float = 0.0
    api_key_present: bool = False
    profile_id: str | None = None
    profile_name: str | None = None
    setup: str = ""
    cleanup: str = ""
    skipped_sections: list[str] = field(default_factory=list)
    # Events that say the run did not measure what it claims to: a test profile
    # deleted by something outside the run, a provider outage that ended it.
    # Printed by --summarize so a contaminated number cannot be read as a score.
    notes: list[str] = field(default_factory=list)
    results: list[CheckResult] = field(default_factory=list)
    actor_kind: str = ""
    actor_command: list[str] = field(default_factory=list)
    actor_tool_calls: int = 0
    actor_tools_used: list[str] = field(default_factory=list)
    actor_final_text: str = ""
    actor_stderr: str = ""
    actor_raw_lines: list[str] = field(default_factory=list)
    actor_duration_ms: int = 0

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.status == "passed")

    @property
    def skipped(self) -> int:
        return sum(1 for r in self.results if r.status == "skipped")

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if r.status == "failed")

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def verdict(self) -> str:
        return "FAIL" if self.failed else "PASS"

    def summary(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "total": self.total,
            "passed": self.passed,
            "skipped": self.skipped,
            "failed": self.failed,
            "profile_id": self.profile_id,
            "profile_name": self.profile_name,
            "setup": self.setup,
            "cleanup": self.cleanup,
            "skipped_sections": self.skipped_sections,
            "notes": self.notes,
            "actor_kind": self.actor_kind,
            "actor_tool_calls": self.actor_tool_calls,
            "actor_tools_used": self.actor_tools_used,
            "actor_duration_ms": self.actor_duration_ms,
            "duration_ms": int((self.finished_at - self.started_at) * 1000),
        }


def _tool_error_verdict(mcp_response: Any) -> tuple[str, str, str] | None:
    tool_error = _extract_tool_error(mcp_response)
    if tool_error is None:
        return None
    return "failed", "", f"MCP tool error: {tool_error}"


def _unsupported_verdict(mcp_response: Any) -> tuple[str, str, str] | None:
    if not _is_not_supported(mcp_response):
        return None
    return "skipped", f"unsupported by the server: {_not_supported_reason(mcp_response)}", ""


def _skip_verdict(mcp_response: Any) -> tuple[str, str, str] | None:
    if not _is_skip(mcp_response):
        return None
    return "skipped", _skip_reason(mcp_response), ""


def _error_body_verdict(mcp_response: Any) -> tuple[str, str, str] | None:
    if not _is_error_body(mcp_response):
        return None
    return "failed", "", f"MCP returned error body: {_error_body_text(mcp_response)}"


def _raised_error_verdict(mcp_response: Any) -> tuple[str, str, str] | None:
    if not _is_raised_error(mcp_response):
        return None
    return "failed", "", f"MCP tool raised an error: {_raised_error_text(mcp_response)}"


# Ordered: the first verdict a response matches is the one the step gets.
_RESPONSE_VERDICTS = (
    _tool_error_verdict,
    _unsupported_verdict,
    _skip_verdict,
    _error_body_verdict,
    _raised_error_verdict,
)


def _verdict_from_response(mcp_response: Any) -> tuple[str, str, str]:
    """The (status, reason, error) a captured tool result earns, in order of strength."""
    for verdict in _RESPONSE_VERDICTS:
        result = verdict(mcp_response)
        if result is not None:
            return result
    return "passed", "", ""


def check_from_call(
    cid: str,
    section: str,
    description: str,
    *,
    mcp_tool: str | None = None,
    mcp_request: dict[str, Any] | None = None,
    mcp_response: Any = None,
    rest_verification: Any = None,
    duration_ms: int = 0,
) -> CheckResult:
    """Build a passing/skipped/failed CheckResult from a captured tool result.

    * a captured tool exception (``_tool_error``)        -> failed
    * a server-reported ``unsupported`` signal           -> skipped
    * an explicit ``skip_reason`` / ``skipped`` payload  -> skipped
    * a ``{"error": ...}`` structured body               -> failed
    * a raised tool error (``is_error`` True)            -> failed
    * otherwise                                          -> passed
    """
    status, reason, error = _verdict_from_response(mcp_response)
    return CheckResult(
        id=cid,
        section=section,
        description=description,
        status=status,
        mcp_tool=mcp_tool,
        mcp_request=mcp_request,
        mcp_response=mcp_response,
        rest_verification=rest_verification,
        reason=reason,
        error=error,
        duration_ms=duration_ms,
    )


def _extract_tool_error(res: Any) -> str | None:
    """Return the error text if a captured call raised (stored by the caller)."""
    if isinstance(res, dict):
        te = res.get("_tool_error")
        if te:
            return f"{res.get('_tool_error_type', 'Exception')}: {te}"
    return None


def _structured(res: Any) -> Any:
    """Pull the structured payload out of a captured tool result."""
    if isinstance(res, dict):
        return res.get("structured")
    return None


def _is_error_body(res: Any) -> bool:
    s = _structured(res)
    return error_field_text(s) is not None


def _error_body_text(res: Any) -> str:
    s = _structured(res)
    return str(s.get("error")) if isinstance(s, dict) else str(s)


def _is_skip(res: Any) -> bool:
    s = _structured(res)
    if isinstance(s, dict) and s.get("skip_reason"):
        return True
    return isinstance(s, dict) and s.get("skipped") is True


_UNSUPPORTED_DETAIL_KEYS = ("detail", "detailMessage", "error")


def _structured_unsupported(res: Any) -> bool:
    s = _structured(res)
    if not isinstance(s, dict):
        return False
    if s.get("unsupported") is True:
        return True
    return any(isinstance(s.get(key), str) and s[key].startswith("unsupported") for key in _UNSUPPORTED_DETAIL_KEYS)


def _payload_unsupported(res: Any) -> bool:
    if not isinstance(res, dict) or not res.get("is_error"):
        return False
    text: str = res.get("text", "")
    return isinstance(text, str) and text.lower().startswith("unsupported")


def _is_not_supported(res: Any) -> bool:
    """The server explicitly reports the operation is not supported / not enabled."""
    return _structured_unsupported(res) or _payload_unsupported(res)


def _structured_skip_reason(s: dict[str, Any], res: Any) -> str:
    if s.get("skip_reason"):
        return str(s["skip_reason"])
    if s.get("skipped") is True:
        return str(s.get("reason") or "skipped")
    if s.get("unsupported") is True:
        return _not_supported_reason(res)
    return ""


def _skip_reason(res: Any) -> str:
    s = _structured(res)
    if isinstance(s, dict):
        reason = _structured_skip_reason(s, res)
        if reason:
            return reason
    if isinstance(res, dict) and res.get("is_error"):
        return str(res.get("text", "skipped"))
    return "skipped"


def _structured_unsupported_reason(s: dict[str, Any]) -> str:
    return str(s.get("detail") or s.get("detailMessage") or "unsupported")


def _not_supported_reason(res: Any) -> str:
    s = _structured(res)
    if isinstance(s, dict):
        return _structured_unsupported_reason(s)
    if isinstance(res, dict) and res.get("is_error"):
        return str(res.get("text", "unsupported"))
    return "unsupported"


def _is_raised_error(res: Any) -> bool:
    """A tool call that raised (``is_error`` True) with an error message, i.e. the
    server hit a real (e.g. HTTP) error rather than returning a clean payload."""
    if not isinstance(res, dict) or not res.get("is_error"):
        return False
    return bool(res.get("text"))


def _raised_error_text(res: Any) -> str:
    return str(res.get("text", ""))[:500] if isinstance(res, dict) else ""


def _content_blocks(result: Any) -> list[Any]:
    """The content blocks an MCP tool result carries, in the order the server sent them.

    The same answer is an SDK object on a live tool call and a plain dict in the
    JSON the actor harness prints, so a reader has to know both shapes. The three
    readers that used to sit in the runners each knew one of them, and each had
    its own way of answering "this payload carries no blocks": an empty list,
    ``None``, or falling through to the payload's string form.
    """
    content = result.get("content") if isinstance(result, dict) else getattr(result, "content", None)
    return list(content) if isinstance(content, (list, tuple)) else []


def _content_block_text(block: Any) -> str:
    """The text field a content block carries, in whichever shape it carries it.

    A block is a plain dict in the JSON the actor harness prints and an SDK
    object on a live tool call, so a reader has to know both shapes. Which
    blocks count as text blocks is each caller's own admission rule and stays
    in the caller - the container admits SDK objects by their type, the actor
    harness admits the dict blocks its events print by their payload - so this
    answers only the question both ask: given a block, what is its text. A
    block that carries no text field answers the empty string.
    """
    text = block.get("text") if isinstance(block, dict) else getattr(block, "text", "")
    return "" if text is None else str(text)


def _content_texts(result: Any) -> list[str]:
    """The text of every content block that carries text, in send order.

    Blocks that carry no text - an image, a resource link, an empty answer -
    contribute nothing. How the texts are combined is the caller's: the actor
    harness joins them to report an error, so it reads this; the container
    runner keeps the last block of a typed answer, so it admits blocks its own
    way and reads each one through ``_content_block_text``.
    """
    return [text for block in _content_blocks(result) if (text := _content_block_text(block))]


def _resp_status(resp: Any) -> Any:
    return resp.get("status") if isinstance(resp, dict) else None


def _rest_ok(rest: Any) -> bool:
    """Whether a REST read answered successfully — the one ok check every read-back uses."""
    return bool(isinstance(rest, dict) and rest.get("ok"))


def _ok_body(rest_resp: Any) -> dict[str, Any] | None:
    """The ``body`` of a successful REST read, or None when the read proves nothing."""
    if not _rest_ok(rest_resp):
        return None
    body = rest_resp.get("body")
    return body if isinstance(body, dict) else None


def _field_matches(body: dict[str, Any], key: str, want: Any) -> bool:
    """Whether ``body`` carries the expected value for ``key``, top-level or under ``data``."""
    if key in body and body[key] == want:
        return True
    inner = body.get("data")
    return isinstance(inner, dict) and key in inner and bool(inner[key] == want)


def _verify_settings_assert(rest_resp: Any, expected: dict[str, Any]) -> bool:
    """Check every field in ``expected`` is present (nested or top-level) in the
    REST body with the expected value."""
    body = _ok_body(rest_resp)
    if body is None:
        return False
    return all(_field_matches(body, key, want) for key, want in expected.items())


def _list_values(name: str, tag: str) -> list[str]:
    """The entry this run leaves in list type ``name``, from ``LIST_ENTRIES``."""
    try:
        template = LIST_ENTRIES[name]
    except KeyError:
        raise ValueError(f"unknown list type {name}") from None
    return [template.format(tag=tag)]


def _id_text(value: Any) -> str:
    """A payload's id as the string every caller compares it against; ``""`` when it has none.

    A NextDNS id is a string, but a JSON payload can carry any scalar - or omit
    the field - and the sites that read one each re-typed the same fallback in
    their own words. This is the one wording: a missing, null, or zero id is
    the empty string, anything else is its ``str``.
    """
    return str(value) if value else ""


def _unwrap_id(response: Any) -> str:
    """The ``id`` a create/add answer carries, unwrapping its ``data`` envelope.

    The NextDNS API wraps an object answer in ``data`` and the MCP tools answer
    with whatever their endpoint returned, so the id sits at either depth
    depending on which layer the caller is reading. Every site that re-typed this
    unwrap kept its own wording for the same two lines.
    """
    if not isinstance(response, dict):
        return ""
    inner = response.get("data") if isinstance(response.get("data"), dict) else response
    return _id_text(inner.get("id")) if isinstance(inner, dict) else ""


def _list_added(name: str, tag: str) -> str | None:
    # Only free-form (domain) lists accept a synthetic "added" entry. Closed
    # enums (natives, tlds, categories, services, blocklists) reject unknown ids.
    if name in ("allowlist", "denylist"):
        return f"ai-e2e-{name}-add-{tag}.example.com"
    return None


def _list_contains(rest_resp: Any, values: list[str]) -> bool:
    """Whether a successful list read carries every value, keyed by row ``id``."""
    return _rows_contain(rest_resp, values, "id")


# The three verdicts an absence check can reach. Only ``absent`` is a fact about
# the account; ``indeterminate`` is a fact about the read.
ABSENT = "absent"
PRESENT = "present"
INDETERMINATE = "indeterminate"
ENTRY_FOUND = "found"
ENTRY_MISSING = "missing"


def _indeterminate(reason: str) -> tuple[bool, str]:
    """A read that proves nothing: never an absence, always a named reason."""
    return False, f"{INDETERMINATE}: {reason}"


def _readable_rows(rest_resp: Any) -> list[Any] | None:
    """The rows of a successful, correctly shaped list answer.

    ``None`` when the read proves nothing — a transport error, a 5xx, or a body
    that carries no list. Callers must not read that as an empty list: the
    difference between "nothing here" and "I could not look" is the whole of an
    absence verdict.
    """
    if not _rest_ok(rest_resp):
        return None
    body = rest_resp.get("body")
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    if not isinstance(data, list):
        return None
    return data


def _confirmed_gone(rest_resp: Any) -> bool:
    """A 404 on the collection's own path: the strongest absence the API offers."""
    return isinstance(rest_resp, dict) and bool(rest_resp.get("status") == 404)


def _present_keys(rows: list[Any], key: str) -> set[str]:
    """The identifying value of every well-formed row of a list answer."""
    return {str((row or {}).get(key, "")) for row in rows if isinstance(row, dict)}


def _rows_contain(rest_resp: Any, values: list[str], key: str) -> bool:
    """Whether a successful list answer carries every value under ``key``.

    The contains half of both presence checks: list entries are keyed by ``id``,
    rewrite records by ``name`` — the same twin split ``_absent_verdict`` makes
    on the absence side.
    """
    body = _ok_body(rest_resp)
    if body is None:
        return False
    present = _present_keys(body.get("data", []), key)
    return all(str(value) in present for value in values)


def _absent_verdict(rest_resp: Any, wanted: list[str], key: str) -> tuple[bool, str]:
    """Shared shape of the two absence checks: 404 or a readable list without them.

    ``key`` names the field the rows are identified by (``id`` for a list entry,
    ``name`` for a rewrite), so the reason text says which read failed.
    """
    if _confirmed_gone(rest_resp):
        return True, ABSENT
    rows = _readable_rows(rest_resp)
    if rows is None:
        status = _resp_status(rest_resp)
        return _indeterminate(
            f"the {key} read answered HTTP {status!r} without a list body, which proves nothing about it"
        )
    present = _present_keys(rows, key)
    if any(str(value) in present for value in wanted):
        return False, PRESENT
    return True, ABSENT


def _list_absent(rest_resp: Any, values: list[str]) -> tuple[bool, str]:
    """Are these entries confirmed gone? Only a 404 or a readable list says so.

    Used to return ``True`` for a failed read on the theory that nothing can be
    present if the read itself failed; that made a 503 or a malformed body a
    passing deletion, so a cleanup the harness never observed was reported as one
    it verified. Returns ``(absent, verdict)``, with the verdict naming why when
    the answer is not a plain ``absent``/``present``.
    """
    return _absent_verdict(rest_resp, values, "id")


def _rewrites_absent(rest_resp: Any, names: list[str]) -> tuple[bool, str]:
    """The same three-way verdict for a rewrite record, which is named, not id-ed."""
    return _absent_verdict(rest_resp, names, "name")


def _entry_active(rest_resp: Any, value: str) -> tuple[Any, str]:
    """The exact entry's ``active`` flag, as the API read it back.

    ``(flag, verdict)``: ``flag`` is what the entry says (possibly ``None`` when
    the answer carries no such field) and the verdict is ``found``, ``missing``, or
    an indeterminate reason. An update step has to read the entry it asked to
    change — checking only that the list still holds something passes for an update
    that never touched it.
    """
    rows = _readable_rows(rest_resp)
    if rows is None:
        return _indeterminate(f"the entry read answered HTTP {_resp_status(rest_resp)!r} without a list body")
    for row in rows:
        if isinstance(row, dict) and str(row.get("id", "")) == str(value):
            return row.get("active"), ENTRY_FOUND
    return None, ENTRY_MISSING


def _entry_ids(rest_resp: Any) -> list[str]:
    body = _ok_body(rest_resp)
    if body is None:
        return []
    return [str(row.get("id")) for row in body.get("data", []) if isinstance(row, dict) and row.get("id")]


def _rewrites_contains(rest_resp: Any, names: list[str]) -> bool:
    """Whether a successful rewrite read still carries every name."""
    return _rows_contain(rest_resp, names, "name")


def _row_has_count(row: dict[str, Any]) -> bool:
    """Whether a row carries a positive numeric count."""
    return any(isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 for value in row.values())


_COUNT_KEYS = ("queries", "blockedQueries", "total")


def _body_has_count(body: dict[str, Any]) -> bool:
    return any(
        isinstance(body.get(key), (int, float)) and not isinstance(body.get(key), bool) and body[key] > 0
        for key in _COUNT_KEYS
    )


def _rows_have_counts(rows: list[Any]) -> bool:
    return any(_row_has_count(row) for row in rows if isinstance(row, dict))


def _analytics_has_data(rest_resp: Any) -> bool:
    """Heuristic: does the profile have any real query history to chart?"""
    body = _ok_body(rest_resp)
    if body is None:
        return False
    data = body.get("data")
    if isinstance(data, list):
        return _rows_have_counts(data)
    return _body_has_count(body)
