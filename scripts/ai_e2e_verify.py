"""The REST verifiers for the AI E2E harness.

The responsibilities of ``_verify_step`` (``scripts/ai_e2e_harness.py``) live
here as one small async function per family of checks — profiles, settings,
lists, rewrites, analytics, DoH, plots/dashboard and logs — plus the
dispatcher that maps ``step.verify`` onto them. Every verifier returns the
same ``(status, error, reason, rest_verification)`` tuple the harness produced
before the split. The harness module keeps the thin delegator; this module is
the one that asks REST what actually happened.

Dispatch is by EXACT verifier name, and every family handler looks its name up
in the check table it consults, so a verifier name nothing implements makes no
REST call at all and fails with ``unknown verifier <name>``. A prefix test here
would turn a typo such as ``logs_bogus`` into the ``logs_clear`` branch — a live
``DELETE /profiles/<id>/logs`` against the account, reported as a pass.

Each family's check table is the single source of truth for the names it
implements: the dispatcher matches against the same table the handler reads,
so a check cannot be added to one and missed in the other — the pair a name
list and a lookup dict would be.
"""

from __future__ import annotations

from typing import Any

from scripts import ai_e2e_common as common
from scripts.ai_e2e_measure import _profile_gone

_PLOT_VERIFIERS = ("plots", "dashboard")


def _unknown_verifier(verify: Any) -> tuple[str, str, str, dict[str, Any]]:
    """A name no verifier implements: failed, and no request was made."""
    return ("failed", f"unknown verifier {verify!r}", "", {})


async def _get(client: Any, path: str, **kw: Any) -> Any:
    # Read-only by construction: an earlier `_req(method, ...)` helper took a
    # method and DELETEd for anything that was not GET — a future call site
    # passing a write method would have issued a destructive read-back.
    return await client.rest_get(path, **kw)


def _outcome(ok: bool, reason: str, rest: dict[str, Any]) -> tuple[str, str, str, dict[str, Any]]:
    """The (status, error, reason, rest_verification) tuple every read-back answers."""
    return ("passed" if ok else "failed", "" if ok else reason, "", rest)


def _rest_ok(rest: Any) -> bool:
    """Whether a REST read answered successfully."""
    return bool(isinstance(rest, dict) and rest.get("ok"))


def _profile_base(pid: str) -> str | None:
    return f"/profiles/{pid}" if pid else None


def _rest_endpoint(base_profile: str | None, path: str) -> str:
    return f"GET {base_profile}{path}"


async def _find_profile_or_rename(client: Any, targets: Any) -> Any:
    """The profile under its original name, or under the name it was renamed to."""
    prof = await client.find_profile(targets.profile_name)
    if prof is None:
        prof = await client.find_profile(targets.renamed_name)
    return prof


async def _profile_exists_check(client: Any, targets: Any, pid: str) -> tuple[str, str, str, dict[str, Any]]:
    prof = await _find_profile_or_rename(client, targets)
    ok = prof is not None
    return _outcome(
        ok,
        f"profile {targets.profile_name!r} not found via REST",
        {"endpoint": "GET /profiles", "verified_present": ok},
    )


async def _profile_renamed_check(client: Any, targets: Any, pid: str) -> tuple[str, str, str, dict[str, Any]]:
    prof = await client.find_profile(targets.renamed_name)
    ok = prof is not None and (not pid or str(prof.get("id")) == pid)
    return _outcome(
        ok,
        f"profile not found under renamed name {targets.renamed_name!r}",
        {"endpoint": "GET /profiles", "verified_renamed": ok},
    )


def _profile_gone_without_id() -> tuple[str, str, str, dict[str, Any]]:
    # An empty pid means this run never established a profile id, and absence
    # can only be proven FOR an id: the old ``(True, ABSENT)`` shortcut turned
    # a failed profiles.create into a verified deletion pass.
    return (
        "failed",
        "no profile id was established for this run, so deletion cannot be confirmed",
        "",
        {"endpoint": "GET /profiles/{id}", "verified_gone": False, "verdict": common.INDETERMINATE},
    )


async def _profile_gone_check(client: Any, targets: Any, pid: str) -> tuple[str, str, str, dict[str, Any]]:
    if not pid:
        return _profile_gone_without_id()
    gone, verdict = await _profile_gone(client, pid, targets)
    return _outcome(
        gone,
        f"profile {pid} not confirmed deleted ({verdict})",
        {"endpoint": f"GET /profiles/{pid}", "verified_gone": gone, "verdict": verdict},
    )


_PROFILE_CHECKS = {
    "profile_exists": _profile_exists_check,
    "profile_renamed": _profile_renamed_check,
    "profile_gone": _profile_gone_check,
}


async def _verify_profile_steps(
    client: Any, targets: Any, pid: str, step: Any, _verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    """profile_exists / profile_renamed / profile_gone.

    ``_verify_data`` is unread: profile checks read the profile document itself, so the
    step's verification spec plays no part. The uniform family signature is what
    lets the dispatcher call every family the same way.
    """
    check = _PROFILE_CHECKS.get(step.verify)
    if check is None:
        return _unknown_verifier(step.verify)
    return await check(client, targets, pid)


async def _settings_read_check(
    client: Any, pid: str, verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    base_profile = _profile_base(pid)
    rest = await _get(client, f"{base_profile}{verify_data['spec']['path']}")
    ok = _rest_ok(rest)
    return _outcome(
        ok,
        f"REST GET settings/{verify_data['cat']} not ok",
        {
            "endpoint": _rest_endpoint(base_profile, verify_data["spec"]["path"]),
            "rest_status": common._resp_status(rest),
        },
    )


async def _settings_update_check(
    client: Any, pid: str, verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    base_profile = _profile_base(pid)
    rest = await _get(client, f"{base_profile}{verify_data['spec']['path']}")
    ok = common._verify_settings_assert(rest, verify_data["spec"]["assert"])
    return _outcome(
        ok,
        f"settings/{verify_data['cat']} read-back does not match {verify_data['spec']['assert']}",
        {"endpoint": _rest_endpoint(base_profile, verify_data["spec"]["path"]), "verified": ok},
    )


_SETTINGS_CHECKS = {
    "settings_read": _settings_read_check,
    "settings_update": _settings_update_check,
}


async def _verify_settings_steps(
    client: Any, _targets: Any, pid: str, step: Any, verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    """settings_read / settings_update; ``_targets`` is unread (the path comes from vdata)."""
    check = _SETTINGS_CHECKS.get(step.verify)
    if check is None:
        return _unknown_verifier(step.verify)
    return await check(client, pid, verify_data)


def _list_read_check(rest: Any, verify_data: dict[str, Any], endpoint: str) -> tuple[str, str, str, dict[str, Any]]:
    ok = _rest_ok(rest)
    return _outcome(
        ok,
        f"REST GET list {verify_data['name']} not ok",
        {"endpoint": endpoint, "rest_status": common._resp_status(rest)},
    )


def _list_replace_check(rest: Any, verify_data: dict[str, Any], endpoint: str) -> tuple[str, str, str, dict[str, Any]]:
    ok = common._list_contains(rest, verify_data["values"])
    return _outcome(
        ok,
        f"list {verify_data['name']} does not contain {verify_data['values']}",
        {"endpoint": endpoint, "verified": ok},
    )


def _list_add_check(rest: Any, verify_data: dict[str, Any], endpoint: str) -> tuple[str, str, str, dict[str, Any]]:
    # Only this step's own effect: the entry it asked to add. Checking the
    # earlier step's entries as well let a failed `replace` cascade into the
    # `add` verdict and blame the wrong entry.
    ok = common._list_contains(rest, [verify_data["added"]])
    return _outcome(
        ok,
        f"list {verify_data['name']} does not contain the entry this step asked to add: {verify_data['added']!r}",
        {"endpoint": endpoint, "verified": ok},
    )


def _list_update_check(rest: Any, verify_data: dict[str, Any], endpoint: str) -> tuple[str, str, str, dict[str, Any]]:
    # Read the exact entry this step asked to change, not just that the
    # list still holds something: an update that set active=true (or
    # touched another entry) used to pass this check.
    flag, verdict = common._entry_active(rest, verify_data["values"][0])
    ok = verdict == common.ENTRY_FOUND and flag is False
    return _outcome(
        ok,
        f"list {verify_data['name']} entry {verify_data['values'][0]!r} did not read back inactive ({verdict}: active={flag!r})",
        {
            "endpoint": endpoint,
            "verified_inactive": ok,
            "verdict": verdict,
            "active": flag,
        },
    )


def _list_remove_check(rest: Any, verify_data: dict[str, Any], endpoint: str) -> tuple[str, str, str, dict[str, Any]]:
    absent, verdict = common._list_absent(rest, verify_data["values"])
    return _outcome(
        absent,
        f"list {verify_data['name']} removal of {verify_data['values']} not confirmed ({verdict})",
        {
            "endpoint": endpoint,
            "verified_absent": absent,
            "verdict": verdict,
        },
    )


def _list_remove_added_check(
    rest: Any, verify_data: dict[str, Any], endpoint: str
) -> tuple[str, str, str, dict[str, Any]]:
    absent, verdict = common._list_absent(rest, [verify_data["added"]])
    return _outcome(
        absent,
        f"list {verify_data['name']} removal of added entry {verify_data['added']!r} not confirmed ({verdict})",
        {
            "endpoint": endpoint,
            "verified_absent": absent,
            "verdict": verdict,
        },
    )


_LIST_CHECKS = {
    "list_read": _list_read_check,
    "list_replace": _list_replace_check,
    "list_add": _list_add_check,
    "list_update": _list_update_check,
    "list_remove": _list_remove_check,
    "list_remove_added": _list_remove_added_check,
}


async def _verify_list_steps(
    client: Any, _targets: Any, pid: str, step: Any, verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    """list_read / list_replace / list_add / list_update / list_remove / list_remove_added.

    ``_targets`` is unread: the listed collection is named by the step's vdata.
    """
    check = _LIST_CHECKS.get(step.verify)
    if check is None:
        return _unknown_verifier(step.verify)
    endpoint = _rest_endpoint(_profile_base(pid), verify_data["spec"]["path"])
    rest = await _get(client, f"{_profile_base(pid)}{verify_data['spec']['path']}")
    return check(rest, verify_data, endpoint)


async def _rewrite_list_check(
    client: Any, endpoint: str, verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    rest = await _get(client, endpoint)
    ok = _rest_ok(rest)
    return _outcome(
        ok, "REST GET rewrites not ok", {"endpoint": f"GET {endpoint}", "rest_status": common._resp_status(rest)}
    )


async def _rewrite_add_check(
    client: Any, endpoint: str, verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    rest = await _get(client, endpoint)
    ok = common._rewrites_contains(rest, [verify_data["record"]["name"]])
    return _outcome(
        ok,
        f"rewrite {verify_data['record']['name']!r} not found via REST",
        {"endpoint": f"GET {endpoint}", "verified": ok},
    )


async def _rewrite_delete_check(
    client: Any, endpoint: str, verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    rest = await _get(client, endpoint)
    # `not _rewrites_contains(...)` used to make a failed or malformed read
    # of the rewrites a proof the record was gone; only a 404 or a readable
    # list without it says so.
    absent, verdict = common._rewrites_absent(rest, [verify_data["record"]["name"]])
    return _outcome(
        absent,
        f"rewrite {verify_data['record']['name']!r} deletion not confirmed ({verdict})",
        {"endpoint": f"GET {endpoint}", "verified_absent": absent, "verdict": verdict},
    )


_REWRITE_CHECKS = {
    "rewrite_list": _rewrite_list_check,
    "rewrite_add": _rewrite_add_check,
    "rewrite_delete": _rewrite_delete_check,
}


async def _verify_rewrite_steps(
    client: Any, _targets: Any, pid: str, step: Any, verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    """rewrite_list / rewrite_add / rewrite_delete; ``_targets`` is unread."""
    check = _REWRITE_CHECKS.get(step.verify)
    if check is None:
        return _unknown_verifier(step.verify)
    return await check(client, f"{_profile_base(pid)}/rewrites", verify_data)


def _analytics_params(metric: str, series: bool) -> dict[str, Any]:
    params: dict[str, Any] = {"from": "-1d", "to": "now"}
    if series:
        params["interval"] = 3600
    if metric == "destinations":
        params["type"] = "countries"
    return params


async def _verify_analytics_step(
    client: Any, pid: str, verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    """analytics (aggregate + series)."""
    base_profile = _profile_base(pid)
    metric = verify_data["metric"]
    suffix = ";series" if verify_data.get("series") else ""
    params = _analytics_params(metric, bool(verify_data.get("series")))
    rest = await _get(client, f"{base_profile}/analytics/{metric}{suffix}", params=params)
    ok = _rest_ok(rest)
    return _outcome(
        ok,
        f"REST analytics {metric}{suffix} not ok",
        {
            "endpoint": f"GET {base_profile}/analytics/{metric}{suffix}",
            "params": params,
            "rest_status": common._resp_status(rest),
        },
    )


def _plot_profile_id(client: Any, pid: str) -> str:
    """The plot/log target id: the run's resolved profile, then the test profile.

    The run state carries the effective ``NEXTDNS_PLOT_PROFILE``; the process
    environment is not a fallback, or a config that deliberately clears the
    plot profile gets silently overridden by the ambient value.
    """
    return getattr(client, "plot_profile", "") or pid


async def _verify_plot_step(
    client: Any, _targets: Any, pid: str, _step: Any, _verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    """plots / dashboard — the chart/widget is the payload; REST checks data.

    Both names run the same body, so neither the step nor its vdata is read;
    the profile whose analytics decide it is the plot profile, not the target.
    """
    plot_pid = _plot_profile_id(client, pid)
    rest = await _get(client, f"/profiles/{plot_pid}/analytics/status")
    has_data = common._analytics_has_data(rest)
    if not has_data:
        return (
            "skipped",
            "",
            "no query history on the fresh profile; plot checks need data",
            {"endpoint": f"GET /profiles/{plot_pid}/analytics/status", "has_data": False},
        )
    return (
        "passed",
        "",
        "",
        {
            "has_data": True,
            "endpoint": f"GET /profiles/{plot_pid}/analytics/status",
            "note": "view generation verified by the server call log",
        },
    )


async def _logs_get_check(client: Any, pid: str) -> tuple[str, str, str, dict[str, Any]]:
    base_profile = _profile_base(pid)
    rest = await _get(client, f"{base_profile}/logs", params={"limit": 10})
    ok = _rest_ok(rest)
    return _outcome(
        ok, "REST GET logs not ok", {"endpoint": f"GET {base_profile}/logs", "rest_status": common._resp_status(rest)}
    )


async def _logs_download_check(client: Any, pid: str) -> tuple[str, str, str, dict[str, Any]]:
    log_pid = _plot_profile_id(client, pid)
    rest = await _get(client, f"/profiles/{log_pid}/logs", params={"limit": 10})
    # Log entries are mostly strings (domain, status, timestamps), so an
    # analytics-style numeric-data check would wrongly report "no logs".
    body = rest.get("body") if isinstance(rest, dict) else None
    if not (isinstance(body, dict) and body.get("data")):
        return (
            "skipped",
            "",
            "no retained logs yet (NextDNS log delay on a fresh profile)",
            {"endpoint": f"GET /profiles/{log_pid}/logs"},
        )
    return (
        "passed",
        "",
        "",
        {
            "has_logs": True,
            "endpoint": f"GET /profiles/{log_pid}/logs",
            "note": "CSV download verified by the server call log",
        },
    )


async def _logs_clear_check(client: Any, pid: str) -> tuple[str, str, str, dict[str, Any]]:
    # Read-back only. The actor's own DELETE is proved by the server call log
    # (the step expects `_endpoint("clearLogs")`, matched by `_expected_call_ok`),
    # so the verifier's job is the cleared state. Its former live
    # `DELETE {base}/logs` made the step pass on the verifier's own write even
    # when the actor never cleared anything — and a typoed verifier name in an
    # account-clearing step was indistinguishable from a real one.
    base_profile = _profile_base(pid)
    rest = await _get(client, f"{base_profile}/logs", params={"limit": 10})
    rows = common._readable_rows(rest)
    if rows is None:
        verdict = (
            f"{common.INDETERMINATE}: the logs read answered HTTP {common._resp_status(rest)!r} without a list body"
        )
        return _outcome(
            False,
            f"logs for profile {pid} not confirmed cleared ({verdict})",
            {"endpoint": f"GET {base_profile}/logs", "verified_cleared": False, "verdict": verdict},
        )
    cleared = not rows
    verdict = common.ABSENT if cleared else common.PRESENT
    return _outcome(
        cleared,
        f"logs for profile {pid} were not cleared ({verdict}: {len(rows)} log entries remain)",
        {
            "endpoint": f"GET {base_profile}/logs",
            "verified_cleared": cleared,
            "verdict": verdict,
            "entries": len(rows),
        },
    )


_LOG_CHECKS = {
    "logs_get": _logs_get_check,
    "logs_download": _logs_download_check,
    "logs_clear": _logs_clear_check,
}


async def _verify_log_steps(
    client: Any, _targets: Any, pid: str, step: Any, _verify_data: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    """logs_get / logs_download / logs_clear; ``_targets``/``_verify_data`` are unread."""
    check = _LOG_CHECKS.get(step.verify)
    if check is None:
        return _unknown_verifier(step.verify)
    return await check(client, pid)


_VERIFIER_FAMILIES = (
    (_PROFILE_CHECKS, _verify_profile_steps),
    (_SETTINGS_CHECKS, _verify_settings_steps),
    (_LIST_CHECKS, _verify_list_steps),
    (_REWRITE_CHECKS, _verify_rewrite_steps),
    (_PLOT_VERIFIERS, _verify_plot_step),
    (_LOG_CHECKS, _verify_log_steps),
)


async def verify_step(client: Any, targets: Any, pid: str, step: Any) -> tuple[str, str, str, dict[str, Any]]:
    """REST-verify one step. Returns (status, error, reason, rest_verification)."""
    verify_data = step.vdata
    if step.verify == "analytics":
        return await _verify_analytics_step(client, pid, verify_data)
    if step.verify == "tool_ok":
        # DoH resolution leaves no account state to read back, so REST cannot
        # decide this step at all. The server's call log does (see
        # _expected_call_ok): the lookup ran and answered.
        return ("passed", "", "", {"note": "read-only DoH lookup; verdict from the server call log"})
    for names, handler in _VERIFIER_FAMILIES:
        if step.verify in names:
            return await handler(client, targets, pid, step, verify_data)
    return _unknown_verifier(step.verify)
