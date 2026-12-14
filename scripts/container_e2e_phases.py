"""Suite and generative-UI phase sweeps for the container E2E runner.

SPDX-License-Identifier: MIT

Preflight, profile provisioning, read/plot/dashboard/write/security sweeps,
teardown, and the credential-free generative-UI checks. Each phase drives the
runner's tool executor and records skips and failures on it.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import TYPE_CHECKING, Any

from mcp import ClientSession

from nextdns_mcp.private_fs import open_private_file
from nextdns_mcp.tools.dashboard import DASHBOARD_SECTIONS
from scripts import ai_e2e_common, validate_schema
from scripts.container_e2e_config import log_error, log_info, log_success, log_warn
from scripts.container_e2e_transport import open_session
from scripts.container_e2e_validation import (
    GENERATIVE_UI_TOOLS,
    PREFAB_UI_TOOL,
    PREFAB_VIEW_CODE,
    READ_ARGUMENT_DEFAULTS,
    SEARCH_COMPONENTS_QUERY,
    SEARCH_COMPONENTS_TOOL,
    WRITE_CASES,
    _catalog_drift,
    _document_reads,
    _first_profile_id,
    _input_schema,
    _missing_generative_ui_tools,
    _search_components_failure,
    _structured_payload,
    _unwrap_id,
)

if TYPE_CHECKING:
    from scripts.run_container_e2e import ContainerE2ERunner

__all__ = [
    "SECURITY_TOGGLE_KEYS",
    "cleanup_profile",
    "fill",
    "preflight",
    "preflight_generative_ui",
    "provision_profile",
    "read_arguments",
    "run_dashboard_sweep",
    "run_generative_ui_check",
    "run_plot_sweep",
    "run_read_checks",
    "run_search_components_check",
    "run_write_checks",
    "substitute",
    "verify_security_toggles",
]

# Early-access security toggles reported from the NextDNS dashboard but not
# listed in the official API docs. This E2E verifies whether the API actually
# accepts them via PATCH /profiles/:id/security.
SECURITY_TOGGLE_KEYS = [
    "dnsDataExfiltration",
    "dnsPayloadDelivery",
    "fastFluxNetworks",
    "highRiskTlds",
    "newlyActiveDomains",
]


async def preflight(runner: ContainerE2ERunner, session: ClientSession) -> bool:
    """Enumerate the served tools and require them to be exactly the expected catalog.

    An extra tool is as much drift as a missing one: the container is either
    advertising something the shipped document does not describe, or holding back
    something it does. The schemas the same answer carries are what the read sweep
    below builds its arguments from, which is why they are kept.
    """
    log_info("Performing preflight checks...")
    tools_result = await session.list_tools()
    served = {tool.name for tool in tools_result.tools}
    runner.tool_schemas = {tool.name: _input_schema(tool) for tool in tools_result.tools}

    drift = _catalog_drift(served)
    if drift:
        for message in drift:
            log_error(message)
        return False

    log_success(f"Found {len(served)} tools; the served catalog matches the shipped spec")
    return True


def _profile_name(variant: str) -> str:
    """Build a test-profile name that is unique per run + job + variant.

    Wall-clock seconds are not entropy: CI runs many suites in the same second
    and two that call ``createProfile`` with the same name collide upstream
    (``duplicate``). Use the run id, attempt, variant and a per-process uuid
    suffix instead, so concurrent suites can never regenerate a name.
    """
    run_id = os.environ.get("GITHUB_RUN_ID") or "local"
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    return f"E2E Test Profile {run_id}-{attempt}-{variant}-{uuid.uuid4().hex}"


async def _create_profile(runner: ContainerE2ERunner, session: ClientSession) -> str:
    """Create a test profile for live writes; empty when creation failed."""
    log_info("Step 1: Creating test profile for live writes...")
    p_name = _profile_name(runner.variant)
    ok, res = await runner.execute_call(session, "createProfile", {"name": p_name})
    created_profile_id = _unwrap_id(res) if ok else ""
    if created_profile_id:
        with open_private_file(runner.artifacts_dir / "test_profile_id.txt", "w") as f:
            f.write(created_profile_id)
        log_success(f"Created test profile: {created_profile_id}")
    else:
        log_error(f"Failed to create test profile {p_name!r}")
    return created_profile_id


async def _fetch_existing_profile(runner: ContainerE2ERunner, session: ClientSession) -> str:
    """Fetch an existing profile for read-only tests; empty when none is available."""
    log_info("Step 1: Fetching existing profile for read-only tests...")
    ok, res = await runner.execute_call(session, "listProfiles", {})
    profile_id = _first_profile_id(res) if ok else ""
    if profile_id:
        log_success(f"Using existing profile: {profile_id}")
        return profile_id
    log_error("No existing profile available for read-only tests")
    return ""


async def provision_profile(runner: ContainerE2ERunner, session: ClientSession) -> tuple[str, str]:
    """Create (live writes) or fetch (read-only) the test profile.

    Returns:
        A (profile_id, created_profile_id) pair; ``profile_id`` is empty when
        provisioning failed. ``created_profile_id`` is non-empty only when this
        run created the profile and must clean it up.
    """
    if runner.allow_live_writes:
        created_profile_id = await _create_profile(runner, session)
        return created_profile_id, created_profile_id
    profile_id = await _fetch_existing_profile(runner, session)
    return profile_id, ""


def read_arguments(
    tool_schemas: dict[str, dict[str, Any]], tool_name: str, profile_id: str
) -> tuple[dict[str, Any], list[str]]:
    """The smallest call that satisfies one read's own published schema.

    Arguments are read from the schema the server advertises for the tool rather
    than from a table kept beside this script: the schema is the contract a client
    sees, and a sweep that invents its own argument list would test the invention.
    Optional arguments are left alone, because each has a server-side default.

    Returns:
        A (arguments, unfilled) pair. ``unfilled`` names a required argument with
        no value to send; the caller records that as a skip instead of guessing,
        so the run says which endpoint it could not call.
    """
    schema = tool_schemas.get(tool_name, {})
    arguments: dict[str, Any] = {}
    unfilled: list[str] = []
    for name in schema.get("required", []):
        if name == "profile_id":
            arguments[name] = profile_id
        elif name in READ_ARGUMENT_DEFAULTS:
            arguments[name] = READ_ARGUMENT_DEFAULTS[name]
        else:
            unfilled.append(name)
    return arguments, unfilled


async def _run_one_read(
    runner: ContainerE2ERunner, session: ClientSession, operation_id: str, profile_id: str, analytics_profile: str
) -> None:
    """Call one read, or record the reason this run cannot call it."""
    if operation_id not in runner.tool_schemas:
        runner.record_skip(operation_id, "not published by the served container")
        return
    profile = analytics_profile if operation_id.startswith("getAnalytics") else profile_id
    arguments, unfilled = read_arguments(runner.tool_schemas, operation_id, profile)
    if unfilled:
        runner.record_skip(operation_id, f"required arguments with no value to send: {unfilled}")
        return
    await runner.execute_call(session, operation_id, arguments)


async def run_read_checks(
    runner: ContainerE2ERunner, session: ClientSession, profile_id: str, plot_profile_id: str
) -> None:
    """Call every read the shipped document describes, on the provisioned profile.

    The list comes from the document, not from a table maintained here: an
    operation added to the spec is exercised by the next run without this script
    changing, and an operation the container does not publish shows up as a
    preflight failure rather than as a silent gap.

    Analytics reads use the plot profile when one is configured, because those
    endpoints answer empty for a profile with no traffic and an empty answer looks
    like a working endpoint either way.
    """
    operations = validate_schema.spec_operations(runner.spec)
    reads = _document_reads(operations)
    log_info(f"Step 2: Testing {len(reads)} read operations against profile {profile_id}...")

    analytics_profile = plot_profile_id or profile_id
    for operation_id in reads:
        await _run_one_read(runner, session, operation_id, profile_id, analytics_profile)

    await runner.execute_call(
        session,
        "dohLookup",
        {"domain": "example.com", "profile_id": profile_id, "record_type": "A"},
    )


async def run_plot_sweep(runner: ContainerE2ERunner, session: ClientSession, plot_profile_id: str) -> None:
    """Exercise plotAnalytics for each metric, or record skips when no plot profile is set."""
    plot_metrics = ai_e2e_common.PLOT_METRICS
    profile = plot_profile_id or runner.plot_profile
    if profile:
        for metric in plot_metrics:
            await runner.execute_call(
                session,
                "plotAnalytics",
                {"metric": metric, "profile_id": profile, "from_time": "-1d"},
            )
    else:
        log_warn("NEXTDNS_PLOT_PROFILE not set; skipping plotAnalytics tools")
        for metric in plot_metrics:
            runner.record_skip("plotAnalytics", f"metric={metric}: NEXTDNS_PLOT_PROFILE not set")


async def run_dashboard_sweep(runner: ContainerE2ERunner, session: ClientSession, plot_profile_id: str) -> None:
    """Exercise overviewDashboard across all section options."""
    dashboard_sections = DASHBOARD_SECTIONS
    profile = plot_profile_id or runner.plot_profile
    if profile:
        for section in dashboard_sections:
            await runner.execute_call(
                session,
                "overviewDashboard",
                {"profile_id": profile, "from_time": "-30d", "section": section},
            )
    else:
        log_warn("NEXTDNS_PLOT_PROFILE not set; skipping dashboard tools")
        runner.record_skip("overviewDashboard", "NEXTDNS_PLOT_PROFILE not set")


def fill(value: Any, profile_id: str, ts: int) -> Any:
    """Substitute the placeholders in one argument value, at any depth."""
    if isinstance(value, str):
        return value.format(profile=profile_id, ts=ts)
    if isinstance(value, list):
        return [fill(item, profile_id, ts) for item in value]
    if isinstance(value, dict):
        return fill_mapping(value, profile_id, ts)
    return value


def fill_mapping(mapping: dict[str, Any], profile_id: str, ts: int) -> dict[str, Any]:
    """Fill every value of a nested body object (its keys name fields, never placeholders)."""
    return {key: fill(item, profile_id, ts) for key, item in mapping.items()}


def substitute(template: dict[str, Any], profile_id: str, ts: int) -> dict[str, Any]:
    """Fill ``{profile}`` and ``{ts}`` in one write case's arguments, at any depth.

    The timestamp makes an entry unique per run, which is what lets a repeated run
    exercise a real add instead of the answer to adding something that is already
    there. Whole-array replacements carry their entries inside a list of objects,
    so the fill recurses: a top-level-only pass sent the literal
    ``e2e-{ts}-replace.example.com`` upstream, and the API answered ``invalid``
    for the braces (proven live by the first run that carried nested bodies).
    """
    return fill(template, profile_id, ts)


async def _add_and_delete_rewrite(runner: ContainerE2ERunner, session: ClientSession, profile_id: str, ts: int) -> None:
    """Add a rewrite, read its id out of the answer, delete it; skip the delete when no id came back."""
    ok, rw_res = await runner.execute_call(
        session,
        "addRewrite",
        {"profile_id": profile_id, "name": f"e2e-{ts}.example.com", "content": "192.0.2.1"},
    )
    rewrite_id = _unwrap_id(rw_res) if ok else ""
    if rewrite_id:
        await runner.execute_call(session, "deleteRewrite", {"profile_id": profile_id, "entry_id": rewrite_id})
    else:
        runner.record_skip("deleteRewrite", "the rewrite add returned no id to delete")


async def run_write_checks(runner: ContainerE2ERunner, session: ClientSession, profile_id: str) -> None:
    """Exercise every write this surface offers, and leave the profile as it was found.

    The settings writes are one per settings endpoint, because that is what the
    document says the settings are: there is no single settings call. Each list
    case adds an entry, changes it where the entry has its own endpoint, and removes
    it again.
    """
    log_info(f"Step 3: Running {len(WRITE_CASES)} live write cases against profile {profile_id}...")
    await runner._enter_write_phase()
    ts = int(time.time())

    for tool_name, template in WRITE_CASES:
        await runner.execute_call(session, tool_name, substitute(template, profile_id, ts))

    await _add_and_delete_rewrite(runner, session, profile_id, ts)

    await runner.execute_call(session, "clearLogs", {"profile_id": profile_id})


async def _get_security_settings(
    runner: ContainerE2ERunner, session: ClientSession, profile_id: str
) -> dict[str, Any] | None:
    """GET the security settings object; None on failure.

    The generated tool answers with the API's document; the settings may sit
    at the top level or under ``data``, so both shapes are unwrapped.
    """
    ok, res = await runner.execute_call(
        session,
        "getSecuritySettings",
        {"profile_id": profile_id},
    )
    if ok and isinstance(res, dict):
        data = res.get("data")
        return data if isinstance(data, dict) else res
    return None


async def _patch_security_key(
    runner: ContainerE2ERunner, session: ClientSession, profile_id: str, key: str, value: Any
) -> tuple[bool, str]:
    """PATCH a single security key; returns (ok, error_detail).

    The endpoint's object body is flattened one level, so the key itself is
    a tool argument beside ``profile_id``.
    """
    ok, res = await runner.execute_call(
        session,
        "updateSecuritySettings",
        {"profile_id": profile_id, key: value},
    )
    if ok:
        return True, ""
    error_detail = ""
    if isinstance(res, dict):
        status_code = res.get("status_code", "unknown")
        error_msg = res.get("error", "")
        error_detail = f"HTTP {status_code}: {error_msg}"
    return False, error_detail


async def _verdict_after_patch(runner: ContainerE2ERunner, session: ClientSession, profile_id: str, key: str) -> str:
    """Re-GET after the True-patch: ACCEPTED, or how the key failed to stick."""
    sec_after = await _get_security_settings(runner, session, profile_id)
    if sec_after is None:
        return "ERROR-RE-READ"

    if sec_after.get(key) is True:
        return "ACCEPTED"
    absent_or_unchanged = "absent" if key not in sec_after else f"unchanged at {sec_after.get(key)!r}"
    return f"REJECTED-SILENT (key {absent_or_unchanged} after re-GET)"


async def _restore_security_key(
    runner: ContainerE2ERunner,
    session: ClientSession,
    profile_id: str,
    key: str,
    key_was_present: bool,
    original_value: Any,
) -> None:
    """Put a toggled key back as found; a key absent from the settings goes back to False.

    The caller runs this whenever the toggle may have moved: a patch that
    landed made an absent key exist, and a patch whose call failed may still
    have been applied with its response lost, so leaving either alone can
    leave the toggle on in the operator's profile. Only a round trip the
    post-patch re-GET proves unchanged skips the cleanup.
    """
    restore_val = original_value if key_was_present and original_value is not None else False
    await _patch_security_key(runner, session, profile_id, key, restore_val)


def _key_needs_restore(key_was_present: bool, write_may_have_landed: bool) -> bool:
    """Whether the restore PATCH may run: the toggle may have moved, or the key was there before.

    Only ``REJECTED-SILENT`` — a 200 patch whose post-patch re-GET still shows
    the key absent or unchanged — proves the round trip changed nothing, and
    restoring then would create a key the profile never carried. Every other
    outcome keeps the cleanup: a PATCH call that reported failure may still
    have been applied by the service with its response lost, and an
    indeterminate verdict (the re-GET itself failed) says nothing at all, so
    in both the toggle could be left switched on in the operator's profile.
    """
    return write_may_have_landed or key_was_present


async def _verify_one_toggle(runner: ContainerE2ERunner, session: ClientSession, profile_id: str, key: str) -> str:
    """Round-trip verify a single security toggle; returns the verdict string."""
    sec_before = await _get_security_settings(runner, session, profile_id)
    if sec_before is None:
        return "ERROR-READ"

    original_value = sec_before.get(key)
    key_was_present = key in sec_before

    write_may_have_landed = True
    try:
        ok_patch, error_detail = await _patch_security_key(runner, session, profile_id, key, True)
        if not ok_patch:
            # A failed call is not proof the write was refused: the service can
            # apply it and lose the response, so cleanup still runs.
            return f"REJECTED ({error_detail})"
        verdict = await _verdict_after_patch(runner, session, profile_id, key)
        write_may_have_landed = not verdict.startswith("REJECTED-SILENT")
        return verdict
    finally:
        if _key_needs_restore(key_was_present, write_may_have_landed):
            await _restore_security_key(runner, session, profile_id, key, key_was_present, original_value)


async def verify_security_toggles(runner: ContainerE2ERunner, session: ClientSession, profile_id: str) -> None:
    """Round-trip verify each early-access security toggle against the live API.

    Verdicts: ACCEPTED, REJECTED (HTTP error), REJECTED-SILENT (200 but no persistence).
    """
    log_info("Step 4: Verifying early-access security toggles...")
    toggle_verdicts: dict[str, str] = {}

    for key in SECURITY_TOGGLE_KEYS:
        log_info(f"  Testing toggle: {key}")
        verdict = await _verify_one_toggle(runner, session, profile_id, key)
        toggle_verdicts[key] = verdict
        if verdict == "ACCEPTED":
            log_success(f"  {key}: ACCEPTED")
        else:
            log_error(f"  {key}: {verdict}")

    log_info("")
    log_info("Security Toggle Verdicts:")
    for key, verdict in toggle_verdicts.items():
        if verdict == "ACCEPTED":
            log_success(f"  {key}: {verdict}")
        else:
            log_error(f"  {key}: {verdict}")

    verdict_file = runner.artifacts_dir / f"security_toggles_{runner.variant}.json"
    with open_private_file(verdict_file, "w") as f:
        f.write(json.dumps(toggle_verdicts, indent=2))
    log_info(f"Toggle verdicts written to {verdict_file}")


async def cleanup_profile(runner: ContainerE2ERunner, created_profile_id: str) -> None:
    """Delete the test profile if this run created it."""
    if not created_profile_id:
        return
    log_info(f"Cleaning up test profile {created_profile_id}...")
    try:
        async with open_session(runner.endpoint) as cleanup_session:
            # Teardown gets more attempts than a normal call: a leaked test
            # profile is not a failed assertion, it is debris in the
            # operator's account (CI accumulated 28 of them while a 429 on
            # this delete ended the run). Still bounded - a delete that
            # cannot outlast the window is logged, not retried forever.
            await runner.execute_call(
                cleanup_session, "deleteProfile", {"profile_id": created_profile_id}, max_retries=5
            )
    except Exception as e:  # noqa: BLE001
        log_warn(f"Failed to delete test profile {created_profile_id}: {e}")
    finally:
        (runner.artifacts_dir / "test_profile_id.txt").unlink(missing_ok=True)


async def preflight_generative_ui(runner: ContainerE2ERunner) -> bool:
    """Wait for the endpoint, validate /health, and require the generative-UI pair.

    ``tools/list`` is the first half of the #400 contract: with
    ``NEXTDNS_GENERATIVE_UI=on`` the container must advertise the tools, and
    the same answer proves the server booted at all. The boot/health half is
    ``_preflight_runtime()``, shared with the main suite.
    """
    if not await runner._preflight_runtime():
        return False
    async with runner._open_session() as session:
        served = {tool.name for tool in (await session.list_tools()).tools}
    missing = _missing_generative_ui_tools(served)
    if missing:
        log_error(f"NEXTDNS_GENERATIVE_UI=on but the container does not serve: {missing}")
        return False
    log_success(f"Served catalog includes the generative-UI tools: {', '.join(GENERATIVE_UI_TOOLS)}")
    return True


async def run_generative_ui_check(runner: ContainerE2ERunner, session: ClientSession) -> None:
    """Call the generative-UI pair in the built image and assert each half.

    Issue #400's enabled-container test: every other check only proved the
    server starts, so an image whose Deno runtime is missing, unpinned, off
    PATH, or built for the wrong libc published a tool that can never
    succeed. This runs both tools, in the container, on this matrix
    variant: ``generate_prefab_ui`` must render a $prefab document, and
    ``search_prefab_components`` must answer with a structured payload the
    schema pin in validate_schema accepts.
    """
    log_info(f"Calling {PREFAB_UI_TOOL} end to end in the {runner.variant} container...")
    ok, _result = await runner.execute_call(session, PREFAB_UI_TOOL, {"code": PREFAB_VIEW_CODE})
    if ok:
        log_success(f"{PREFAB_UI_TOOL} rendered a Prefab UI document inside the {runner.variant} container")
    await run_search_components_check(runner, session)


async def _call_search_components(session: ClientSession) -> tuple[bool, Any]:
    """Call the search tool once; ``(False, message)`` when the call itself raised.

    Mirrors what ``_call_with_retries`` does for every other call: a
    transport or protocol error is a recorded failure, not an exception that
    escapes ``run()`` and takes the jsonl report and the summary with it. No
    retry table here — this tool answers from the component catalog, so a
    failure names the container, not an upstream rate limit.
    """
    try:
        return True, await session.call_tool(
            SEARCH_COMPONENTS_TOOL, arguments={"query": SEARCH_COMPONENTS_QUERY, "detail": False}
        )
    except Exception as e:  # noqa: BLE001
        return False, str(e)


async def run_search_components_check(runner: ContainerE2ERunner, session: ClientSession) -> None:
    """Call ``search_prefab_components`` in the built image and validate its structured payload.

    The tool needs no NextDNS credential — component search is local — so
    the credential-free container can exercise it. The payload is read from
    the result's structured content, not the text block, and a call that
    raises, a missing payload, or an INVALID verdict against the pin each
    stays a recorded FAILED result. The sibling ``generate_prefab_ui`` call
    gets that treatment from ``execute_call``; this call sits outside it
    because the check grades the structured payload, which ``execute_call``
    never sees — it validates the text block.
    """
    args_str = f"query={SEARCH_COMPONENTS_QUERY} detail=False"
    log_info(f"Calling {SEARCH_COMPONENTS_TOOL} end to end in the {runner.variant} container...")
    called, payload = await _call_search_components(session)
    schema_status, schema_error = "SKIPPED", ""
    if not called:
        failure = f"call failed: {payload}"
    else:
        failure = _search_components_failure(payload)
        if not failure:
            schema_status, schema_error = runner.executor.validate(SEARCH_COMPONENTS_TOOL, _structured_payload(payload))
            if schema_status == "INVALID":
                failure = f"structured payload failed schema validation: {schema_error}"
    if failure:
        log_error(f"{SEARCH_COMPONENTS_TOOL}: FAILED ({failure})")
        runner.record_result(
            SEARCH_COMPONENTS_TOOL,
            "FAILED",
            schema_status=schema_status,
            schema_error=schema_error,
            args=args_str,
            error_msg=failure,
        )
        runner.stats.failed += 1
        return
    log_success(
        f"{SEARCH_COMPONENTS_TOOL} returned a structured payload inside the {runner.variant} container "
        f"(schema validation: {schema_status})"
    )
    runner.record_result(SEARCH_COMPONENTS_TOOL, "OK", schema_status=schema_status, args=args_str)
    runner.stats.executed += 1
