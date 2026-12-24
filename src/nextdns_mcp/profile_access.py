"""Profile access-control policy for the NextDNS MCP server.

This module owns the write-scoping environment: read-only mode, the
readable/writable profile lists, the protected-profile denylist, and the
immutable per-request snapshot (:class:`ProfileAccessControl`) every access
check runs against. ``nextdns_mcp.config`` re-exports these names, so existing
``nextdns_mcp.config`` imports keep resolving.

Two sentinels shape every access decision: ``None`` means "deny all" and an
empty set means "allow all". The distinction is documented on
:func:`parse_profile_list` and pinned by tests rather than re-shaped per call
site.

The boolean environment parsing (``parse_bool_env``) lives here because
``NEXTDNS_READ_ONLY`` is an access-control input, and a single token table
must serve every boolean environment variable so none of them parses the same
spelling differently.

SPDX-License-Identifier: MIT
"""

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache

from .constants import SAFE_PROFILE_ID_PATTERN
from .errors import ConfigurationError

logger = logging.getLogger(__name__)

ALLOW_ALL_PROFILES: frozenset[str] = frozenset()

BOOL_TRUE_TOKENS = frozenset(("true", "1", "yes", "on"))
BOOL_FALSE_TOKENS = frozenset(("false", "0", "no", "off", ""))
BOOL_TOKENS = BOOL_TRUE_TOKENS | BOOL_FALSE_TOKENS


def parse_bool_env(value: str) -> bool | None:
    """Parse a boolean environment value.

    Returns ``True``/``False`` for recognized tokens and ``None`` for any
    unrecognized value, so callers can distinguish "off" from a typo.
    """
    normalized = value.strip().lower()
    if normalized in BOOL_TRUE_TOKENS:
        return True
    if normalized in BOOL_FALSE_TOKENS:
        return False
    return None


def strict_bool_env(name: str, default: str, environ: Mapping[str, str] | None = None) -> bool:
    """Read one boolean env variable from ``environ`` (the process environment by default)."""
    raw = os.getenv(name, default) if environ is None else environ.get(name, default)
    parsed = parse_bool_env(raw)
    if parsed is None:
        raise ConfigurationError(f"Invalid {name}: {raw!r}. Expected one of {sorted(BOOL_TOKENS - {''})}.")
    return parsed


def _read_only_from_env(environ: Mapping[str, str] | None = None) -> bool:
    """Read NEXTDNS_READ_ONLY once from ``environ``, failing closed on an unrecognized token."""
    return strict_bool_env("NEXTDNS_READ_ONLY", "", environ)


def is_read_only(environ: Mapping[str, str] | None = None) -> bool:
    """Check if read-only mode is enabled in ``environ`` (the process environment by default).

    Per-request access checks call this without ``environ`` so a change to the
    process environment still takes effect on the next request; a server build
    passes its frozen configuration snapshot instead.
    """
    return _read_only_from_env(environ)


def _is_empty_profile_list(profile_str: str) -> bool:
    """Check if profile string is empty or whitespace."""
    return not profile_str or not profile_str.strip()


def _is_allow_all(profile_str: str) -> bool:
    """Check if profile string means 'allow all'."""
    return profile_str.strip().upper() == "ALL"


def normalized_profile_ids(raw: str) -> set[str]:
    """The comma-separated profile ids in ``raw``, stripped and lowercased.

    The one parsing rule every profile list in the environment goes through,
    so the writable/readable lists and the protected denylist cannot parse
    the same string differently.
    """
    return {p.strip().lower() for p in raw.split(",") if p.strip()}


def parse_profile_list(profile_str: str) -> set[str] | None:
    """Parse a comma-separated list of profile IDs into an access decision.

    Returns:
        None - deny everything (unset, empty, or a list that names no profile:
        ``",,,"`` is punctuation, not a grant);
        the empty set - allow everything (the literal ``ALL``/``all``);
        a non-empty set - exactly those ids, lowercased.

        The None/set() sentinel is the shape every caller in this module and
        the client consumes; the distinction is documented here and pinned by
        tests rather than re-shaped per call site.
    """
    if _is_empty_profile_list(profile_str):
        return None
    if _is_allow_all(profile_str):
        return set()
    ids = normalized_profile_ids(profile_str)
    if not ids:
        return None
    return ids


def _profile_list_env(name: str) -> set[str] | None:
    """Read one profile-list environment variable and parse it as an allowlist.

    The one place an allowlist is read from the environment, so the empty
    default and the parser cannot drift between the direct readers
    (``get_readable_profiles`` / ``get_writable_profiles``) and the snapshot
    loader that feeds the per-request access checks.

    Returns:
        The same shape as :func:`parse_profile_list`: ``None`` for deny all,
        the empty set for allow all, else the normalized ids.
    """
    return parse_profile_list(os.getenv(name, ""))


@dataclass(frozen=True)
class ProfileAccessControl:
    """Immutable snapshot of the profile access control environment.

    Every request takes exactly one snapshot (see
    :func:`load_profile_access_control`) and runs all of its access checks
    against it, so a change to the process environment that lands while a
    request is in flight cannot desynchronize the checks from each other or
    from the decision to send the request upstream.

    ``readable`` is the *combined* readable set (write implies read) and
    ``writable`` is the raw writable set; both use ``None`` for "deny all" and
    an empty set for "allow all".
    """

    read_only: bool
    readable: frozenset[str] | None
    writable: frozenset[str] | None
    protected: frozenset[str] = frozenset()

    def can_read(self, profile_id: str) -> bool:
        """Return whether the snapshot allows reading ``profile_id``."""
        if self.readable is None:
            return False
        if not self.readable:
            return True
        return profile_id.lower() in self.readable

    def can_write(self, profile_id: str) -> bool:
        """Return whether the snapshot allows writing ``profile_id``."""
        if self.read_only or self.writable is None:
            return False
        if profile_id.lower() in self.protected:
            return False
        if not self.writable:
            return True
        return profile_id.lower() in self.writable

    @property
    def any_readable(self) -> bool:
        """Whether the global (deny-all) read gate is open."""
        return self.readable is not None

    @property
    def any_writable(self) -> bool:
        """Whether the global (deny-all) write gate is open."""
        return not self.read_only and self.writable is not None


def get_protected_profiles() -> frozenset[str]:
    """Get the protected-profile denylist from ``NEXTDNS_PROTECTED_PROFILES``.

    Protected profiles are never writable, even when ``NEXTDNS_WRITABLE_PROFILES``
    is ``ALL``; reads are unaffected (writes-only by design, documented in
    docs/safety.md). Intended for data-bearing or production profiles that a
    test agent must not modify or delete.

    A denylist entry that cannot match any profile id is a configuration
    error, not an ignored entry: a typo in a *protection* list silently
    protects nothing, which is the worst possible failure mode for a
    denylist. The check runs at startup (``validate_configuration`` reads the
    access-control snapshot) and on each snapshot load, and says what the
    valid shape is.

    Returns:
        frozenset[str]: Lowercased profile IDs (empty when unset/empty).

    Raises:
        ConfigurationError: If any entry is not a valid profile-id shape.
    """
    return _parse_protected_profiles(os.getenv("NEXTDNS_PROTECTED_PROFILES", ""))


def _parse_protected_profiles(protected: str) -> frozenset[str]:
    """Validate and normalize a raw ``NEXTDNS_PROTECTED_PROFILES`` string."""
    ids = normalized_profile_ids(protected)
    invalid = sorted(pid for pid in ids if not SAFE_PROFILE_ID_PATTERN.match(pid))
    if invalid:
        raise ConfigurationError(
            f"NEXTDNS_PROTECTED_PROFILES contains entries that cannot match any profile id: {', '.join(invalid)}. "
            "Profile ids are 6 to 10 lowercase alphanumeric characters."
        )
    return frozenset(ids)


@lru_cache(maxsize=16)
def parse_profile_access_control(read_only: str, readable: str, writable: str, protected: str) -> ProfileAccessControl:
    """Parse the four raw ACL environment strings into one immutable snapshot.

    Pure function of its four string arguments, memoized on those exact strings
    so unchanged ACL settings reuse one frozen snapshot across requests while
    any change to a raw string produces a new snapshot immediately.
    """
    read_only_flag = parse_bool_env(read_only)
    if read_only_flag is None:
        raise ConfigurationError(
            f"Invalid NEXTDNS_READ_ONLY: {read_only!r}. Expected one of {sorted(BOOL_TOKENS - {''})}."
        )
    readable_set = parse_profile_list(readable)
    writable_set = None if read_only_flag else parse_profile_list(writable)
    return ProfileAccessControl(
        read_only=read_only_flag,
        readable=_combine_readable(readable_set, writable_set),
        writable=None if writable_set is None else frozenset(writable_set),
        protected=_parse_protected_profiles(protected),
    )


def parse_profile_access_from_mapping(environ: Mapping[str, str]) -> ProfileAccessControl:
    """Build a ``ProfileAccessControl`` from the four ACL keys of a mapping."""
    return parse_profile_access_control(
        environ.get("NEXTDNS_READ_ONLY", ""),
        environ.get("NEXTDNS_READABLE_PROFILES", ""),
        environ.get("NEXTDNS_WRITABLE_PROFILES", ""),
        environ.get("NEXTDNS_PROTECTED_PROFILES", ""),
    )


def load_profile_access_control() -> ProfileAccessControl:
    """Read the four ACL environment strings once and return a snapshot.

    Unchanged environment strings reuse the bounded cached snapshot from
    :func:`parse_profile_access_control`; a changed string applies on the very
    next call without any explicit invalidation step.
    """
    return parse_profile_access_from_mapping(os.environ)


def _combine_readable(readable: set[str] | None, writable: set[str] | None) -> frozenset[str] | None:
    """Combine the readable and writable sets into the effective readable set.

    Returns:
        None if nothing is readable (deny all), an empty frozenset if all
        profiles are readable (allow all), else the set of readable profile IDs.
    """
    if writable is None:
        return None if readable is None else frozenset(readable)

    if readable is None:
        return frozenset(writable)

    return _combine_set_readable(readable, writable)


def _combine_set_readable(readable: set[str], writable: set[str]) -> frozenset[str]:
    """Combine two explicitly configured sets.

    An empty set means ALL on either side, and ALL on either side makes every
    profile readable; otherwise the combination is readable plus writable
    (write implies read).
    """
    if not readable or not writable:
        return ALLOW_ALL_PROFILES
    return frozenset(readable | writable)


def get_readable_profiles() -> set[str] | None:
    """Get readable profile list from environment.

    Returns:
        None if empty/unset (deny all), empty set if "ALL" (allow all),
        or set of specific profile IDs
    """
    return _profile_list_env("NEXTDNS_READABLE_PROFILES")


def get_writable_profiles() -> set[str] | None:
    """Get writable profile list from environment.

    Returns:
        None if empty/unset (deny all), empty set if "ALL" (allow all),
        or set of specific profile IDs
    """
    if is_read_only():
        return None
    return _profile_list_env("NEXTDNS_WRITABLE_PROFILES")


def _mutable_profile_set(profiles: frozenset[str] | None) -> set[str] | None:
    """Copy a snapshot frozenset into a fresh set, keeping the ``None`` sentinel.

    The snapshot holds frozensets so no caller can mutate the decision another
    check already made; the convenience accessors hand back a mutable copy.
    ``None`` means deny all and must survive the copy as ``None`` - rewriting
    it to an empty set would read as allow all.
    """
    return None if profiles is None else set(profiles)


def get_readable_profiles_set() -> set[str] | None:
    """Get the set of profiles that are allowed to be read.

    Convenience wrapper that takes a fresh snapshot; callers performing
    several checks for one request should take a single snapshot with
    :func:`load_profile_access_control` instead.

    Returns:
        None if no profiles are readable (deny all),
        empty set if all profiles are readable (allow all),
        or set of specific profile IDs
    """
    return _mutable_profile_set(load_profile_access_control().readable)


def get_writable_profiles_set() -> set[str] | None:
    """Get the set of profiles that are allowed to be written to.

    Convenience wrapper that takes a fresh snapshot; callers performing
    several checks for one request should take a single snapshot with
    :func:`load_profile_access_control` instead.

    Returns:
        None if no profiles are writable (deny all),
        empty set if all profiles are writable (allow all),
        or set of specific profile IDs
    """
    return _mutable_profile_set(load_profile_access_control().writable)


def can_read_profile(profile_id: str) -> bool:
    """Check if a profile can be read.

    Convenience wrapper around a fresh snapshot; see
    :func:`load_profile_access_control`.

    Args:
        profile_id: The profile ID to check

    Returns:
        True if the profile can be read, False otherwise
    """
    return load_profile_access_control().can_read(profile_id)


def can_write_profile(profile_id: str) -> bool:
    """Check if a profile can be written to.

    Convenience wrapper around a fresh snapshot; see
    :func:`load_profile_access_control`.

    Args:
        profile_id: The profile ID to check

    Returns:
        True if the profile can be written to, False otherwise
    """
    return load_profile_access_control().can_write(profile_id)
