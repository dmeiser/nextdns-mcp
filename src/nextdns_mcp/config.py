"""Configuration module for NextDNS MCP Server.

This module handles configuration loading and validation for the NextDNS MCP
server: the API key, the API base URL, the HTTP timeout, the download size
cap, the request-body byte ceiling, the tool-search mode, and the startup
validation that ties them together.

Two concerns used to live here and now have their own modules, re-exported
below so every existing ``nextdns_mcp.config`` import keeps resolving:

- logging setup — :mod:`nextdns_mcp.logging_config` (``configure_logging``);
- profile access control — :mod:`nextdns_mcp.profile_access` (read-only
  mode, the readable/writable/protected profile lists, and the per-request
  :class:`ProfileAccessControl` snapshot).

SPDX-License-Identifier: MIT
"""

import logging
import math
import os
from collections.abc import Callable, Collection, Generator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from httpx import URL, InvalidURL

from .constants import DNS_STATUS_CODES, SAFE_PROFILE_ID_PATTERN, VALID_DNS_RECORD_TYPES
from .errors import ConfigurationError, MissingApiKeyError
from .logging_config import configure_logging
from .profile_access import (
    ALLOW_ALL_PROFILES,
    BOOL_TOKENS,
    ProfileAccessControl,
    can_read_profile,
    can_write_profile,
    get_protected_profiles,
    get_readable_profiles,
    get_readable_profiles_set,
    get_writable_profiles,
    get_writable_profiles_set,
    is_read_only,
    load_profile_access_control,
    parse_bool_env,
    parse_profile_access_control,
    parse_profile_access_from_mapping,
    parse_profile_list,
    strict_bool_env,
)
from .profile_access import BOOL_FALSE_TOKENS as BOOL_FALSE_TOKENS
from .profile_access import BOOL_TRUE_TOKENS as BOOL_TRUE_TOKENS

# The names this module owns, plus the profile-access names it re-exports so existing imports keep resolving.
__all__ = [
    "ALLOW_ALL_PROFILES",
    "BOOL_FALSE_TOKENS",
    "BOOL_TRUE_TOKENS",
    "DEFAULT_API_BASE",
    "DEFAULT_DOH_MAX_RESPONSE_BYTES",
    "DEFAULT_DOWNLOAD_MAX_BYTES",
    "DEFAULT_HTTP_TIMEOUT",
    "DEFAULT_REQUEST_MAX_BYTES",
    "DEFAULT_REST_MAX_RESPONSE_BYTES",
    "DEFAULT_TOOL_SEARCH_MODE",
    "DNS_STATUS_CODES",
    "SAFE_PROFILE_ID_PATTERN",
    "TOOL_SEARCH_MODES",
    "VALID_DNS_RECORD_TYPES",
    "ConfigurationError",
    "MissingApiKeyError",
    "ProfileAccessControl",
    "ServerConfig",
    "apply_fastmcp_update_default",
    "can_read_profile",
    "can_write_profile",
    "configure_logging",
    "current_access_control",
    "current_server_config",
    "environ_get",
    "get_api_base",
    "get_api_key",
    "get_default_profile",
    "get_doh_max_response_bytes",
    "get_download_max_bytes",
    "get_http_timeout",
    "get_protected_profiles",
    "get_readable_profiles",
    "get_readable_profiles_set",
    "get_request_max_bytes",
    "get_rest_max_response_bytes",
    "get_sandbox_cache_root",
    "get_tool_search_mode",
    "get_writable_profiles",
    "get_writable_profiles_set",
    "has_environ_var",
    "is_download_escape_formulas_enabled",
    "is_generative_ui_enabled",
    "is_read_only",
    "load_profile_access_control",
    "parse_profile_access_control",
    "parse_profile_list",
    "process_environ",
    "publish_owner",
    "request_resources",
    "resolve_owner",
    "validate_configuration",
]

logger = logging.getLogger(__name__)


DEFAULT_API_BASE = "https://api.nextdns.io"

_INVALID_API_BASE_MESSAGE = "NEXTDNS_API_BASE must use https:// with a host and no userinfo, query, or fragment"


def _parse_api_base(base_url: str) -> URL:
    """Parse the configured base URL, turning malformed URLs into configuration errors."""
    try:
        return URL(base_url)
    except InvalidURL:
        raise ConfigurationError(_INVALID_API_BASE_MESSAGE) from None


def _authority_has_userinfo(base_url: str) -> bool:
    """Return whether the raw URL authority carries an ``@`` userinfo delimiter."""
    authority = base_url.partition("://")[2]
    for delimiter in ("/", "?", "#"):
        authority = authority.partition(delimiter)[0]
    return "@" in authority


def _validate_api_base_parts(base_url: str, parsed: URL) -> None:
    """Reject URL components that could leak credentials or change the request target.

    ``httpx.URL`` reports an absent and an empty query or fragment alike, so the
    raw value is checked for the delimiters as well. The same applies to an empty
    userinfo component: HTTPX normalizes an explicit ``@`` to the same value as
    absent userinfo, so the authority is inspected directly.
    """
    if parsed.userinfo or _authority_has_userinfo(base_url):
        raise ConfigurationError(_INVALID_API_BASE_MESSAGE)
    if "?" in base_url:
        raise ConfigurationError(_INVALID_API_BASE_MESSAGE)
    if "#" in base_url:
        raise ConfigurationError(_INVALID_API_BASE_MESSAGE)


def _validate_api_base(base_url: str) -> None:
    """Validate the scheme and host before the base URL is used or logged."""
    parsed = _parse_api_base(base_url)
    if parsed.scheme != "https" or not parsed.host:
        raise ConfigurationError(_INVALID_API_BASE_MESSAGE)
    _validate_api_base_parts(base_url, parsed)


DEFAULT_HTTP_TIMEOUT: float = 30.0

DEFAULT_DOWNLOAD_MAX_BYTES: int = 1024 * 1024 * 1024

DEFAULT_REQUEST_MAX_BYTES: int = 32 * 1024 * 1024
DEFAULT_REST_MAX_RESPONSE_BYTES: int = 32 * 1024 * 1024

DEFAULT_DOH_MAX_RESPONSE_BYTES: int = 1024 * 1024


def _positive_int_env(env: Mapping[str, str], name: str, default: int) -> int:
    """Parse a positive integer byte cap from ``env``, or return ``default`` when unset."""
    raw = env.get(name)
    if raw is None:
        return default
    try:
        val = int(raw)
        if val <= 0:
            raise ValueError
    except (ValueError, TypeError):
        raise ConfigurationError(f"Invalid {name}: {raw!r}. Expected a positive integer of bytes.") from None
    return val


def process_environ() -> Mapping[str, str]:
    """Return the live process environment mapping."""
    return os.environ


def environ_get(name: str, default: str = "") -> str:
    """Read one variable from the process environment."""
    return os.environ.get(name, default)


def has_environ_var(name: str) -> bool:
    """Return whether a variable name is present in the process environment."""
    return name in os.environ


def apply_fastmcp_update_default() -> None:
    """Default ``FASTMCP_CHECK_FOR_UPDATES`` to ``off`` without overriding an explicit value."""
    os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")


def _effective_environ(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    """Return the caller's snapshot when supplied, otherwise the process environment."""
    return process_environ() if environ is None else environ


def get_api_base(environ: Mapping[str, str] | None = None) -> str:
    """Get the API base URL from ``environ`` (the process environment by default).

    Passing the mapping a server snapshotted at creation is what keeps its
    base URL stable while the process environment moves on.

    Returns:
        str: The configured base URL with any trailing slash removed
            (default ``https://api.nextdns.io``).

    Raises:
        ConfigurationError: If NEXTDNS_API_BASE is malformed, does not use
            https:// with a host, or carries userinfo, a query, or a fragment.
            Validation runs on every read, not only at startup validation, so
            a runtime change cannot silently redirect the API key or expose it
            in a log line.
    """
    env = _effective_environ(environ)
    base_url = env.get("NEXTDNS_API_BASE", DEFAULT_API_BASE).rstrip("/")
    _validate_api_base(base_url)
    return base_url


def _read_api_key_file(key_file: str) -> str | None:
    """Read a Docker-secret API key file; an empty/blank file reads as unset."""
    try:
        logger.debug("Reading API key from file: %s", key_file)
        with open(key_file) as f:
            return f.read().strip() or None
    except FileNotFoundError:
        logger.error("API key file not found: %s", key_file)
    except (OSError, UnicodeDecodeError) as e:
        logger.error("Failed to read API key file: %s", e)
    return None


def get_api_key(environ: Mapping[str, str] | None = None) -> str | None:
    """Get API key from ``environ`` (the process environment by default).

    A whitespace-only ``NEXTDNS_API_KEY`` is treated as unset. An empty
    or whitespace-only ``NEXTDNS_API_KEY_FILE`` is likewise treated as
    unset (returns ``None``); otherwise the Docker secret is read from
    the path the environment names.
    """
    env = _effective_environ(environ)
    key = env.get("NEXTDNS_API_KEY", "").strip()
    if key:
        return key

    key_file = env.get("NEXTDNS_API_KEY_FILE")
    if key_file:
        return _read_api_key_file(key_file)

    return None


def get_http_timeout(environ: Mapping[str, str] | None = None) -> float:
    """Get HTTP timeout from ``environ`` (the process environment by default).

    Returns:
        float: Configured HTTP timeout in seconds (default 30.0).

    Raises:
        ConfigurationError: If NEXTDNS_HTTP_TIMEOUT is not a positive finite number.
    """
    env = _effective_environ(environ)
    raw = env.get("NEXTDNS_HTTP_TIMEOUT")
    if raw is None:
        return DEFAULT_HTTP_TIMEOUT

    try:
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            raise ValueError
    except (ValueError, TypeError):
        raise ConfigurationError(
            f"Invalid NEXTDNS_HTTP_TIMEOUT: {raw!r}. Expected a positive number of seconds."
        ) from None

    return val


def get_download_max_bytes(environ: Mapping[str, str] | None = None) -> int:
    """Get the download cap from ``environ`` (the process environment by default).

    The cap is read from the ``NEXTDNS_DOWNLOAD_MAX_BYTES`` environment
    variable; see :data:`DEFAULT_DOWNLOAD_MAX_BYTES` for the default.

    Returns:
        int: Configured maximum bytes a log download may stream to disk
            (default 1 GiB).

    Raises:
        ConfigurationError: If NEXTDNS_DOWNLOAD_MAX_BYTES is not a positive integer.
    """
    return _positive_int_env(_effective_environ(environ), "NEXTDNS_DOWNLOAD_MAX_BYTES", DEFAULT_DOWNLOAD_MAX_BYTES)


def get_rest_max_response_bytes(environ: Mapping[str, str] | None = None) -> int:
    """Get the non-series REST response ceiling from ``NEXTDNS_REST_MAX_RESPONSE_BYTES`` (default 32 MiB)."""
    return _positive_int_env(
        _effective_environ(environ), "NEXTDNS_REST_MAX_RESPONSE_BYTES", DEFAULT_REST_MAX_RESPONSE_BYTES
    )


def get_doh_max_response_bytes(environ: Mapping[str, str] | None = None) -> int:
    """Get the DoH response ceiling from ``NEXTDNS_DOH_MAX_RESPONSE_BYTES`` (default 1 MiB)."""
    return _positive_int_env(
        _effective_environ(environ), "NEXTDNS_DOH_MAX_RESPONSE_BYTES", DEFAULT_DOH_MAX_RESPONSE_BYTES
    )


def get_request_max_bytes(environ: Mapping[str, str] | None = None) -> int:
    """Get the request-body byte ceiling from ``environ`` (the process environment by default).

    The cap is read from the ``NEXTDNS_REQUEST_MAX_BYTES`` environment
    variable; see :data:`DEFAULT_REQUEST_MAX_BYTES` for the default.

    Returns:
        int: Configured maximum serialized JSON bytes a request body may
            carry (default 32 MiB).

    Raises:
        ConfigurationError: If NEXTDNS_REQUEST_MAX_BYTES is not a positive integer.
    """
    env = _effective_environ(environ)
    raw = env.get("NEXTDNS_REQUEST_MAX_BYTES")
    if raw is None:
        return DEFAULT_REQUEST_MAX_BYTES

    try:
        val = int(raw)
        if val <= 0:
            raise ValueError
    except (ValueError, TypeError):
        raise ConfigurationError(
            f"Invalid NEXTDNS_REQUEST_MAX_BYTES: {raw!r}. Expected a positive integer of bytes."
        ) from None

    return val


def get_default_profile(environ: Mapping[str, str] | None = None) -> str | None:
    """Get default profile from ``environ`` (the process environment by default)."""
    env = _effective_environ(environ)
    return env.get("NEXTDNS_DEFAULT_PROFILE")


def get_sandbox_cache_root(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the standard ``XDG_CACHE_HOME``-based sandbox cache root, or ``None``.

    ADR 0002 §2 adds no new environment knobs: the container images point the
    standard ``XDG_CACHE_HOME`` at their pre-baked cache, and an unset value
    leaves the caller on the ``~/.cache/nextdns-mcp`` default.
    """
    env = _effective_environ(environ)
    xdg_cache = env.get("XDG_CACHE_HOME", "").strip()
    if xdg_cache:
        return os.path.join(xdg_cache, "nextdns-mcp")
    return None


def is_generative_ui_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Check if Generative UI (on-the-fly Prefab UI generation) is enabled.

    Opt-in beta feature (disabled by default). Can be enabled by setting
    NEXTDNS_GENERATIVE_UI to 'true', '1', 'on', or 'yes'.

    Raises:
        ConfigurationError: If NEXTDNS_GENERATIVE_UI holds an unrecognized token.
    """
    env = _effective_environ(environ)
    raw = env.get("NEXTDNS_GENERATIVE_UI", "off")
    parsed = parse_bool_env(raw)
    if parsed is None:
        raise ConfigurationError(
            f"Invalid NEXTDNS_GENERATIVE_UI: {raw!r}. Expected one of {sorted(BOOL_TOKENS - {''})}."
        )
    return parsed


def is_download_escape_formulas_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Check if the spreadsheet-safe (formula-escaping) log CSV export is enabled.

    Opt-in and off by default: the raw export is the fidelity contract, and the
    size cap, preview decoding and write coalescing are all measured on the raw
    chunk bytes. Enable it with NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS set to 'true',
    '1', 'on', or 'yes'; the download then writes no cell that spreadsheet
    software would evaluate as a formula (CWE-1236).

    Raises:
        ConfigurationError: If NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS holds an
            unrecognized token.
    """
    return strict_bool_env("NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS", "", environ)


TOOL_SEARCH_MODES: tuple[str, ...] = ("off", "bm25")

DEFAULT_TOOL_SEARCH_MODE = "bm25"


def get_tool_search_mode(environ: Mapping[str, str] | None = None) -> str:
    """Get the tool-search mode from ``environ`` (the process environment by default).

    Reads ``NEXTDNS_TOOL_SEARCH``: ``"bm25"`` (the default) enables FastMCP's
    search transform, which hides the real tool catalog behind a
    ``search_tools`` + ``call_tool`` pair; ``"off"`` keeps the normal full
    listing. Unset or empty means ``"bm25"``.

    Returns:
        str: One of ``"off"`` or ``"bm25"`` (default ``"bm25"``).

    Raises:
        ConfigurationError: If NEXTDNS_TOOL_SEARCH is not one of the accepted
            values.
    """
    env = _effective_environ(environ)
    raw = env.get("NEXTDNS_TOOL_SEARCH", "").strip().lower()
    if not raw:
        return DEFAULT_TOOL_SEARCH_MODE
    if raw not in TOOL_SEARCH_MODES:
        raise ConfigurationError(
            f"Invalid NEXTDNS_TOOL_SEARCH: {raw!r}. Expected one of: {', '.join(TOOL_SEARCH_MODES)}."
        )
    return raw


_SERVER_CONFIG_ENV_KEYS = (
    "NEXTDNS_API_BASE",
    "NEXTDNS_API_KEY",
    "NEXTDNS_API_KEY_FILE",
    "NEXTDNS_HTTP_TIMEOUT",
    "NEXTDNS_DOWNLOAD_MAX_BYTES",
    "NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS",
    "NEXTDNS_REQUEST_MAX_BYTES",
    "NEXTDNS_REST_MAX_RESPONSE_BYTES",
    "NEXTDNS_DOH_MAX_RESPONSE_BYTES",
    "NEXTDNS_DEFAULT_PROFILE",
    "NEXTDNS_GENERATIVE_UI",
    "NEXTDNS_TOOL_SEARCH",
    "NEXTDNS_READ_ONLY",
    "NEXTDNS_READABLE_PROFILES",
    "NEXTDNS_WRITABLE_PROFILES",
    "NEXTDNS_PROTECTED_PROFILES",
    "NEXTDNS_CALL_LOG",
)


@dataclass(frozen=True)
class ServerConfig:
    """The immutable configuration a single server was created with.

    ``_environ`` is defensively copied into a ``MappingProxyType`` on every
    construction path. Numeric and timeout values are parsed by the existing
    getters on read so a server with an invalid timeout can still build and
    report unready on ``/health``.

    ``dynamic_acl`` selects the ACL mode (ADR 0004 §4): ``from_env()`` sets it
    True for the CLI server so :meth:`resolve_access_control` re-reads the four
    raw ACL strings from ``os.environ`` per request (through the bounded
    lru-cached parser); an explicit ``ServerConfig(mapping)`` sets it False and
    computes one frozen ``ProfileAccessControl`` from the mapping at
    construction, never touching process ``os.environ`` for ACL decisions.

    One deliberate exception to the freeze is a key sourced from
    ``NEXTDNS_API_KEY_FILE``: the path is frozen, but the file is re-read when
    a client is built, so secret rotation and deletion still take effect at
    client rebuild time.
    """

    _environ: Mapping[str, str]
    _generative_ui_enabled: bool | None = None
    dynamic_acl: bool = False
    _frozen_acl: ProfileAccessControl = field(init=False, repr=False)

    def __post_init__(self) -> None:
        copied = MappingProxyType(dict(self._environ))
        object.__setattr__(self, "_environ", copied)
        object.__setattr__(self, "_frozen_acl", parse_profile_access_from_mapping(copied))

    @classmethod
    def from_env(cls, *, generative_ui_enabled: bool | None = None) -> "ServerConfig":
        """Snapshot the server configuration inputs from the current environment with dynamic ACL."""
        snapshot = {key: os.environ[key] for key in _SERVER_CONFIG_ENV_KEYS if key in os.environ}
        return cls(snapshot, generative_ui_enabled, True)

    def resolve_access_control(self) -> ProfileAccessControl:
        """Return this server's per-request (dynamic) or frozen ACL snapshot."""
        if self.dynamic_acl:
            return parse_profile_access_from_mapping(os.environ)
        return self._frozen_acl

    @property
    def api_base(self) -> str:
        return get_api_base(self._environ)

    @property
    def api_key(self) -> str | None:
        """The snapshot's API key; a file-sourced key is read from the frozen path."""
        return get_api_key(self._environ)

    @property
    def http_timeout(self) -> float:
        return get_http_timeout(self._environ)

    @property
    def download_max_bytes(self) -> int:
        return get_download_max_bytes(self._environ)

    @property
    def download_escape_formulas(self) -> bool:
        """The snapshot's spreadsheet-safe export decision (off unless opted in)."""
        return is_download_escape_formulas_enabled(self._environ)

    @property
    def request_max_bytes(self) -> int:
        return get_request_max_bytes(self._environ)

    @property
    def rest_max_response_bytes(self) -> int:
        return get_rest_max_response_bytes(self._environ)

    @property
    def doh_max_response_bytes(self) -> int:
        return get_doh_max_response_bytes(self._environ)

    @property
    def default_profile(self) -> str | None:
        return get_default_profile(self._environ)

    @property
    def generative_ui_enabled(self) -> bool:
        if self._generative_ui_enabled is not None:
            return self._generative_ui_enabled
        return is_generative_ui_enabled(self._environ)

    @property
    def tool_search_mode(self) -> str:
        return get_tool_search_mode(self._environ)

    @property
    def read_only(self) -> bool:
        """The snapshot's build-time read-only decision; per-request ACL checks stay dynamic."""
        return is_read_only(self._environ)

    @property
    def call_log_path(self) -> str:
        """The snapshot's build-time call-log path, or "" when call logging was off."""
        # Keep this import lazy: call_log.middleware imports utils, which imports config.
        from .call_log import call_log_path

        return call_log_path(self._environ)


RESOURCES_LIFESPAN_KEY = "nextdns_resources"


def _resources_in(lifespan_context: Any) -> Any | None:
    """The server resources a lifespan context carries, or ``None``."""
    if isinstance(lifespan_context, dict):
        return lifespan_context.get(RESOURCES_LIFESPAN_KEY)
    return None


def request_resources() -> Any | None:
    """Resolve the serving server's ``ServerResources`` from FastMCP's contexts.

    Checks the active tool ``Context.lifespan_context`` first, then transport
    ``fastmcp_request_ctx.get().lifespan_context`` for non-tool HTTP routes.
    ``fastmcp`` is imported inside the function so importing this module never
    pulls FastMCP into lightweight row-reader processes.
    """
    from fastmcp.server.dependencies import fastmcp_request_ctx, get_context

    context: Any | None = None
    with suppress(RuntimeError):
        context = get_context()
    if context is not None:
        resources = _resources_in(context.lifespan_context)
        if resources is not None:
            return resources

    request_ctx = fastmcp_request_ctx.get()
    if request_ctx is None:
        return None
    return _resources_in(request_ctx.lifespan_context)


def current_server_config() -> ServerConfig | None:
    """The ``ServerConfig`` of the serving server, or ``None`` outside a served call."""
    resources = request_resources()
    return resources.config if resources is not None else None


def current_access_control() -> ProfileAccessControl:
    """The ACL snapshot for this call from the serving server, or process ACL outside one."""
    config = current_server_config()
    return config.resolve_access_control() if config is not None else load_profile_access_control()


def _attribute_or_none[OwnerT](resources: Any, attribute: Callable[[Any], OwnerT]) -> OwnerT | None:
    """``attribute(resources)`` when resources resolved, otherwise ``None``."""
    return attribute(resources) if resources is not None else None


def resolve_owner[OwnerT](
    var: ContextVar[OwnerT | None], attribute: Callable[[Any], OwnerT], error: Callable[[], Exception]
) -> OwnerT:
    """Resolve a holder from an explicit override context var, else the serving server.

    Raises ``error()`` when neither channel publishes one.
    """
    owned = var.get(None)
    if owned is None:
        owned = _attribute_or_none(request_resources(), attribute)
    if owned is None:
        raise error()
    return owned


@contextmanager
def publish_owner[OwnerT](var: ContextVar[OwnerT | None], owner: OwnerT) -> Generator[OwnerT]:
    """Publish ``owner`` into ``var`` for the block, restoring the previous owner on exit."""
    token = var.set(owner)
    try:
        yield owner
    finally:
        var.reset(token)


def _log_api_key_error() -> None:
    """Log error message for missing API key."""
    logger.critical("NEXTDNS_API_KEY is required")
    logger.critical("Set either:")
    logger.critical("  - NEXTDNS_API_KEY environment variable")
    logger.critical("  - NEXTDNS_API_KEY_FILE pointing to a Docker secret")


def _log_profile_access(profile_set: Collection[str] | None, access_type: str) -> None:
    """Log profile access configuration.

    Takes the snapshot's frozensets as-is: this function only reads the value
    to decide which of the three sentences to log, so it needs no mutable copy.
    """
    if profile_set is None:
        logger.info("No profiles are %s (deny all by default)", access_type)
    elif not profile_set:
        logger.info("All profiles are %s (no restrictions)", access_type)
    else:
        logger.info("%s profiles restricted to: %s", access_type.capitalize(), sorted(profile_set))


def _log_protected_profiles(access: ProfileAccessControl) -> None:
    """Say at startup which profiles the write denylist actually holds.

    The denylist is the operator's safety net for ``WRITABLE=ALL`` with a
    production profile on the same key; naming its members means a typo
    cannot sit silently unprotected. The entries are shape-validated by
    ``get_protected_profiles`` before this line is ever reached (see
    ``validate_configuration``).
    """
    if access.protected:
        logger.info("Protected profiles (writes denied even under ALL): %s", ", ".join(sorted(access.protected)))


def _log_access_control_settings() -> None:
    """Log current access control configuration."""
    access = load_profile_access_control()
    read_only = access.read_only

    if read_only:
        logger.info("Read-only mode is ENABLED - all write operations are disabled")

    _log_profile_access(access.readable, "readable")
    if not read_only:
        _log_profile_access(access.writable, "writable")
    _log_protected_profiles(access)


def validate_configuration() -> None:
    """Validate required configuration is present and valid.

    Raises:
        MissingApiKeyError: If no API key is configured. This is a
            ``ConfigurationError`` subclass, so a single
            ``except ConfigurationError`` also covers the invalid-value cases
            below.
        ConfigurationError: If configuration values are invalid.
    """
    if not get_api_key():
        _log_api_key_error()
        raise MissingApiKeyError(
            "NEXTDNS_API_KEY is required. Set the NEXTDNS_API_KEY environment "
            "variable or NEXTDNS_API_KEY_FILE pointing to a Docker secret."
        )

    get_http_timeout()
    get_download_max_bytes()
    get_request_max_bytes()
    get_rest_max_response_bytes()
    get_doh_max_response_bytes()
    get_api_base()
    get_tool_search_mode()
    strict_bool_env("NEXTDNS_READ_ONLY", "")
    strict_bool_env("NEXTDNS_GENERATIVE_UI", "off")
    is_download_escape_formulas_enabled()

    _log_access_control_settings()
