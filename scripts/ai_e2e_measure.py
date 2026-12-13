"""Measuring half of the NextDNS MCP E2E harness: independent REST verification.

SPDX-License-Identifier: MIT

After the actor exits, the harness verifies what *actually* happened by
talking to the NextDNS REST API directly with the API key — independently of
the MCP path. This module holds the REST client (:class:`MeasureClient`), the
state checks built on it (profile gone/self-heal, stray sweep, created-id
proofs), and the harness-side profile lifecycle calls through a throwaway MCP
server (``_harness_provision_profile`` / ``_harness_delete_profile``). Split
out of ``ai_e2e_harness.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Mapping
from typing import Any, Self, cast

from scripts import ai_e2e_common as common
from scripts.ai_e2e_checklist import _endpoint
from scripts.ai_e2e_common import (
    ABSENT,
    INDETERMINATE,
    PRESENT,
    _content_texts,
    _unwrap_id,
)
from scripts.ai_e2e_config import (
    HarnessAbortError,
    HarnessConfig,
    _PaginationError,
    _profile_list_cursor,
    _ProfilePagination,
    child_server_env,
)
from scripts.ai_e2e_task import TaskTargets


class MeasureClient:
    """Talks to the NextDNS REST API directly to measure what the actor did.

    This is deliberately a *separate* transport from the actor's MCP path — the
    harness never re-uses the actor's tool responses to judge the outcome.
    """

    def __init__(self, api_key: str, api_base: str | None = None, plot_profile: str = "") -> None:
        self.api_key = api_key
        self.api_base = api_base or common.api_base()
        self.plot_profile = plot_profile
        self.http: Any = None

    async def __aenter__(self) -> Self:
        import httpx

        self.http = httpx.AsyncClient(
            base_url=self.api_base,
            headers={"X-Api-Key": self.api_key},
            timeout=30.0,
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        import contextlib

        with contextlib.suppress(Exception):
            if self.http is not None:
                await self.http.aclose()

    async def rest_request(self, method: str, path: str, json_body: Any = None, params: Any = None) -> Any:
        try:
            r = await self.http.request(method, path, json=json_body, params=params)
        except Exception as e:
            return {"status": None, "ok": False, "body": f"{type(e).__name__}: {e}"}
        body: Any
        try:
            body = r.json()
        except Exception:
            body = r.text
        return {"status": r.status_code, "ok": 200 <= r.status_code < 300, "body": body}

    async def rest_get(self, path: str, params: Any = None) -> Any:
        return await self.rest_request("GET", path, params=params)

    async def rest_post(self, path: str, json_body: Any = None) -> Any:
        return await self.rest_request("POST", path, json_body=json_body)

    async def rest_delete(self, path: str) -> Any:
        return await self.rest_request("DELETE", path)

    async def find_profile(self, name: str) -> dict[str, Any] | None:
        # Paginated like every other listing read: a one-page lookup missed a
        # profile that lived on page 2 and reported it absent.
        rows = await _all_profile_rows(self)
        if rows is None:
            return None
        return _profile_named(rows, name)


def _response_ok(resp: Any) -> bool:
    """Whether a REST answer came back ok."""
    return isinstance(resp, dict) and bool(resp.get("ok"))


def _response_data(payload: Any) -> Any:
    """The ``data`` object a REST answer carries, or None."""
    body = payload.get("body") if isinstance(payload, dict) else None
    return body.get("data") if isinstance(body, dict) else None


def _id_from_data(data: Any) -> str:
    return str(data["id"]) if isinstance(data, dict) and data.get("id") else ""


def _read_proves_absence(resp: Any) -> bool:
    """Only a 404 on the id says the profile is not there."""
    return isinstance(resp, dict) and resp.get("status") == 404


def _by_id_still_present(by_id: Any) -> bool:
    if not (isinstance(by_id, dict) and by_id.get("ok")):
        return False
    return bool(_id_from_data(_response_data(by_id)))


def _read_proves_nothing(by_id: Any, pid: str) -> str:
    status = by_id.get("status") if isinstance(by_id, dict) else by_id
    return f"{INDETERMINATE}: GET /profiles/{pid} answered HTTP {status!r}, which proves nothing"


async def _listed_profile_names(client: MeasureClient) -> set[str] | None:
    rows = await _all_profile_rows(client)
    if rows is None:
        return None
    return {str(row.get("name", "")) for row in rows if isinstance(row, dict)}


async def _listing_confirms_absent(client: MeasureClient, targets: TaskTargets) -> tuple[bool, str]:
    """The listing half of the absence proof."""
    # The listing half paginates too: a renamed profile living on page 2 used
    # to read as ABSENT after a by-id 404, confirming a deletion that never
    # happened.
    names = await _listed_profile_names(client)
    if names is None:
        return False, (
            f"{INDETERMINATE}: the profile listing failed or its pagination cycled, so neither name could be checked"
        )
    if targets.profile_name in names or targets.renamed_name in names:
        return False, PRESENT
    return True, ABSENT


async def _profile_gone(client: MeasureClient, pid: str, targets: TaskTargets) -> tuple[bool, str]:
    """Is the profile confirmed gone? Returns ``(gone, verdict)``.

    Absence needs proof, not a missing answer: only a 404 on the id, plus a
    readable listing that names neither the original nor the renamed name,
    says the profile is gone. A failed lookup (5xx, transport error) answers
    nothing about whether the profile exists, so it returns an indeterminate
    verdict instead of the ``True`` a failed read used to produce — which made
    a 503 read as a verified deletion.
    """
    by_id = await client.rest_get(f"/profiles/{pid}")
    if _by_id_still_present(by_id):
        return False, PRESENT
    # An ok answer that carried no id says nothing on its own, the same way a
    # 404 does: both leave the listing to settle it. Only an answer that is
    # neither — a 5xx, a transport failure — proves nothing at all.
    if not _response_ok(by_id) and not _read_proves_absence(by_id):
        return False, _read_proves_nothing(by_id, pid)
    return await _listing_confirms_absent(client, targets)


def _profile_named(rows: list[Any], name: str) -> dict[str, Any] | None:
    for row in rows:
        if isinstance(row, dict) and row.get("name") == name:
            return row
    return None


def _listing_cursor(page: Any) -> str | None:
    """The cursor this listing page asks to follow; raises when it is malformed."""
    body = page.get("body") if isinstance(page, dict) else None
    return _profile_list_cursor(cast("dict[str, Any]", body))


async def _profile_page(client: MeasureClient, cursor: str | None) -> tuple[list[Any], str | None] | None:
    """One listing page: ``(rows, next_cursor)``, or None when the page failed."""
    page = await client.rest_get("/profiles", params={"cursor": cursor} if cursor else None)
    page_rows = common._readable_rows(page)
    if page_rows is None:
        return None
    try:
        return page_rows, _listing_cursor(page)
    except HarnessAbortError:
        # A malformed cursor (present, not a non-empty string) is fatal to the
        # startup probe but only a failed page here: mid-run it must degrade to
        # "uncertain", not escape as a traceback that kills the run with no
        # report, and it must not read as the end of the listing.
        return None


async def _all_profile_rows(client: MeasureClient) -> list[Any] | None:
    """Every profile row on the account, following the listing cursor to its end.

    ``None`` when any page failed, the cursor repeated, the cursor was
    malformed, or the listing did not end within the shared page cap: one
    GET is only the first page, and a partial listing presented as the whole
    account misses names on later pages and reads a server-side cursor cycle
    as the end of the list. Callers must treat ``None`` as "account state
    uncertain" — no other failure mode escapes this function.
    """
    pagination = _ProfilePagination()
    try:
        while True:
            page = await _profile_page(client, pagination.cursor)
            if page is None:
                return None
            page_rows, next_cursor = page
            if pagination.advance(page_rows, next_cursor) is None:
                return pagination.rows
    except _PaginationError:
        # A repeated cursor is a cycle, not the end, and fresh unique cursors
        # forever are a runaway loop, not a huge account: fail closed rather
        # than return the rows gathered so far as if they were complete (and
        # rather than hang mid-step until the CI job timeout, with no report).
        return None


async def _all_profile_ids(client: MeasureClient) -> dict[str, str] | None:
    """Map every profile id currently on the account to its name.

    ``None`` when the listing failed or its pagination cycled: an empty mapping
    from a failed read used to look like an empty account, which handed the
    stray sweep every profile on it, and a partial map from a cursor cycle
    under-protected and under-deleted the same way. Callers must treat ``None``
    as "account state uncertain".
    """
    rows = await _all_profile_rows(client)
    if rows is None:
        return None
    out: dict[str, str] = {}
    for p in rows:
        if isinstance(p, dict) and p.get("id"):
            out[str(p["id"])] = str(p.get("name", ""))
    return out


def _never_delete_ids(env: Mapping[str, str] | None = None) -> set[str]:
    """Profile ids the stray sweep must never remove (protected + plot).

    Reads ``env`` (the run's effective child environment by default, or the
    ambient environment when omitted). Normalized exactly the way the server's
    ACL layer normalizes its ``NEXTDNS_PROTECTED_PROFILES``
    (``profile_access.normalized_profile_ids``: strip, lowercase, drop blanks) so
    an env var written with upper-case characters still matches the lower-case
    ids the profile listing and the sweep compare against - two normalizations
    would drift.
    """
    from nextdns_mcp.profile_access import normalized_profile_ids

    source = os.environ if env is None else env
    ids: set[str] = set()
    for var in ("NEXTDNS_PROTECTED_PROFILES", "NEXTDNS_PLOT_PROFILE"):
        ids |= normalized_profile_ids(source.get(var, ""))
    return ids


# Cap simultaneous `/analytics/status` probes to the same conservative fan-out
# the dashboard overview uses against the upstream API.
_PLOT_PROBE_CONCURRENCY = 4


async def _probe_plot_batch(client: MeasureClient, batch: list[str]) -> list[tuple[str, Any]]:
    probes = [client.rest_get(f"/profiles/{candidate}/analytics/status") for candidate in batch]
    results = await asyncio.gather(*probes, return_exceptions=True)
    return list(zip(batch, results, strict=True))


def _first_plot_hit(probes: list[tuple[str, Any]]) -> str:
    for candidate, probe in probes:
        if isinstance(probe, BaseException):
            raise probe
        if common._analytics_has_data(probe):
            return candidate
    return ""


async def _first_plot_candidate(client: MeasureClient, listing: dict[str, str], never: set[str]) -> str:
    """The first candidate id the read-only steps can get query data from.

    Probing one candidate at a time multiplied setup latency by the number of
    empty profiles on the account. Small bounded batches cut that latency
    while keeping upstream concurrency capped and preserving listing order:
    the first hit within the first batch that has data wins.
    """
    candidates = [candidate for candidate in listing if candidate.lower() not in never]
    for start in range(0, len(candidates), _PLOT_PROBE_CONCURRENCY):
        batch = candidates[start : start + _PLOT_PROBE_CONCURRENCY]
        if candidate := _first_plot_hit(await _probe_plot_batch(client, batch)):
            return candidate
    return ""


async def _ensure_plot_profile(
    client: MeasureClient,
    pid: str,
    env: Mapping[str, str] | None = None,
    auto_protected: frozenset[str] = frozenset(),
) -> tuple[str, str]:
    """Resolve the profile the read-only plot/log steps target.

    Returns ``(plot_profile, note)``. ``plot_profile`` is "" when one is
    already configured in ``env`` or when no candidate could be resolved;
    ``note`` explains a resolution or why none was possible. Process
    ``os.environ`` is never mutated.

    With NEXTDNS_PLOT_PROFILE unset those steps target the freshly created test
    profile, which by definition has no query history: every plot step skips as
    data-starved and the run silently measures nothing. So resolve the first
    readable profile that has data — the listing and probes are direct REST
    calls through ``MeasureClient``, not MCP calls through the child server,
    so server ACLs do not filter them; the explicit ``never`` exclusion set
    keeps the test profile and protected ids out of candidates — and return
    it so the caller can record it on run state/config (prompt routing, REST
    evidence, ``_never_delete_ids``).

    ``auto_protected`` is *only* the probe's delta (see
    ``_record_protected_rows``): ids the operator already protected are not in
    it and stay excluded. It is subtracted from the exclusion set because those
    ids are a write guard, not an operator's statement that a profile is
    off-limits to read, and the probe runs before this resolution — subtracting
    nothing would put every data-bearing profile on the exclusion list and
    leave no candidate at all.
    """
    source = os.environ if env is None else env
    if source.get("NEXTDNS_PLOT_PROFILE", "").strip():
        return "", ""
    listing = await _all_profile_ids(client)
    if listing is None:
        return "", (
            "NEXTDNS_PLOT_PROFILE is unset and the profile listing failed, so no fallback "
            "could be resolved; plot/log steps fall back to the empty test profile"
        )
    never = {pid.lower()} | (_never_delete_ids(source) - auto_protected)
    candidate = await _first_plot_candidate(client, listing, never)
    if not candidate:
        return "", (
            "NEXTDNS_PLOT_PROFILE is unset and no readable profile other than the test profile "
            "has query data; plot steps will skip as data-starved"
        )
    return candidate, _plot_profile_note(candidate, listing[candidate])


def _plot_profile_note(candidate: str, name: str) -> str:
    """The report note for an auto-selected plot profile."""
    return (
        f"NEXTDNS_PLOT_PROFILE was unset; plot/log steps use profile {candidate} "
        f"({name or 'unnamed'}), the first readable profile with query data"
    )


def _proven_created_id(found: dict[str, Any] | None, created_ids: set[str]) -> str:
    """Use a found profile only if this run holds a create receipt for that id.

    A name lookup answers "which profile answers to this name", never "which
    profile did this run create". The run-unique suffix narrows collisions but
    closes nothing: an operator pinning NEXTDNS_E2E_PROFILE_NAME, or the actor
    itself calling createProfile with the run's name, both produce a profile
    that answers the lookup with no receipt behind it. Only membership in
    created_ids - ids taken from createProfile answers this run performed -
    is proof, so an id that is not a member is refused here and never becomes
    the run's pid, never gets written to, and never gets deleted.
    """
    if not found:
        return ""
    pid = str(found.get("id", ""))
    return pid if pid in created_ids else ""


def _deletable_by_this_run(pid: str, created_ids: set[str]) -> bool:
    """Whether teardown may delete ``pid``: only ids with a this-run receipt."""
    return bool(pid) and pid in created_ids


def _created_id_from_record(record: dict[str, Any]) -> str:
    # The dedicated evidence column is lifted before result bounding, so a
    # create receipt survives even when the result projection was truncated.
    evidence = record.get("evidence")
    if isinstance(evidence, dict) and evidence.get("created_id"):
        return str(evidence["created_id"])
    try:
        payload = json.loads(str(record.get("result") or ""))
    except (ValueError, TypeError):
        return ""
    return _unwrap_id(payload)


def _is_create_receipt(record: dict[str, Any], created_endpoint: str) -> bool:
    return str(record.get("endpoint", "")) == created_endpoint and bool(record.get("ok"))


def _created_ids_from_records(records: list[dict[str, Any]]) -> set[str]:
    """Profile ids this run's server records PROVE were created here.

    A successful ``createProfile`` (POST /profiles) row carries the new id in
    its answer — the server's own receipt, not a guess from a before/after
    diff of the account. A diff-based sweep deleted anything that appeared
    during the run, which made a concurrent user's or another run's profile a
    deletion target; a receipt only exists for a create this run performed.
    """
    created_endpoint = _endpoint("createProfile")
    ids: set[str] = set()
    for record in records:
        if not _is_create_receipt(record, created_endpoint):
            continue
        if pid := _created_id_from_record(record):
            ids.add(pid)
    return ids


def _sweep_candidate(pid: str, keep_lower: set[str], protected: set[str]) -> bool:
    return bool(pid) and pid.lower() not in keep_lower and pid.lower() not in protected


def _doomed_strays(created: set[str], keep: set[str], env: Mapping[str, str] | None = None) -> list[str]:
    """This run's receipted ids that are neither kept nor never-deletable."""
    protected = _never_delete_ids(env)
    keep_lower = {k.lower() for k in keep}
    return sorted(pid for pid in created if _sweep_candidate(pid, keep_lower, protected))


async def _remove_stray(client: MeasureClient, stray: str, current: dict[str, str]) -> None:
    if stray not in current:
        return
    _progress(f"stray sweep: removing profile {stray} ({current[stray]!r}) created during the run")
    await client.rest_delete(f"/profiles/{stray}")


async def _sweep_stray_profiles(
    client: MeasureClient, created: set[str], keep: set[str], env: Mapping[str, str] | None = None
) -> str:
    """Delete profiles this run created beyond the test profile; returns a note.

    A model asked to create a profile sometimes creates several (a failed
    run left a stray 'new-profile' behind), and strays accumulate in a real
    account across runs. Only ids with a createProfile receipt from THIS run
    are candidates — never anything that merely appeared during it, which an
    unrelated user or a parallel run could have created — and the sweep reads
    the account first: if the listing itself fails, account state is uncertain
    and nothing is deleted, with the reason surfaced in the report.
    """
    doomed = _doomed_strays(created, keep, env)
    if not doomed:
        return ""
    current = await _all_profile_ids(client)
    if current is None:
        return (
            "stray sweep skipped: the profile listing failed, so account state is uncertain and "
            f"nothing was deleted (run-created profiles still present: {', '.join(doomed)})"
        )
    for stray in doomed:
        await _remove_stray(client, stray, current)
    return ""


def _self_heal_outcome(pid: str, created: Any) -> str:
    # No adopt-by-name fallback: a create whose response carried no id has no
    # proof of what (if anything) it produced, and a profile answering to the
    # run's name could belong to anything. Only an ok create is a receipt: an
    # error answer that happens to carry data.id names a profile this run did
    # not make, and adopting it hands teardown a deletion it never earned.
    # Failing the self-heal honestly is the fail-closed answer; the run reports
    # the 404 cascade rather than writing to - and later deleting - a profile it
    # never proved it made.
    new_id = _id_from_data(_response_data(created)) if _response_ok(created) else ""
    if new_id:
        _progress(f"self-heal: test profile {pid} was deleted mid-run; recreated as {new_id}")
        return new_id
    _progress(f"self-heal FAILED: could not recreate test profile {pid} ({created!r})")
    return ""


async def _self_heal_profile(client: MeasureClient, pid: str, targets: TaskTargets) -> str:
    """Recreate the test profile via REST if the actor deleted it mid-run.

    A step prompt like "remove this entry from the denylist" can be misread as
    "delete the profile", and deleteProfile really does delete it —
    every later step then fails on 404s and the report measures a cascade, not
    the model's capability. The harness owns the profile lifecycle (the actor
    is told cleanup is harness-owned), so recreating it here is test
    scheduling, not an environment change: the prompts and the MCP server stay
    exactly as the actor sees them. The profile is recreated under its
    RENAMED name because every post-rename step verifies against that name.

    Returns the (possibly new) profile id, or "" if recreation failed.

    Recreation requires CONFIRMED deletion: a 404 on the profile read. A
    failed read that does not say 404 - a 5xx, a transport failure, a
    malformed answer - is indeterminate: the profile may well exist, and
    POSTing a duplicate on that guess would both pollute the account and
    hand the run a second profile it must not delete. Indeterminate reads
    leave the run on the original id and let later steps report honestly.
    """
    if not pid:
        return pid
    resp = await client.rest_get(f"/profiles/{pid}")
    if _response_ok(resp):
        return pid
    if not _read_proves_absence(resp):
        _progress(f"self-heal: read of test profile {pid} was indeterminate ({resp!r}); not recreating on a guess")
        return pid
    created = await client.rest_post("/profiles", {"name": targets.renamed_name})
    return _self_heal_outcome(pid, created)


def _mcp_transport(config: HarnessConfig) -> Any:
    from fastmcp.client.transports import StdioTransport

    server = config.server
    return StdioTransport(
        command=str(server["command"]),
        args=[str(a) for a in server.get("args", [])],
        # The launch environment, not the serialized one: a stdio child has no
        # config loader, so the {env:...} references (and a config-declared
        # literal key) are expanded here, and the NEXTDNS_API_KEY_FILE
        # suppression applies as it does for the probe and the measuring client.
        # One rule for every child server, so createProfile/deleteProfile for a
        # targeted run cannot authenticate as another account.
        env=child_server_env(server, config),
        cwd=str(server["cwd"]) if server.get("cwd") else None,
    )


def _mcp_result_data(res: Any) -> Any:
    data = getattr(res, "data", None)
    if data is None:
        data = getattr(res, "structured_content", None)
    return data


def _mcp_result_error(res: Any, data: Any, text: str) -> str:
    error = text or "tool call failed" if getattr(res, "is_error", False) else ""
    if isinstance(data, dict) and data.get("error"):
        return str(data["error"])
    return error


def _mcp_verdict(res: Any) -> dict[str, Any]:
    data = _mcp_result_data(res)
    error = _mcp_result_error(res, data, "".join(_content_texts(res)))
    return {"ok": not error, "data": data, "error": error}


async def _mcp_call(config: HarnessConfig, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call one tool on the configured MCP server as an ordinary MCP client.

    Only used for harness-owned lifecycle work: provisioning and tearing down
    the test profile of a targeted run, which the actor is never asked to do.
    Going through the MCP tool rather than the REST side-channel keeps the
    server's own ACLs, argument coercion and error contract in the loop, so the
    harness creates exactly the profile the actor could create. The server is
    launched from the same ``server`` spec the actor's ``opencode.json`` gets,
    so the ACL and tool-search environment is identical.
    """
    from fastmcp import Client

    async with Client(_mcp_transport(config)) as client:
        res = await client.call_tool(tool, arguments)
    return _mcp_verdict(res)


def _profile_lifecycle_call(action: str, pid: str = "", name: str = "") -> tuple[str, dict[str, Any], str]:
    """The call the harness makes for a profile action it owns.

    Creating and deleting the test profile goes through the MCP server, not
    straight to the API, so the server's read/write ACLs apply to the harness's
    own bookkeeping too. The action names the endpoint tool that performs it:
    ``createProfile`` and ``deleteProfile``. Returns (tool, arguments, label).
    """
    if action == "create":
        return "createProfile", {"name": name}, "createProfile"
    return "deleteProfile", {"profile_id": pid}, "deleteProfile"


def _provisioned_profile_id(data: Any) -> str:
    body = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
    return str(body.get("id", "")) if isinstance(body, dict) else ""


async def _harness_provision_profile(config: HarnessConfig, targets: TaskTargets) -> tuple[str, str]:
    """Create the test profile through the MCP tool; returns (profile_id, note).

    A targeted run that starts after ``profiles.create`` still needs a profile
    for every later step to act on, and the harness owns that profile either
    way, so it creates it the way the server exposes it.
    """
    tool, arguments, label = _profile_lifecycle_call("create", name=targets.profile_name)
    res = await _mcp_call(config, tool, arguments)
    data = res.get("data")
    pid = _provisioned_profile_id(data)
    if not pid:
        return "", f"FAILED: {label} returned {res.get('error') or data!r}"
    return pid, f"test profile {targets.profile_name!r} provisioned by the harness via {label}"


async def _harness_delete_profile(config: HarnessConfig, pid: str) -> str:
    """Delete the test profile through the MCP tool; returns an error string."""
    tool, arguments, _label = _profile_lifecycle_call("delete", pid=pid)
    res = await _mcp_call(config, tool, arguments)
    return str(res.get("error") or "")


def _progress(msg: str) -> None:
    """Live progress feedback on stderr (never pollutes the JSONL report)."""
    print(f"[e2e] {msg}", file=sys.stderr, flush=True)
