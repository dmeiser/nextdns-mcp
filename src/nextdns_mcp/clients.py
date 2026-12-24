"""HTTP clients with profile access control and lazy per-owner client lifecycle.

SPDX-License-Identifier: MIT
"""

import asyncio
import functools
import logging
import re
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from types import TracebackType
from typing import Any, Protocol, Self

import httpx

from .config import (
    ConfigurationError,
    ProfileAccessControl,
    ServerConfig,
    get_api_base,
    get_api_key,
    get_http_timeout,
    load_profile_access_control,
    publish_owner,
    resolve_owner,
)
from .constants import LOOPBACK_HOSTS, SAFE_PROFILE_ID_PATTERN, escape_control_chars, is_write_operation
from .errors import ErrorCode, MissingApiKeyError, StateOwnershipError, error_payload
from .utils import await_uninterruptibly

logger = logging.getLogger(__name__)

ALLOWED_DESTINATION_HOSTS = frozenset({"api.nextdns.io", "dns.nextdns.io"})


def _normalized_host(host: str | None) -> str:
    """Return a comparable form of a host: lowercased, without a trailing dot."""
    return (host or "").strip().rstrip(".").lower()


def _configured_destination_base() -> str:
    """Return the configured API base as it stands at this moment.

    A client calls this once, at construction, and keeps the value, so its
    destination allowance cannot move under it later: NEXTDNS_API_BASE is
    resolved per client, at creation (config.get_api_base()), and the base a
    client actually sends relative requests to is that same value.

    An invalid (non-https) NEXTDNS_API_BASE yields ``""`` rather than raising:
    the client factory refuses that configuration before building anything, and
    a client constructed by hand then simply gains no configured host, so its
    requests are judged against the built-in allow-list alone. A rejected value
    never widens the list.
    """
    try:
        return get_api_base()
    except ConfigurationError:
        return ""


@functools.lru_cache(maxsize=16)
def _allowed_destination_hosts(configured_base: str = "") -> frozenset[str]:
    """Return every host a request may be sent to, for one configured base.

    See :data:`ALLOWED_DESTINATION_HOSTS` for the NextDNS endpoints and
    :data:`LOOPBACK_HOSTS` for the local test-double allowance. The third entry
    is the host of ``configured_base`` - the API base the requesting client
    resolved when it was created - so a self-hosted/proxy deployment needs no
    second configuration mechanism.

    Passing the client's own value rather than re-reading the environment per
    request is what keeps the guard and the base from drifting apart across the
    reset boundary: a client kept alive while the environment names a new base
    keeps sending relative requests to its old host, and it must keep being
    allowed to reach that host; a client created after the change uses and is
    allowed to reach the new one. A client aimed at a base that was never the
    configured one gains no allowance (issue #262).

    The answer only changes when ``configured_base`` does, so it is memoized
    per base, bounded to the most recent sixteen bases.
    """
    hosts = set(ALLOWED_DESTINATION_HOSTS) | set(LOOPBACK_HOSTS)
    configured = _normalized_host(httpx.URL(str(configured_base)).host) if configured_base else ""
    if configured:
        hosts.add(configured)
    return frozenset(hosts)


def redacted(url: str) -> str:
    """Return the URL with any query string removed (issue #139).

    Query strings can carry sensitive data (DNS search terms, device IDs, cursor
    tokens), so every log site that runs at INFO or above must use this helper
    instead of the raw URL. Use the full URL only at DEBUG.

    The remaining path is escaped too: a caller can put CR/LF or an ANSI escape
    in a profile id, and removing only the query would still let one record
    print as several lines or move the operator's terminal (issue #767).
    """
    return escape_control_chars(str(url).split("?", 1)[0])


def log_safe_error(error: Exception) -> str:
    """Return exception text that is safe to log at INFO or above (issue #139).

    httpx builds ``HTTPStatusError`` messages from the fully merged request
    URL, so only the status is logged for those. Every other message keeps its
    wording but goes through :func:`redacted`, because an exception raised by
    the ACL layer names the URL the caller asked for verbatim. The exception
    itself is never rewritten: the caller still receives the full text.
    The status branch escapes the reason phrase as well: it comes from the
    upstream response line, not from a value this server controls.
    """
    if isinstance(error, httpx.HTTPStatusError):
        return escape_control_chars(f"{error.response.status_code} {error.response.reason_phrase}")
    return redacted(str(error))


_PROFILE_PREFIX = re.compile(r"^/profiles/([^/]+)(?:/|$)", re.IGNORECASE)
_PROFILE_ROOT = re.compile(r"^/profiles/", re.IGNORECASE)


def _parse_request_url(url: Any) -> httpx.URL | None:
    """Parse a request URL once, or None when httpx cannot parse it.

    The parse failure is the fail-closed shape of _authorize() (issue #747):
    an unparseable URL has no classifiable path and no destination host, so
    both halves of the authorization deny it without raising.
    """
    try:
        return httpx.URL(str(url))
    except httpx.InvalidURL:
        return None


def _relative_request_path(parsed: httpx.URL | None) -> str | None:
    """Return the path of a relative, parseable request URL, or None.

    ``parsed`` is the request URL already parsed by :func:`_parse_request_url`
    (None when httpx could not parse it at all).

    None means the request cannot be classified against the profile ACL: an
    absolute or authority-bearing URL ("https://host/...", "//host/...") targets
    a different host, and a URL httpx cannot parse (a control character such as
    a decoded "%0a", an invalid port, a broken percent-escape) has no path at
    all. Both are the fail-closed shape in _authorize(); the parse error in
    particular must not escape as an unhandled INTERNAL_ERROR (issue #747).

    Note httpx percent-decodes the path while parsing, so the returned path is
    what the ACL must judge: "/profiles/abc123%0a/settings" arrives here as
    "/profiles/abc123\\n/settings".
    """
    if parsed is None:
        return None
    if parsed.is_absolute_url or parsed.scheme or parsed.host:
        return None
    return parsed.path


def _normalized_request_path(parsed: httpx.URL | None) -> str | None:
    """Return the canonical request path with a guaranteed leading slash.

    Relative paths are resolved the same way httpx joins them against the API
    base URL: a path without a leading "/" is treated as rooted at the base
    (e.g. "profiles/abc123" -> "/profiles/abc123"). Returns None whenever
    :func:`_relative_request_path` reports no classifiable path, or when the
    path contains a "." segment or any ".." sequence (literal or
    percent-encoded, which httpx decodes while parsing): httpx resolves
    dot-segments when joining the base URL, and upstream handling of
    ambiguous suffixes such as "..;" is not guaranteed, so normalizing or
    forwarding them would let the ACL judge a different target than the one
    sent upstream.
    """
    path = _relative_request_path(parsed)
    if path is None:
        return None
    if not path.startswith("/"):
        path = "/" + path
    if ".." in path or "/./" in (path + "/"):
        return None
    return path


def _extract_profile_id_from_path(path: str | None) -> str | None:
    """Extract a safe profile_id from a canonical request path."""
    if path is None:
        return None

    match = _PROFILE_PREFIX.match(path)
    if match:
        profile_id = match.group(1)
        if SAFE_PROFILE_ID_PATTERN.match(profile_id):
            return profile_id
    return None


def extract_profile_id_from_url(url: str) -> str | None:
    """Extract profile_id from a URL path.

    Args:
        url: The URL path (e.g., "/profiles/abc123/settings")

    Returns:
        The profile_id if found and safe, None otherwise. Traversal payloads
        and absolute URLs are rejected (returns None) so callers can fail
        closed instead of silently skipping the access check.
    """
    return _extract_profile_id_from_path(_normalized_request_path(_parse_request_url(url)))


class AccessDeniedError(Exception):
    """Raised when the profile access-control layer denies a request (issue #178).

    Carries the ACL denial reason as its message plus the typed error ``code``
    (``read_access_denied`` / ``write_access_denied`` / ``access_denied``) and
    the denied ``profile_id`` ("" for collection endpoints). This replaces the
    synthetic 403 ``httpx.Response`` the ACL used to return, which had no
    transport or stream and made an ACL denial indistinguishable from a real
    upstream 403.

    ``payload`` is set only for a refusal whose caller-facing shape predates the
    typed 403 denial (the collection-create refusal): the transport passes it
    through, so the ACL layer owns both the decision and its exact contract.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = ErrorCode.ACCESS_DENIED,
        profile_id: str = "",
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.profile_id = profile_id
        self.message = message
        self.payload = payload


def _is_unclassifiable_profiles_path(path: str) -> bool:
    """Return True when a /profiles/... path names no safe, spec-shaped profile id.

    Classification is case-insensitive, so ``/PROFILES/def456/settings`` is
    treated exactly like ``/profiles/def456/settings``. Case-sensitive matching
    left the case variant with no extracted profile id *and* no unclassifiable
    verdict, so it fell through to the collection checks, which enforce only
    the global any_readable/any_writable gates and never per-profile
    membership, silently bypassing the profile ACL (issue #285).

    Called from ``_unmatchable_profile_url``, itself part of the single
    ``_authorize()`` decision point that both ``request()`` and ``stream()``
    go through, so the two entry points cannot diverge again. A missing path is
    not classified here: ``_unmatchable_profile_url`` denies it before this is
    reached, so ``path`` is always a real normalized path.
    """
    return _PROFILE_ROOT.search(path.rstrip("/")) is not None


def _is_profiles_collection_path(path: str) -> bool:
    """Return True only for the canonical ``/profiles`` or ``/profiles/`` collection root."""
    return path.lower() in ("/profiles", "/profiles/")


def _unmatchable_profile_url(request_path: str | None) -> bool:
    """True when a request cannot be classified against the profile ACL.

    An absolute/authority-bearing URL or a dot-segment path (no canonical
    path), a /profiles path that names something after the prefix but carries
    no safe, extractable profile id (e.g. /profiles/abc.def/settings), or any
    non-canonical collection path (e.g. /profiles;x/...) cannot be matched
    to a profile or the collection root, so _authorize denies it outright.
    """
    if request_path is None:
        return True
    if _is_unclassifiable_profiles_path(request_path):
        return True
    return not _is_profiles_collection_path(request_path)


_HTTP_SCHEMES = frozenset({"http", "https"})


class _NoParsedUrl:
    """Sentinel: the caller has no already-parsed copy of the request URL."""


_NO_PARSED_URL = _NoParsedUrl()


def _outgoing_destination(
    client: httpx.AsyncClient, method: str, url: Any, parsed: httpx.URL | None
) -> tuple[str, str]:
    """Return the ``(host, scheme)`` of the request ``client`` will actually send.

    ``parsed`` is the request URL already parsed by :func:`_parse_request_url`
    (None when httpx could not parse it at all). Building the request with the
    client's own ``build_request`` resolves relative and authority-bearing URLs
    (such as ``//host/path``) exactly as the send path does. A URL that supplies
    any other scheme is reported with that scheme even though httpx would merge
    its path onto the base, so the guard refuses it instead of silently
    rewriting it (issue #969). An empty host, or a URL httpx cannot parse or
    merge at all, yields ``("", "")`` so the caller fails closed (issue #747):
    a merge failure that httpx raises only while joining the base is still a
    denial here, never an unhandled transport error.
    """
    if parsed is None:
        return "", ""
    if parsed.scheme and parsed.scheme not in _HTTP_SCHEMES:
        return _normalized_host(parsed.host), parsed.scheme
    try:
        outgoing = client.build_request(method, url).url
    except httpx.InvalidURL:
        return "", ""
    return _normalized_host(outgoing.host), outgoing.scheme


def _is_allowed_scheme(host: str, scheme: str) -> bool:
    """Return True for https to any host, or plain http only to a loopback test double."""
    if scheme == "https":
        return True
    return scheme == "http" and host in LOOPBACK_HOSTS


def _refusal_message(host: str, scheme: str) -> str:
    """Name why a destination was refused, without quoting the URL or any credential."""
    if not host:
        return "Blocked request with no destination host"
    if not _is_allowed_scheme(host, scheme):
        return f"Blocked request to {host} over scheme {scheme or 'none'}: only https is approved outside loopback"
    return f"Blocked request to non-NextDNS host: {host}"


def _check_destination(
    client: httpx.AsyncClient,
    method: str,
    url: Any,
    configured_base: str = "",
    parsed: httpx.URL | _NoParsedUrl | None = _NO_PARSED_URL,
) -> None:
    """Refuse a request whose outgoing destination host or scheme is not approved.

    Runs before the request is sent, so nothing leaves the process and the
    X-Api-Key header is never transmitted in cleartext. Only ``https`` may
    reach a non-loopback host, and an empty host, empty scheme, or
    non-``http(s)`` scheme is refused. The message names the host or scheme
    cause only - never the URL (which may hold query-string PII) and never
    any credential. ``configured_base`` is the API base this client resolved
    when it was created; see :func:`_allowed_destination_hosts` for why it is
    passed in rather than re-read here. ``parsed`` is the request URL the caller
    already parsed for its own checks, reused here; it is parsed here only for a
    caller that has no copy to hand over, so an unparseable URL is parsed once
    and denied without a second attempt.
    """
    if isinstance(parsed, _NoParsedUrl):
        parsed = _parse_request_url(url)
    host, scheme = _outgoing_destination(client, method, url, parsed)
    if host and _is_allowed_scheme(host, scheme) and host in _allowed_destination_hosts(configured_base):
        return

    error_msg = _refusal_message(host, scheme)
    logger.warning(error_msg)
    raise AccessDeniedError(error_msg, code=ErrorCode.ACCESS_DENIED)


class _WrappedHttpxClient:
    """Shared surface of the wrappers that compose a private ``httpx.AsyncClient`` (issue #804).

    Both wrappers - :class:`AccessControlledClient` and :class:`RawProbeTransport` -
    hold the real client privately and forward the same read-only views of it;
    keeping the forwarding here is what stops the two copies from drifting.
    Each wrapper keeps its own exposed extras and its own request checks.
    """

    def __init__(self, client: httpx.AsyncClient, configured_base: str | None = None) -> None:
        self._client = client
        self._configured_base = _configured_destination_base() if configured_base is None else configured_base

    async def __aenter__(self) -> Self:
        await self._client.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._client.__aexit__(exc_type, exc_value, traceback)

    async def aclose(self) -> None:
        """Close the wrapped httpx client."""
        await self._client.aclose()

    @property
    def base_url(self) -> httpx.URL:
        """The base URL the wrapped client resolves relative requests against."""
        return self._client.base_url

    @property
    def headers(self) -> httpx.Headers:
        """The client-level default headers, including the X-Api-Key credential."""
        return self._client.headers

    @property
    def is_closed(self) -> bool:
        """Whether the wrapped client has been closed."""
        return self._client.is_closed


class AccessControlledClient(_WrappedHttpxClient):
    """HTTP client that enforces profile access control (issue #639).

    Composition wrapper around a private ``httpx.AsyncClient`` — the ACL
    client used to subclass the concrete httpx class, which leaked the
    base's whole public transport surface (``send``, ``build_request``, ...)
    past the ACL door. Here the wrapped client is private, and the only ways
    to move a request through this class are :meth:`request` and
    :meth:`stream` plus the method conveniences built on ``request()``;
    every one of them runs the single :meth:`_authorize` decision, so the
    ACL is the one doorway rather than an inheritance-narrowed one.
    """

    def __init__(
        self,
        *,
        base_url: str | httpx.URL | None = None,
        headers: dict[str, str] | None = None,
        timeout: Any = None,
        transport: Any = None,
        follow_redirects: bool = False,
        configured_base: str | None = None,
        acl_resolver: Callable[[], ProfileAccessControl] | None = None,
    ) -> None:
        kwargs: dict[str, Any] = {"headers": headers, "follow_redirects": follow_redirects}
        if base_url is not None:
            kwargs["base_url"] = base_url
        if timeout is not None:
            kwargs["timeout"] = timeout
        if transport is not None:
            kwargs["transport"] = transport
        super().__init__(httpx.AsyncClient(**kwargs), configured_base)
        self._acl_resolver = acl_resolver

    @property
    def timeout(self) -> httpx.Timeout:
        """The configured request timeout."""
        return self._client.timeout

    @property
    def follow_redirects(self) -> bool:
        """Whether the wrapped client follows redirects (always False here)."""
        return self._client.follow_redirects

    def _check_write_access(self, profile_id: str, access: ProfileAccessControl) -> None:
        """Check write access against the request snapshot; raise AccessDeniedError if denied."""
        if access.can_write(profile_id):
            return

        if access.read_only:
            error_msg = "Write operation denied: server is in read-only mode"
        elif profile_id.lower() in access.protected:
            error_msg = f"Write access denied: profile {profile_id} is protected (NEXTDNS_PROTECTED_PROFILES)"
        else:
            error_msg = f"Write access denied for profile: {profile_id}"

        logger.warning(error_msg)
        raise AccessDeniedError(error_msg, code=ErrorCode.WRITE_ACCESS_DENIED, profile_id=profile_id)

    def _check_read_access(self, profile_id: str, access: ProfileAccessControl) -> None:
        """Check read access against the request snapshot; raise AccessDeniedError if denied."""
        if access.can_read(profile_id):
            return

        error_msg = f"Read access denied for profile: {profile_id}"
        logger.warning(error_msg)
        raise AccessDeniedError(error_msg, code=ErrorCode.READ_ACCESS_DENIED, profile_id=profile_id)

    def _check_collection_write_access(self, access: ProfileAccessControl) -> None:
        """Enforce global write denials for collection endpoints (no profile_id in URL).

        Collection endpoints such as POST /profiles create resources that belong to a
        profile, so they must respect read-only mode and the writable-profile set even
        though the URL carries no profile_id.

        The writable set is checked against the protected denylist here rather than at
        the tool door: a write the ACL layer would refuse must stay refused on the one
        path every request takes. Its refusal keeps the ``invalid_argument`` /
        "no writable profile available" payload callers already branch on; only the
        owner of the decision moved, not the contract.
        """
        if access.read_only:
            error_msg = "Write operation denied: server is in read-only mode"
            logger.warning(error_msg)
            raise AccessDeniedError(error_msg, code=ErrorCode.WRITE_ACCESS_DENIED)

        if not access.any_writable:
            error_msg = "Write access denied: no profiles are writable"
            logger.warning(error_msg)
            raise AccessDeniedError(error_msg, code=ErrorCode.WRITE_ACCESS_DENIED)

        if access.writable and access.writable.issubset(access.protected):
            error_msg = "no writable profile available"
            logger.warning(error_msg)
            raise AccessDeniedError(
                error_msg,
                code=ErrorCode.INVALID_ARGUMENT,
                payload=error_payload(ErrorCode.INVALID_ARGUMENT, error_msg),
            )

    def _check_collection_read_access(self, access: ProfileAccessControl) -> None:
        """Enforce global read denials for collection endpoints (no profile_id in URL).

        Collection endpoints such as GET /profiles list profile-scoped resources, so
        they must respect the readable-profile deny-all default even though the URL
        carries no profile_id.
        """
        if not access.any_readable:
            error_msg = "Read access denied: no profiles are readable"
            logger.warning(error_msg)
            raise AccessDeniedError(error_msg, code=ErrorCode.READ_ACCESS_DENIED)

    def _check_access(self, profile_id: str, method: str, access: ProfileAccessControl) -> None:
        """Check access control for profile operations; raise AccessDeniedError if denied."""
        if is_write_operation(method):
            self._check_write_access(profile_id, access)
        else:
            self._check_read_access(profile_id, access)

    def _check_collection_access(self, method: str, access: ProfileAccessControl) -> None:
        """Check access control for collection operations; raise AccessDeniedError if denied."""
        if is_write_operation(method):
            self._check_collection_write_access(access)
        else:
            self._check_collection_read_access(access)

    def _authorize(self, method: str, url: Any) -> None:
        """Apply the destination allow-list and the profile ACL to one request.

        Shared by request() and stream() so the two entry points cannot drift:
        no request leaves the process without both an approved destination host
        and an access-control decision.
        """
        parsed = _parse_request_url(url)
        _check_destination(self._client, method, url, self._configured_base, parsed)

        url_str = str(url)
        request_path = _normalized_request_path(parsed)
        profile_id = _extract_profile_id_from_path(request_path)

        access = self._acl_resolver() if self._acl_resolver is not None else load_profile_access_control()

        if profile_id:
            self._check_access(profile_id, method, access)
        elif _unmatchable_profile_url(request_path):
            logger.warning("Forbidden URL: request could not be classified against the profile ACL")
            raise AccessDeniedError(f"Forbidden URL: {url_str}", code=ErrorCode.ACCESS_DENIED, profile_id="")
        else:
            self._check_collection_access(method, access)

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Make an HTTP request with access control checks.

        Args:
            method: HTTP method
            url: Request URL
            **kwargs: Additional request arguments

        Raises:
            AccessDeniedError: If the destination host is not an approved
                NextDNS host, or if the request is denied by the profile access
                control layer (read/write ACL, read-only mode, or fail-closed
                URL classification). No network request is made.

        Returns:
            Response from the API
        """
        logged_path = redacted(url)
        logger.info("HTTP Request: %s %s", method, logged_path)
        logger.debug("HTTP Request: %s %s", method, url)

        self._authorize(method, url)

        # Do not coerce JSON body strings here: profile names and passwords may be numeric strings.
        return await self._client.request(method, url, **kwargs)

    async def get(self, url: Any, **kwargs: Any) -> httpx.Response:
        """Make a GET request with access control checks (httpx convenience)."""
        return await self.request("GET", url, **kwargs)

    async def post(self, url: Any, **kwargs: Any) -> httpx.Response:
        """Make a POST request with access control checks (httpx convenience)."""
        return await self.request("POST", url, **kwargs)

    async def put(self, url: Any, **kwargs: Any) -> httpx.Response:
        """Make a PUT request with access control checks (httpx convenience)."""
        return await self.request("PUT", url, **kwargs)

    async def patch(self, url: Any, **kwargs: Any) -> httpx.Response:
        """Make a PATCH request with access control checks (httpx convenience)."""
        return await self.request("PATCH", url, **kwargs)

    async def delete(self, url: Any, **kwargs: Any) -> httpx.Response:
        """Make a DELETE request with access control checks (httpx convenience)."""
        return await self.request("DELETE", url, **kwargs)

    async def head(self, url: Any, **kwargs: Any) -> httpx.Response:
        """Make a HEAD request with access control checks (httpx convenience)."""
        return await self.request("HEAD", url, **kwargs)

    async def options(self, url: Any, **kwargs: Any) -> httpx.Response:
        """Make an OPTIONS request with access control checks (httpx convenience)."""
        return await self.request("OPTIONS", url, **kwargs)

    @asynccontextmanager
    async def stream(self, method: str, url: Any, **kwargs: Any) -> AsyncGenerator[httpx.Response]:
        """Stream a response with the destination allow-list and access control checks.

        httpx's ``stream()`` does not call ``request()``, so the guards are
        applied here as well. When the destination host is not approved or
        access is denied, AccessDeniedError is raised (propagating on
        ``__aenter__``) without any network request, exactly as ``request()``
        does (issue #262).
        """
        logged_path = redacted(url)
        logger.info("HTTP Stream: %s %s", method, logged_path)

        self._authorize(method, url)

        async with self._client.stream(method, url, **kwargs) as response:
            yield response


def _auth_settings(config: ServerConfig | None) -> tuple[str | None, str, float]:
    """Read the key/base/timeout once from a server snapshot or the process."""
    if config is None:
        return get_api_key(), get_api_base(), get_http_timeout()
    return config.api_key, config.api_base, config.http_timeout


def _authenticated_client_kwargs(config: ServerConfig | None = None) -> dict[str, Any]:
    """Validate the configuration and return the shared client constructor kwargs.

    Both the ACL client and the raw probe client are built from these kwargs,
    so they always carry the same credentials, base URL, and timeout.

    The API base is resolved exactly once per client here and handed to the
    constructor twice - as ``base_url`` and as ``configured_base`` - because
    resolving it separately for the destination allowance would be a second
    read of the same setting: a configuration change landing between the two
    would leave the client aimed at one host and its guard allowing another.
    When a server passes its creation-time snapshot, all three values come
    from it instead of from the process environment.
    """
    key, base_url, timeout = _auth_settings(config)
    if not key or not key.strip():
        raise MissingApiKeyError(
            "NEXTDNS_API_KEY is required. Set the NEXTDNS_API_KEY environment "
            "variable or NEXTDNS_API_KEY_FILE pointing to a Docker secret."
        )

    return {
        "base_url": base_url,
        "configured_base": base_url,
        "headers": {
            "X-Api-Key": key.strip(),
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        "timeout": timeout,
        "follow_redirects": False,
    }


def create_nextdns_client(config: ServerConfig | None = None) -> AccessControlledClient:
    """Create an authenticated HTTP client for NextDNS API with access control.

    Args:
        config: A server's creation-time configuration snapshot. Standalone
            callers without one keep reading the process environment here.

    Returns:
        AccessControlledClient: Configured async HTTP client with authentication
            and access control

    Raises:
        ConfigurationError: If the API key is absent or empty, or
            NEXTDNS_HTTP_TIMEOUT is not a positive number of seconds.
    """
    kwargs = _authenticated_client_kwargs(config)
    if config is not None:
        return AccessControlledClient(**kwargs, acl_resolver=config.resolve_access_control)
    return AccessControlledClient(**kwargs)


class RawProbeTransport(_WrappedHttpxClient):
    """ACL-free transport for server-level probes (the /health readiness check).

    Composition wrapper around a private ``httpx.AsyncClient``, kept separate
    from :class:`AccessControlledClient` so the profile ACL has no bypass
    doorway on the class that enforces it: a probe here deliberately skips the
    profile ACL because a local ACL denial (for example a deny-all
    readable-profile configuration) would otherwise be indistinguishable from a
    real NextDNS authentication failure.

    The destination allow-list is still enforced on every request (issue #262):
    this path carries the X-Api-Key client header just like every other one, so
    the key must never leave for a non-NextDNS host. Only the profile ACL is
    skipped.
    """

    def __init__(self, **kwargs: Any) -> None:
        configured_base = kwargs.pop("configured_base", None)
        super().__init__(httpx.AsyncClient(**kwargs), configured_base)

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Send a request with NO profile ACL check; the destination allow-list still applies.

        Args:
            method: HTTP method
            url: Request URL
            **kwargs: Additional request arguments

        Returns:
            The unmodified response from the API.

        Raises:
            AccessDeniedError: If the destination host is not an approved
                NextDNS host. No network request is made.
        """
        self._guard_destination(method, url)
        return await self._client.request(method, url, **kwargs)

    def _guard_destination(self, method: str, url: Any) -> None:
        """Run the one destination allow-list every request through this transport passes.

        Both request shapes here - the buffered :meth:`request` and the status-only
        :meth:`get_status` - call this, so the allow-list stays a single doorway
        rather than a check each method remembers to make (issue #262).
        """
        _check_destination(self._client, method, url, self._configured_base, _parse_request_url(url))

    async def get_status(self, url: Any, **kwargs: Any) -> httpx.Response:
        """Send a GET, answer from its status line, and leave the body unfetched.

        ``request()`` reads the whole response, which for ``GET /profiles`` means
        waiting for and holding the entire profile list - the exact cost the
        header-only probe exists to avoid. This sends the same allow-list-guarded
        request as a stream and closes it before returning, so an upstream that
        does not route ``HEAD`` costs the readiness probe a status line instead of
        a document, and no unconsumed stream is left open on the transport.

        Args:
            url: Request URL
            **kwargs: Additional request arguments (timeout, params, headers)

        Returns:
            The response, already closed: its status and headers are populated,
            its body was never read.

        Raises:
            AccessDeniedError: If the destination host is not an approved
                NextDNS host. No network request is made.
        """
        self._guard_destination("GET", url)
        request = self._client.build_request("GET", url, **kwargs)
        response = await self._client.send(request, stream=True)
        await response.aclose()
        return response

    async def head(self, url: Any, **kwargs: Any) -> httpx.Response:
        """Send a header-only probe request through the one guarded request path."""
        return await self.request("HEAD", url, **kwargs)


def create_raw_probe_client(config: ServerConfig | None = None) -> RawProbeTransport:
    """Create the authenticated, ACL-free transport used by server-level probes.

    Args:
        config: A server's creation-time configuration snapshot. Standalone
            callers without one keep reading the process environment here.

    Raises:
        ConfigurationError: If the API key is absent or empty, or
            NEXTDNS_HTTP_TIMEOUT is not a positive number of seconds.
    """
    return RawProbeTransport(**_authenticated_client_kwargs(config))


def _create_owned_api_client(config: ServerConfig | None) -> AccessControlledClient:
    """Build an API client from an owner's snapshot, or from the process environment when it has none.

    A server-owned owner rebuilds from its unchanged creation-time snapshot
    (including the key file path it names, which is re-read at rebuild); a
    standalone owner picks up any updated process configuration.
    """
    return create_nextdns_client() if config is None else create_nextdns_client(config)


def _create_owned_probe_client(config: ServerConfig | None) -> RawProbeTransport:
    """Build an ACL-free probe transport from an owner's snapshot, or the process environment when it has none.

    The /health readiness check uses this instead of the API client owner so
    the class that enforces the profile ACL exposes no bypass at all, while
    the probe still observes the true upstream state; a rebuild re-reads a
    key file at the frozen snapshot path, or the process environment for a
    standalone owner.
    """
    return create_raw_probe_client() if config is None else create_raw_probe_client(config)


def resolve_http_timeout(config: ServerConfig | None) -> float:
    """The HTTP timeout from ``config``'s snapshot, or the process environment when there is none."""
    return config.http_timeout if config is not None else get_http_timeout()


class SupportsAclose(Protocol):
    """The close contract every lazily owned async client implements."""

    async def aclose(self) -> None: ...


class _GenerationRetiredError(Exception):
    """Internal signal that a build's generation retired before storing into the slot."""


class LazyAsyncClientOwner[ClientT: SupportsAclose]:
    """One async client built on first use and closed per generation.

    Warm ``get_async()`` reads the slot and returns synchronously with zero task
    creation and no lock. Cold builds run the factory in ``asyncio.to_thread``
    inside a shielded task tracked in ``_pending_builds``. ``aclose()`` increments
    ``_generation`` and detaches ``_client`` synchronously, so callers arriving
    after close begins never receive a retiring client and build on the new
    generation; builds that finish for a retired generation close their client
    themselves instead of storing it.
    """

    def __init__(
        self,
        factory: Callable[[ServerConfig | None], ClientT],
        config: ServerConfig | None = None,
        client: ClientT | None = None,
    ) -> None:
        self.config = config
        self._factory = factory
        self._client: ClientT | None = client
        self._build_lock = asyncio.Lock()
        self._pending_builds: set[asyncio.Task[ClientT]] = set()
        self._build_generations: dict[asyncio.Task[ClientT], int] = {}
        self._generation = 0

    def get(self) -> ClientT:
        """Return this owner's client, creating it synchronously on first use.

        Raises:
            StateOwnershipError: When the slot is empty and an async build is
                pending on this owner; async callers must use ``get_async()``.
        """
        if self._client is None and self._pending_builds:
            raise StateOwnershipError(
                "An async client build is in flight on this owner; call get_async() instead of get()."
            )
        if self._client is None:
            self._client = self._factory(self.config)
        return self._client

    async def get_async(self) -> ClientT:
        """Return the warm client synchronously, or build one off-loop for the current generation."""
        client = self._client
        if client is not None:
            return client
        while True:
            generation = self._generation
            task = asyncio.create_task(self._build_for_generation(generation))
            self._pending_builds.add(task)
            self._build_generations[task] = generation
            task.add_done_callback(self._build_done)
            try:
                client = await asyncio.shield(task)
            except _GenerationRetiredError:
                continue
            # An aclose() may have detached and closed ``client`` while this caller
            # was still queued to resume from the completed build task.
            if self._client is client and self._generation == generation:
                return client

    async def _build_for_generation(self, generation: int) -> ClientT:
        """Build under the build lock for ``generation`` unless it retired meanwhile."""
        async with self._build_lock:
            if generation != self._generation:
                raise _GenerationRetiredError
            if self._client is not None:
                return self._client
            client = await asyncio.to_thread(self._factory, self.config)
            if generation != self._generation:
                with suppress(Exception):
                    await client.aclose()
                raise _GenerationRetiredError
            self._client = client
            return client

    def _build_done(self, task: asyncio.Task[ClientT]) -> None:
        """Untrack a finished build task and mark any exception as retrieved."""
        self._pending_builds.discard(task)
        self._build_generations.pop(task, None)
        if not task.cancelled():
            task.exception()

    async def _drain_and_close(self, client: ClientT | None, pending: tuple[asyncio.Task[ClientT], ...]) -> None:
        """Await the retiring generation's builds, then close the detached client."""
        for task in pending:
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(task)
        if client is not None:
            await client.aclose()

    async def aclose(self) -> None:
        """Retire the current generation and close its client, uninterruptibly.

        Callers arriving after this method starts build on the new generation.
        Cancelling ``aclose`` delays the ``CancelledError`` until every client of
        the retiring generation has been closed; a later close rebuilds fresh.
        """
        generation = self._generation
        self._generation = generation + 1
        client = self._client
        self._client = None
        pending = tuple(task for task, built_gen in self._build_generations.items() if built_gen <= generation)
        close_task = asyncio.create_task(self._drain_and_close(client, pending))
        cancelled = await await_uninterruptibly(close_task)
        if cancelled:
            with suppress(Exception):
                close_task.result()
            raise asyncio.CancelledError
        close_task.result()


class ApiClientOwner(LazyAsyncClientOwner[AccessControlledClient]):
    """Owns one authenticated NextDNS API client for one explicit lifetime.

    Explicit owner for the client state that used to live in the module-global
    ``_client`` singleton: a server lifespan builds one owner per server and
    publishes it with :func:`api_client_owned`; standalone callers (tests,
    scripts) build their own. The client is created lazily on first use and
    reused until :meth:`aclose`, so lazy creation, configuration pickup, and
    keep-alive connection reuse are preserved per owner - and two owners in
    one process never share a client, so one owner's shutdown cannot close
    another owner's connections.
    """

    def __init__(self, config: ServerConfig | None = None) -> None:
        super().__init__(_create_owned_api_client, config)


api_client_owner: ContextVar[ApiClientOwner | None] = ContextVar("nextdns_api_client_owner", default=None)


def current_api_client_owner() -> ApiClientOwner:
    """Return the owner of the API client state for the current context.

    Resolution order: an owner published with :func:`api_client_owned`, then
    the resources of the FastMCP server serving this request, then the
    resources of the server lifespan this task runs in.

    Raises:
        StateOwnershipError: When no owner is active. Code reached outside a
            server lifespan must publish one with :func:`api_client_owned`.
    """
    return resolve_owner(
        api_client_owner,
        lambda resources: resources.api_client,
        lambda: StateOwnershipError(
            "No API client owner is active in this context. Server code runs inside a server "
            "lifespan, which publishes one; standalone callers must wrap the work in "
            "`with client_module.api_client_owned(client_module.ApiClientOwner()):`."
        ),
    )


@contextmanager
def api_client_owned(owner: ApiClientOwner) -> Generator[ApiClientOwner]:
    """Publish ``owner`` as the current context's API client owner for the block."""
    with publish_owner(api_client_owner, owner) as published:
        yield published


class ProbeClientOwner(LazyAsyncClientOwner[RawProbeTransport]):
    """Owns one ACL-free probe transport for one explicit lifetime.

    Explicit owner for the transport state that used to live in the
    module-global ``_raw_probe_client`` singleton (mirrors
    :class:`ApiClientOwner`): a server lifespan owns one owner per server on
    its ``ServerResources`` and hands it to the ``/health`` route it
    registers, so two servers embedded in one process never share a probe
    transport and one server's shutdown cannot close a live sibling's. The
    transport is created lazily on first use and reused until
    :meth:`aclose`.
    """

    def __init__(self, config: ServerConfig | None = None) -> None:
        super().__init__(_create_owned_probe_client, config)


def get_api_client() -> AccessControlledClient:
    """Return the current owner's shared authenticated API client, creating it on first use.

    The client is built lazily so that importing this module has no side
    effects and configuration changes (e.g. in tests) are picked up.
    """
    return current_api_client_owner().get()


async def get_api_client_async() -> AccessControlledClient:
    """Return the current owner's client without building it on the event loop."""
    return await current_api_client_owner().get_async()


async def close_api_client() -> None:
    """Close the current owner's API client if one exists and reset it.

    Subsequent calls to :func:`get_api_client` will construct a fresh client,
    picking up any updated configuration (such as ``NEXTDNS_HTTP_TIMEOUT``).
    """
    await current_api_client_owner().aclose()
