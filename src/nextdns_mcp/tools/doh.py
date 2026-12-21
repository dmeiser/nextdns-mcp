"""Implement the composite ``dohLookup`` tool and its dedicated DoH transport.

SPDX-License-Identifier: MIT

The read gate is checked before resolution and again at send time against one
environment snapshot (issue #179). ADR 0001 records why this composite bypasses
the REST access-controlled client. The published wrapper forwards every
argument to ``_dohLookup_impl`` by keyword; ``doh_lookup`` is the send-time gate
used directly by access-control tests.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlencode

import httpx

from ..client import log_safe_error
from ..coercion import OptionalProfileId
from ..config import (
    ProfileAccessControl,
    ServerConfig,
    get_doh_max_response_bytes,
    load_profile_access_control,
)
from ..constants import DNS_STATUS_CODES, VALID_DNS_RECORD_TYPES, escape_control_chars
from ..errors import ErrorCode, NextDNSResponseTooLargeError, StateOwnershipError, error_payload, http_error_payload
from ..state import LazyAsyncClientOwner, current_server_config, publish_owner, resolve_http_timeout, resolve_owner
from ..transport import access_denied_payload, stream_response_capped
from ..utils import resolve_default_profile

logger = logging.getLogger(__name__)


def _create_doh_client(config: ServerConfig | None) -> httpx.AsyncClient:
    """Build a DoH client from an owner's snapshot, or the process environment when it has none."""
    return httpx.AsyncClient(timeout=resolve_http_timeout(config))


class DohClientOwner(LazyAsyncClientOwner[httpx.AsyncClient]):
    """Owns one persistent DoH HTTP client for one explicit lifetime.

    Explicit owner for the client state that used to live in the module-global
    ``_doh_client`` singleton. The client is created lazily on first use and
    reused until :meth:`aclose`, and two owners in one process never share a
    client, so one owner's shutdown cannot close another owner's connections.
    An existing client may be adopted (``DohClientOwner(client)``) - the owner
    owns it from then on, including closing it.
    """

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        config: ServerConfig | None = None,
    ) -> None:
        super().__init__(_create_doh_client, config, client)


doh_client_owner: ContextVar[DohClientOwner | None] = ContextVar("nextdns_doh_client_owner", default=None)


def current_doh_client_owner() -> DohClientOwner:
    """Return the owner of the DoH client state for the current context.

    Resolution order: an owner published with :func:`doh_client_owned`, then
    the resources of the FastMCP server serving this request, then the
    resources of the server lifespan this task runs in.

    Raises:
        StateOwnershipError: When no owner is active. Code reached outside a
            server lifespan must publish one with :func:`doh_client_owned`.
    """
    owner = resolve_owner(
        doh_client_owner,
        lambda resources: resources.doh_client,
        lambda: StateOwnershipError(
            "No DoH client owner is active in this context. Server code runs inside a server "
            "lifespan, which publishes one; standalone callers must wrap the work in "
            "`with doh_module.doh_client_owned(doh_module.DohClientOwner()):`."
        ),
    )
    return owner


@contextmanager
def doh_client_owned(owner: DohClientOwner) -> Iterator[DohClientOwner]:
    """Publish ``owner`` as the current context's DoH client owner for the block."""
    with publish_owner(doh_client_owner, owner) as published:
        yield published


async def close_doh_client() -> None:
    """Close the current owner's DoH client if one exists and reset it.

    Subsequent calls to the owner's ``get`` will construct a fresh client,
    picking up any updated configuration (such as ``NEXTDNS_HTTP_TIMEOUT``).
    """
    await current_doh_client_owner().aclose()


def _normalize_and_validate_record_type(record_type: str) -> tuple[bool, str]:
    """Validate DNS record type.

    Returns:
        Tuple of (is_valid, record_type_upper)
    """
    record_type_upper = record_type.upper()
    is_valid = record_type_upper in VALID_DNS_RECORD_TYPES
    return is_valid, record_type_upper


def _build_doh_metadata(
    profile_id: str, domain: str, record_type: str, doh_url: str, status: int | None
) -> dict[str, Any]:
    """Build metadata for DoH response."""
    metadata: dict[str, Any] = {
        "profile_id": profile_id,
        "query_domain": domain,
        "query_type": record_type,
        "doh_endpoint": f"{doh_url}?{urlencode({'name': domain, 'type': record_type})}",
    }

    if status is not None:
        status_desc = DNS_STATUS_CODES.get(status, f"Unknown status code: {status}")
        metadata["status_description"] = status_desc

    return metadata


def _read_denied(target_profile: str) -> dict[str, Any]:
    """Build the read-access-denied payload for a profile.

    Goes through the transport's shared denial builder, so a DoH-gate denial
    has the same shape (typed code, reason, profile id, nominal 403) as a
    denial from the ACL layer - the caller branches on one contract, not two.
    """
    logger.warning("Read access denied for profile: %s", escape_control_chars(target_profile))
    return access_denied_payload(
        ErrorCode.READ_ACCESS_DENIED,
        f"Read access denied for profile: {target_profile}",
        target_profile,
    )


def _current_doh_max_response_bytes() -> int:
    """The DoH ceiling for this call: the serving server's snapshot if one exists."""
    config = current_server_config()
    return get_doh_max_response_bytes() if config is None else config.doh_max_response_bytes


def _doh_success_payload(
    target_profile: str, domain: str, record_type: str, doh_url: str, result: dict[str, Any]
) -> dict[str, Any]:
    """Wrap a decoded DoH answer with its lookup metadata."""
    metadata = _build_doh_metadata(target_profile, domain, record_type, doh_url, result.get("Status"))
    if result.get("Status") is not None:
        logger.debug(f"DoH lookup result: {domain} -> {metadata['status_description']}")
    return {"data": result, "_metadata": metadata}


async def doh_lookup(
    doh_url: str, domain: str, record_type: str, target_profile: str, access: ProfileAccessControl
) -> dict[str, Any]:
    """Execute DoH query and return result with metadata.

    The read gate is enforced here, on the function that actually sends the
    query, against the caller's request snapshot. The decision to query
    upstream and the query itself are therefore always authorized by the same
    environment values, even if the environment changes while the request is
    in flight (issue #179).
    """
    if not access.can_read(target_profile):
        return _read_denied(target_profile)

    params = {"name": domain, "type": record_type}
    headers = {"accept": "application/dns-json"}

    client = current_doh_client_owner().get()
    max_response_bytes = _current_doh_max_response_bytes()
    try:
        response = await stream_response_capped(
            client, "GET", doh_url, params=params, headers=headers, max_response_bytes=max_response_bytes
        )
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return _doh_success_payload(target_profile, domain, record_type, doh_url, result)
    except NextDNSResponseTooLargeError as e:
        logger.warning("DoH response exceeded ceiling for profile %s", escape_control_chars(target_profile))
        return error_payload(
            ErrorCode.RESPONSE_TOO_LARGE,
            str(e),
            max_response_bytes=e.max_response_bytes,
            profile_id=target_profile,
            domain=domain,
            type=record_type,
        )
    except httpx.HTTPError as e:
        logger.error(f"HTTP error during DoH lookup: {log_safe_error(e)}")
        logger.debug("HTTP error during DoH lookup for %s", domain)
        payload = http_error_payload(f"HTTP error during DoH lookup: {e!s}", e, fallback_code=ErrorCode.HTTP_ERROR)
        payload.update(profile_id=target_profile, domain=domain, type=record_type)
        return payload
    except Exception as e:
        logger.error(f"Unexpected error during DoH lookup: {log_safe_error(e)}")
        logger.debug("Unexpected error during DoH lookup for %s", domain)
        return error_payload(
            ErrorCode.INTERNAL_ERROR,
            f"Unexpected error during DoH lookup: {e!s}",
            profile_id=target_profile,
            domain=domain,
            type=record_type,
        )


async def _dohLookup_impl(domain: str, profile_id: OptionalProfileId = None, record_type: str = "A") -> dict[str, Any]:
    """Implementation of DoH lookup functionality.

    See dohLookup() for full documentation.
    """
    resolved = resolve_default_profile(profile_id)
    if resolved[1] is not None:
        return resolved[1]
    target_profile = resolved[0]

    access = load_profile_access_control()
    if not access.can_read(target_profile):
        return _read_denied(target_profile)

    if not domain.strip():
        return error_payload(ErrorCode.INVALID_ARGUMENT, "Domain must not be blank.", domain=domain)

    is_valid, record_type_upper = _normalize_and_validate_record_type(record_type)
    if not is_valid:
        logger.warning("Invalid DNS record type requested: %s", escape_control_chars(record_type))
        return error_payload(
            ErrorCode.INVALID_RECORD_TYPE,
            f"Invalid record type: {record_type}",
            valid_types=VALID_DNS_RECORD_TYPES,
        )

    doh_url = f"https://dns.nextdns.io/{target_profile}/dns-query"
    # Query names are sensitive, so the domain stays at DEBUG; INFO records
    # only that a lookup ran.
    logger.info(
        "DoH lookup (%s) via profile %s",
        escape_control_chars(record_type_upper),
        escape_control_chars(target_profile),
    )
    logger.debug("DoH lookup: %s (%s) via profile %s", domain, record_type_upper, target_profile)
    return await doh_lookup(doh_url, domain, record_type_upper, target_profile, access)


async def dohLookup(domain: str, profile_id: OptionalProfileId = None, record_type: str = "A") -> dict[str, Any]:
    """Perform a DNS-over-HTTPS lookup using a NextDNS profile.

    Args:
        domain: The domain name to look up (e.g., "adwords.google.com")
        profile_id: NextDNS profile ID. If not provided, uses NEXTDNS_DEFAULT_PROFILE.
        record_type: DNS record type to query (default "A").

    Returns:
        dict: Wrapper with the raw DNS response under ``data`` and lookup
        context under ``_metadata``, so the metadata can never collide with
        a DNS answer whose name is literally ``_metadata``.
    """
    return await _dohLookup_impl(domain=domain, profile_id=profile_id, record_type=record_type)
