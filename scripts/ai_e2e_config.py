"""Actor (harness) configuration for the NextDNS MCP E2E harness.

SPDX-License-Identifier: MIT

Everything the actor half of the run needs before a subprocess starts:

* the tool catalog the actor is measured against (``allowed_tools``, read from
  the shipped server rather than typed out) and the tool -> endpoint mapping
  (``_endpoint``, resolved from the shipped OpenAPI document);
* the default MCP-server launch description and harness command template, the
  placeholders both expand (``render_argv``), and the call-log filename the
  server writes and the harness reads back (``CALL_LOG_NAME``);
* :class:`HarnessConfig` — the explicit, overridable JSON/env description of a
  run — and the generated per-run MCP client config (``write_mcp_config``);
* the fail-closed profile-protection probe that denies the actor every
  pre-existing profile before the run may start, and the shared ``_progress``
  printer.

Split out of ``ai_e2e_harness.py``; that module re-exports these names so the
existing import paths (and the unit tests, which import it as
``scripts.ai_e2e_harness``) keep working.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from nextdns_mcp.config import get_api_base, get_api_key, is_generative_ui_enabled, is_read_only
from nextdns_mcp.constants import SYNTHETIC_TOOL_NAMES
from nextdns_mcp.errors import ConfigurationError
from nextdns_mcp.profile_access import normalized_profile_ids
from scripts import ai_e2e_common as common
from scripts.ai_e2e_checklist import CALL_LOG_NAME

_REPO_ROOT = Path(__file__).resolve().parents[1]


def allowed_tools(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """The tool names this run's server can publish, for the env it will get.

    The set is not static. ``NEXTDNS_READONLY`` hides the write tools and
    ``NEXTDNS_GENERATIVE_UI_MCP`` hides the UI components, so the allowlist
    that rejects an unannounced call, and the comparison against what the
    server announced, both have to be the set *this* server publishes. A
    cached or import-time snapshot is another environment that disagrees
    with the one the child got, and it fails as a tool-not-found denial
    that reads like the model misbehaved.
    """
    from nextdns_mcp.server import published_tool_names

    resolved = os.environ if env is None else env
    return frozenset(
        published_tool_names(
            generative_ui_enabled=is_generative_ui_enabled(resolved),
            read_only=is_read_only(resolved),
        )
    )


# The actor-side tool names that are not part of the server catalog: opencode's
# own built-ins plus this server's progressive-disclosure pair, derived from
# ``nextdns_mcp.constants.SYNTHETIC_TOOL_NAMES`` so the pair is named once (issue #1009).
_BUILTIN_TOOLS = (
    frozenset({"execute", "glob", "read", "write", "edit", "bash", "search", "websearch", "patch"})
    | SYNTHETIC_TOOL_NAMES
)


DEFAULT_SERVER = {
    "command": sys.executable,
    "args": ["-m", "nextdns_mcp.server"],
    "cwd": str(_REPO_ROOT),
    "env": {"PYTHONPATH": str(_REPO_ROOT / "src"), "MCP_TRANSPORT": "stdio"},
}

DEFAULT_HARNESS_COMMAND = [
    "opencode",
    "run",
    "--standalone",
    "--format",
    "json",
    "--auto",
    "--model",
    "{model}",
    "--title",
    "nextdns-e2e",
    "{prompt}",
]

PLACEHOLDER_PROMPT = "{prompt}"
PLACEHOLDER_MODEL = "{model}"
PLACEHOLDER_WORKDIR = "{workdir}"
PLACEHOLDER_CONFIG_FILE = "{config_file}"
PLACEHOLDER_SERVER_COMMAND = "{server_command}"
PLACEHOLDER_SERVER_ENV = "{server_env}"

# How the API key reaches the MCP server: as a reference the actor's own config
# loader expands, never as the value. The key is in the actor process's environment
# already (the harness starts it from this process's environment), so inlining it
# into the server env — which is serialized into the ``{server_env}`` placeholder,
# the actor's argv, and the run report — only ever added a way for it to be read off
# ``ps`` or a logged command line.
ENV_REF_API_KEY = "{env:NEXTDNS_API_KEY}"
_ENV_REF = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env_refs(env: dict[str, Any]) -> dict[str, str]:
    """Expand ``{env:NAME}`` references against this process's environment.

    The config deliberately holds references (see ``ENV_REF_API_KEY``), but the
    lifecycle MCP server the harness launches for its own profile bookkeeping has
    no config loader in front of it to expand them, so it gets the values here.
    """
    expanded = {str(k): str(v) for k, v in (env or {}).items()}
    return {name: _ENV_REF.sub(lambda m: os.environ.get(m.group(1), ""), value) for name, value in expanded.items()}


def _credential_suppressed(server: dict[str, Any]) -> bool:
    """True when the config DECLARES a credential that resolves to nothing.

    The decision is taken on the resolved, ``{env:...}``-expanded, stripped value
    rather than the raw string's truthiness: a whitespace-only key and a reference
    to a missing variable are both "declared but empty", and
    :func:`_effective_api_key` already treats them that way for the probe and the
    measuring client. Without the same answer for the environment the child server
    is built from, the child authenticates from ``NEXTDNS_API_KEY_FILE`` and writes
    under ``NEXTDNS_WRITABLE_PROFILES=ALL`` on an account the probe never protected
    and the measurement never read.
    """
    declared = {str(k): str(v) for k, v in (server.get("env") or {}).items()}
    if "NEXTDNS_API_KEY" not in declared:
        return False
    return not _expand_env_refs(declared).get("NEXTDNS_API_KEY", "").strip()


def _key_file_unusable_for_run(server: dict[str, Any], config: HarnessConfig | None) -> bool:
    """Whether the serialized server env must stop naming NEXTDNS_API_KEY_FILE.

    Two ways a run ends up with no credential of its own, and both have to reach
    the environment opencode spawns the ACTOR's server from (this is that map,
    not a launch map): the config declares a credential that resolves to nothing,
    or the probe already ANSWERED "no credential" for this run
    (``run_probe_api_key == ""``). The second is the timing case the first misses:
    a config that names only ``NEXTDNS_API_KEY_FILE``, whose file is absent or
    empty when the probe runs, has no credential to protect an account with — if
    the path stayed in the generated config, a file mounted or restored mid-run
    would authenticate the actor's server as an account whose profiles were never
    listed, with NEXTDNS_WRITABLE_PROFILES=ALL in force.
    """
    if config is not None and config.run_probe_api_key == "":
        return True
    return _credential_suppressed(server)


def _redacted_server_env(server: dict[str, Any], config: HarnessConfig | None = None) -> dict[str, str]:
    """The server's environment with the API key reduced to its ``{env:...}`` reference.

    Anything built from the server env that can LEAVE this process — the generated
    client config, the ``{server_env}`` placeholder, the report's command line —
    goes through here, so an ``--config`` file that inlined a real key cannot
    smuggle it into the actor's argv either.

    It is a serialization view, not a launch environment: only opencode expands the
    reference written here, so a stdio child the harness launches itself must be
    started from :func::`child_server_env` instead. Pass the run's ``config`` so a
    run with no credential also stops handing the key file to opencode
    (:func:`_key_file_unusable_for_run`).
    """
    env = {str(k): str(v) for k, v in (server.get("env") or {}).items()}
    if env.get("NEXTDNS_API_KEY"):
        env["NEXTDNS_API_KEY"] = ENV_REF_API_KEY
    if _key_file_unusable_for_run(server, config):
        env.pop("NEXTDNS_API_KEY_FILE", None)
    return _serialize_pinned_base(env, config)


def _serialize_pinned_base(env: dict[str, str], config: HarnessConfig | None) -> dict[str, str]:
    """Write the base this run's probe answered for into the SERIALIZED server env.

    The configured value is often a ``{env:NAME}`` reference, and opencode expands
    references itself when it loads the document — with the server's own
    ``environment`` entry taking precedence over the actor process's inherited
    environment for the server it spawns. So leaving the reference in place lets a
    host that moves after the probe reach the actor's server: the probe protected
    one account's profiles, the child writes to another's. The base is not a
    secret, so the validated answer is written literally; the key stays a reference
    (SEC-4).
    """
    if config is None or not config.run_probe_api_base:
        return env
    env["NEXTDNS_API_BASE"] = config.run_probe_api_base
    return env


def effective_child_env(server: dict[str, Any], config: HarnessConfig | None = None) -> dict[str, str]:
    """The environment the in-process stdio server actually gets.

    A subprocess inherits this process's environment and then has the
    config's ``server.env`` overlaid on it, after ``{env:NAME}`` references
    are expanded. The probe, the MeasureClient, the actor child and the
    tool allowlist all have to read the account and modes out of that same
    map. Anything that reads ``os.environ`` instead answers for a *different*
    server — which is what let one run probe a profile on account A, protect
    account A, protect the plot profile on A, and then measure and write on
    account B while reporting B's profile as protected.

    ``NEXTDNS_API_KEY`` is materialized through the server's own resolver,
    ``get_api_key``: the child resolves its credential that way, including the
    ``NEXTDNS_API_KEY_FILE`` fallback, so a probe that looked only at the
    variable would guard no account while the child wrote under
    ``NEXTDNS_WRITABLE_PROFILES=ALL``. An empty key the config *declares* is the
    one case where the resolver's precedence is overridden: it means "no
    credential", and it has to suppress the file fallback for the child as well
    or the run writes on an account nothing protected.

    ``config`` carries the run's pinned account (see
    :func:`_pin_run_account`): once the probe has answered, every caller that
    needs the run's environment passes its config and reads the pinned
    credential and base instead of re-resolving — ``get_api_key`` rereads the
    key file on every call, so an unpinned read after a mid-run rotation would
    answer for another account. A caller with no config (a test, a diagnostic)
    reads a fresh resolution and says so by passing none.
    """
    declared = {str(k): str(v) for k, v in (server.get("env") or {}).items()}
    ambient = {str(k): str(v) for k, v in os.environ.items()}
    # Only config-authored values carry {env:NAME} references. Expanding the
    # merged map would rewrite an inherited variable that legitimately contains
    # that literal (a secret, a prompt template) — the child inherits those
    # verbatim, so the probe would read a value the child never got.
    env = {**ambient, **_expand_env_refs(declared)}
    env["NEXTDNS_API_KEY"] = _run_credential(env, declared, config)
    return _pin_run_account(env, config)


def _run_credential(env: dict[str, str], declared: dict[str, str], config: HarnessConfig | None) -> str:
    """The credential for this map: the run's pinned answer if it has one, else a fresh resolution.

    A pinned answer is read, never re-resolved: ``get_api_key`` rereads
    ``NEXTDNS_API_KEY_FILE`` on every call, so resolving first and overwriting
    afterwards reads a secret the run already ruled out and logs "API key file
    not found" once per consumer when the file has rotated away.
    """
    if config is not None and config.run_probe_api_key is not None:
        return config.run_probe_api_key
    return _effective_api_key(env, "NEXTDNS_API_KEY" in declared)


def child_server_env(server: dict[str, Any], config: HarnessConfig | None = None) -> dict[str, str]:
    """The environment a harness-launched stdio MCP server starts with.

    Built from :func:`effective_child_env`, never from the declared
    ``server.env`` alone. MCP's ``stdio_client`` launches the child with
    ``get_default_environment()`` (HOME/PATH/…) updated by the transport env,
    so a declared-only map drops the ambient environment entirely: the
    lifecycle server (``createProfile`` / ``deleteProfile`` on a targeted run)
    would resolve no credential — or a key-file one — while the probe and the
    measuring client guarded the ambient account. A stdio child has no config
    loader, so the ``{env:NAME}`` references are expanded here as well (only
    opencode expands them itself, for the actor's server, SEC-4).

    The :func:`_credential_suppressed` rule rides on top: a declared-but-empty
    key stays empty and the key file is removed, so the child cannot
    authenticate from the file on an account nothing protected.
    """
    env = effective_child_env(server, config)
    if _credential_suppressed(server):
        env["NEXTDNS_API_KEY"] = ""
        env.pop("NEXTDNS_API_KEY_FILE", None)
    return env


def get_api_base_or_empty(env: dict[str, str]) -> str:
    """The API base for a run that will not use one; "" when it is unusable.

    The no-credential probe path still has to record an answer for the base, but
    a malformed base cannot abort there the way it aborts a key-bearing probe:
    there is no listing to fail closed over, and "" simply means "no answer to
    pin", which leaves consumers on their own resolution — of nothing.
    """
    try:
        return get_api_base(env)
    except ConfigurationError:
        return ""


def _pin_run_account(env: dict[str, str], config: HarnessConfig | None = None) -> dict[str, str]:
    """Overlay the credential and base the current run's probe answered for.

    The credential overlay is applied by :func:`effective_child_env` before it
    would resolve one; this is the base overlay and the backstop for a map built
    without going through it. An
    empty pinned key IS an answer: the probe found no credential for this run,
    and no consumer may resolve one for itself afterwards.
    """
    if config is None:
        return env
    if config.run_probe_api_key is not None:
        env["NEXTDNS_API_KEY"] = config.run_probe_api_key
        # An empty answer means "no credential for this run", and the file has
        # to go with it: get_api_key would fall back to it and the child would
        # authenticate as an account this probe never listed.
        if not config.run_probe_api_key:
            env.pop("NEXTDNS_API_KEY_FILE", None)
    if config.run_probe_api_base:
        env["NEXTDNS_API_BASE"] = config.run_probe_api_base
    return env


def _effective_api_key(env: dict[str, str], key_declared: bool) -> str:
    """The credential the child server will authenticate with, resolved once.

    ``get_api_key`` is the server's own resolver, ``NEXTDNS_API_KEY_FILE``
    fallback included. A declared-but-empty override is the one case where its
    precedence is overridden: the config said "no key", and that has to suppress
    the file fallback for the child too, or the child writes under
    ``NEXTDNS_WRITABLE_PROFILES=ALL`` on an account the probe never protected and
    the measurement never read.
    """
    if key_declared and not env.get("NEXTDNS_API_KEY", "").strip():
        return ""
    return get_api_key(env) or ""


def step_range(start: str | None, end: str | None, total: int) -> str:
    """The start/end shorthand as an inclusive range, or "" when neither bound is set.

    The pre-run selection echo and the run's own selection render the same
    shorthand from the same args. Two copies would drift, and the printed
    selection would then name a range the run never executed.
    """
    if not (start or end):
        return ""
    return f"{start or 1}-{end or total}"


@dataclass
class HarnessConfig:
    """Explicit, overridable description of the actor run.

    ``command`` is the harness command template; the harness is whatever MCP
    client it names. ``server`` is the MCP server the actor must mount — the
    actor's tool surface comes from this server, launched over stdio by the
    harness itself (natively), never through the measuring script.
    """

    command: list[str] = field(default_factory=lambda: list(DEFAULT_HARNESS_COMMAND))
    model: str = ""
    profile_name: str = ""
    prompt: str = ""
    workdir: str = ""
    server: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULT_SERVER))
    timeout_s: float = 7200.0
    step_timeout_s: float = 300.0
    verbose: bool = False
    # opencode mounts MCP servers through Code Mode unless told otherwise: the
    # model's only native tool is `execute`, and this server's tools are JS
    # bindings inside it. False registers them natively as `nextdns_<tool>`.
    # Off by default: a live run lost a step to a code-mode body written as
    # `async () => { ... }`, which evaluates to a function, calls nothing, and
    # is reported by the client as a successful call returning `null`. Native
    # registration removes that layer while leaving progressive disclosure
    # (nextdns_search_tools / nextdns_call_tool) exactly what is measured.
    codemode: bool = False
    steps: str = ""
    start_step: str = ""
    end_step: str = ""
    # Profiles the protection probe added to NEXTDNS_PROTECTED_PROFILES during
    # this run. The probe protects the whole account before anything is built,
    # which makes that list an account-wide read DENYLIST unless the reader can
    # tell probe-written ids apart from operator-written ones. Plot selection
    # reads only this delta: it must be able to find a data-bearing profile to
    # read, and must not pick one the operator protected on purpose.
    auto_protected: frozenset[str] = frozenset()
    # What the CURRENT run wrote into ``server["env"]``, so the next run's
    # ``_begin_run`` can undo exactly those writes and nothing else: the ids it
    # appended to NEXTDNS_PROTECTED_PROFILES, and the NEXTDNS_PLOT_PROFILE it
    # selected (with the value that stood before it). None means no run is in
    # progress — config loading writes operator-requested protections and is not
    # journaled. The revert is the inverse of each recorded write, so a value the
    # caller added or changed between runs is left standing, and the map a caller
    # owns is never mutated: a revert swaps in a fresh dict.
    run_env_writes: dict[str, _RunEnvWrite] | None = field(default=None, repr=False, compare=False)
    # The credential and API base the fail-closed probe ANSWERED for, pinned for
    # the duration of one run (cleared by ``_begin_run`` at the next one). Every consumer — the measuring client, the
    # actor's child env, the lifecycle stdio server, cleanup's REST delete —
    # otherwise resolves them again, and each resolution rereads
    # NEXTDNS_API_KEY_FILE: a credential that rotates mid-run would let a child
    # write through NEXTDNS_WRITABLE_PROFILES=ALL to an account whose existing
    # profiles the probe never protected. None means no probe has answered this
    # run (a standalone run_actor caller), and "" is an answer: the config
    # declared no credential.
    run_probe_api_key: str | None = field(default=None, repr=False, compare=False)
    run_probe_api_base: str = field(default="", repr=False, compare=False)
    # The baseline denylist as the OPERATOR stated it, re-read at every run entry
    # (``_begin_run``) from the caller's current input, after the previous run's
    # writes are undone and before this run adds its own. ``load`` also captures
    # it, so a config that never runs still answers. ``auto_protected`` is
    # measured against this, never against whatever ``server.env`` holds when the
    # probe finishes: by then the run's own writes are in the map, and a
    # run-written id counted as operator intent would leave a profile the operator
    # protects eligible for automatic plot/log reads.
    operator_protected: frozenset[str] | None = None

    def _range_part(self, total: int) -> str:
        """The start_step/end_step shorthand as a range, or "" when unused."""
        return step_range(self.start_step, self.end_step, total)

    def step_selection(self, total: int) -> str:
        """The selection string for a checklist of ``total`` steps."""
        return common._join_selection(self.steps if self.steps.strip() else "", self._range_part(total))

    @classmethod
    def load(cls, path: str | None) -> HarnessConfig:
        """Build a HarnessConfig from a JSON file (if given) layered over env."""
        cfg = cls()
        if path:
            _apply_config_file(cfg, json.loads(Path(path).read_text(encoding="utf-8")))
        # The operator's denylist, before this process adds anything of its own:
        # the config file's server.env plus the environment variable the ACL
        # passthrough will copy in. Everything after this line is run-written,
        # and run-written ids must land in the probe's delta, not in this set.
        cfg.operator_protected = _operator_protected_baseline(cfg)
        _apply_harness_env_overrides(cfg)
        _apply_server_env_overrides(cfg)
        _apply_server_env_defaults(cfg)
        # The data-bearing profile used for plots/log-download steps is only
        # ever read by the actor; protect it against hallucinated writes
        # (e.g. deleteProfile with the wrong id) even under ALL.
        # the child's environment, not this process's — ``--config``/server.env
        # is an override of this process environment, and protecting the
        # ambient id while the server was told another profile is the plot
        # profile protects a profile the run will never read.
        if plot_pid := effective_child_env(cfg.server, cfg).get("NEXTDNS_PLOT_PROFILE"):
            _protect_server_profile(cfg, plot_pid.strip())
        # Loading stays pure: no network, no mutation of os.environ. The
        # fail-closed profile-protection probe runs in the run entrypoint
        # (run_harness / ai_e2e_cli._run_and_finalize) before anything is
        # built or measured, so a wrong-environment run still aborts before
        # it can write — but config loading alone does not issue a request.
        return cfg

    def effective_env(self) -> dict[str, str]:
        """The environment the run's server gets — the probe's and the measurement's.

        Carries the credential and base the probe answered for, once it has
        answered: every consumer that builds its client from this map (the
        measuring client, the actor's child env, teardown's REST path) then
        reads one answer instead of re-resolving — a key file reread mid-run
        would otherwise point part of the run at another account.
        """
        return effective_child_env(self.server, self)

    def adopt_run_answer(self, source: HarnessConfig) -> None:
        """Carry this run's pinned account onto a config derived from it.

        ``run_harness_scoped`` launches the actor from a per-step config that
        copies the command, model and server spec but is not this config. The
        pinned credential and base are part of the server spec's meaning — a
        child built from the copy resolves them again, rereading a key file
        that may have rotated since the probe answered. Everything the probe
        answered for has to travel with the copy.
        """
        self.run_probe_api_key = source.run_probe_api_key
        self.run_probe_api_base = source.run_probe_api_base
        self.auto_protected = source.auto_protected
        self.operator_protected = source.operator_protected

    def render_argv(self, values: dict[str, str]) -> list[str]:
        """Expand the command template's placeholders into a concrete argv."""
        return render_argv(self.command, values)


_FILE_STR_FIELDS = ("model", "prompt", "profile_name", "workdir", "start_step", "end_step", "steps")
_FILE_FLOAT_FIELDS = ("timeout_s", "step_timeout_s")
_SERVER_ACL_VARS = (
    "NEXTDNS_READABLE_PROFILES",
    "NEXTDNS_WRITABLE_PROFILES",
    "NEXTDNS_DEFAULT_PROFILE",
    "NEXTDNS_TOOL_SEARCH",
    "NEXTDNS_PROTECTED_PROFILES",
)


def _apply_file_strings(cfg: HarnessConfig, data: dict[str, Any]) -> None:
    for name in _FILE_STR_FIELDS:
        if name in data:
            setattr(cfg, name, str(data[name]))


def _apply_file_floats(cfg: HarnessConfig, data: dict[str, Any]) -> None:
    for name in _FILE_FLOAT_FIELDS:
        if name in data:
            setattr(cfg, name, float(data[name]))


def _apply_server_env_field(cfg: HarnessConfig, srv: dict[str, Any]) -> None:
    if "env" not in srv or not isinstance(srv["env"], dict):
        return
    cfg.server["env"] = {str(k): str(v) for k, v in srv["env"].items()}


def _apply_server_file_values(cfg: HarnessConfig, srv: dict[str, Any]) -> None:
    if "command" in srv:
        cfg.server["command"] = str(srv["command"])
    if "args" in srv:
        cfg.server["args"] = [str(a) for a in srv["args"]]
    if "cwd" in srv:
        cfg.server["cwd"] = str(srv["cwd"])
    _apply_server_env_field(cfg, srv)


def _apply_config_file(cfg: HarnessConfig, data: dict[str, Any]) -> None:
    """The JSON file's values, layered over the defaults."""
    if "command" in data:
        cfg.command = _as_argv(data["command"])
    _apply_file_strings(cfg, data)
    _apply_file_floats(cfg, data)
    if isinstance(data.get("server"), dict):
        _apply_server_file_values(cfg, data["server"])


def _apply_harness_env_overrides(cfg: HarnessConfig) -> None:
    if cmd := os.environ.get("NEXTDNS_E2E_HARNESS_CMD"):
        cfg.command = _as_argv(cmd)
    if env_model := os.environ.get("NEXTDNS_E2E_MODEL"):
        cfg.model = env_model
    if env_profile := os.environ.get("NEXTDNS_E2E_PROFILE_NAME"):
        cfg.profile_name = env_profile


def _apply_server_env_overrides(cfg: HarnessConfig) -> None:
    if srv_python := os.environ.get("NEXTDNS_MCP_PYTHON"):
        cfg.server["command"] = srv_python
    if srv_args := os.environ.get("NEXTDNS_MCP_ARGS"):
        cfg.server["args"] = srv_args.split()
    if srv_cwd := os.environ.get("NEXTDNS_MCP_CWD"):
        cfg.server["cwd"] = str(srv_cwd)


def _apply_server_env_defaults(cfg: HarnessConfig) -> None:
    """The child server's env: key reference, API base, and the ACL passthrough."""
    cfg.server["env"] = dict(cfg.server["env"])
    if os.environ.get("NEXTDNS_API_KEY"):
        cfg.server["env"].setdefault("NEXTDNS_API_KEY", ENV_REF_API_KEY)
    cfg.server["env"].setdefault("NEXTDNS_API_BASE", common.api_base())
    for var in _SERVER_ACL_VARS:
        if val := os.environ.get(var):
            cfg.server["env"].setdefault(var, val)


def _as_argv(value: Any) -> list[str]:
    """Accept either a JSON array or a shell-ish string and return an argv list."""
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str) and value.strip():
        return cast(list[str], value.split())
    return list(DEFAULT_HARNESS_COMMAND)


def _expand_tokens(template: list[str], values: dict[str, str]) -> list[str]:
    pattern = re.compile("|".join(re.escape(key) for key in values)) if values else None
    return [pattern.sub(lambda m: values[m.group(0)], tok) if pattern else tok for tok in template]


def _is_dangling_flag(rendered: list[str], index: int) -> bool:
    return rendered[index].startswith("-") and index + 1 < len(rendered) and rendered[index + 1] == ""


def _drop_empty_flags(rendered: list[str]) -> list[str]:
    """Drop tokens that rendered empty, and any flag left without its value."""
    argv: list[str] = []
    for index, tok in enumerate(rendered):
        if tok == "" or _is_dangling_flag(rendered, index):
            continue
        argv.append(tok)
    return argv


def render_argv(template: list[str], values: dict[str, str]) -> list[str]:
    """Expand placeholders in a command template into a concrete argv.

    A placeholder that renders to the empty string drops its token; a flag
    (a token starting with ``-``) whose value token rendered empty is dropped
    along with it — so e.g. ``["--model", "{model}"]`` vanishes entirely when
    no model is configured, instead of leaving a dangling ``--model``.

    One pass, never one pass per placeholder: a substituted value (the prompt
    is model-authored text) that happens to contain a placeholder token must
    not be re-scanned as a template, or a prompt spelling ``{server_env}``
    would smuggle the server environment into the rendered argv.
    """
    rendered = _expand_tokens(template, values)
    return _drop_empty_flags(rendered)


class HarnessAbortError(RuntimeError):
    """The run cannot be made safe, so it must not start (or must not continue).

    Raised by the profile-protection probe when the pre-existing profile set
    cannot be established. Continuing without it would hand the actor an
    ALL-writable server that real profiles are only nominally protected from,
    so the failure is fatal to the run, never a warning line.
    """


# A listing that yields this many cursors without ending is a runaway
# pagination loop (the API hands back fresh unique cursors forever), not a
# real account: unique cursors would otherwise spin the probe forever.
_MAX_PROFILE_PAGES = 10_000


class _PaginationError(RuntimeError):
    """A listing walk could not complete: its cursor cycled or never ended.

    The shared pagination bookkeeping (``_ProfilePagination``) reports both
    failure shapes with this base class so each caller can keep its own
    outcome — the startup probe's fatal abort versus the measuring half's
    indeterminate result — without re-deciding what counts as a cycle.
    """


class _PaginationLoopedError(_PaginationError):
    """The listing handed back a cursor it had already handed back."""

    def __init__(self, cursor: str) -> None:
        super().__init__(cursor)
        self.cursor = cursor


class _PaginationExhaustedError(_PaginationError):
    """The listing did not end within the page cap."""


class _ProfilePagination:
    """The shared cursor-cycle bookkeeping of a profile-listing walk.

    Both walks of the profile listing — the startup probe's in
    ``_profile_rows_from_listing`` and the measuring half's in
    ``_all_profile_rows`` — accumulate rows page by page, refuse a cursor
    that repeats (a server-side cycle, not the end of the list), and stop a
    listing that never ends after ``_MAX_PROFILE_PAGES`` pages. That
    bookkeeping lives here, once; the callers keep only how a failure is
    reported (a fatal ``HarnessAbortError`` at startup, ``None`` mid-run).

    Feed each page's ``(rows, next_cursor)`` to :meth:`advance`. It extends
    :attr:`rows` and answers the cursor to fetch next, or ``None`` when the
    listing ended. A repeated cursor raises :class:`_PaginationLoopedError`;
    exhausting the page cap raises :class:`_PaginationExhaustedError`.
    """

    def __init__(self) -> None:
        self.rows: list[Any] = []
        self.cursor: str | None = None
        self._seen_cursors: set[str] = set()
        self._pages_left = _MAX_PROFILE_PAGES

    def advance(self, page_rows: list[Any], next_cursor: str | None) -> str | None:
        """Record one fetched page; return its next cursor, or None at the end.

        The page cap is spent when the last permitted page still asks for a
        follow-up, matching a ``range(_MAX_PROFILE_PAGES)`` loop: a listing
        that ends exactly on the cap page completes, one that asks for page
        cap+1 raises :class:`_PaginationExhaustedError` without it being
        fetched.
        """
        self.rows.extend(page_rows)
        self._pages_left -= 1
        if next_cursor is None:
            return None
        if next_cursor in self._seen_cursors:
            raise _PaginationLoopedError(next_cursor)
        self._seen_cursors.add(next_cursor)
        self.cursor = next_cursor
        if self._pages_left <= 0:
            raise _PaginationExhaustedError
        return next_cursor


def _probe_httpx() -> Any:
    try:
        import httpx as httpx_module
    except ImportError as exc:
        raise HarnessAbortError(
            "profile-protection probe requires httpx, which is not importable; "
            "refusing to start a key-bearing run without pre-existing profile protection"
        ) from exc
    return httpx_module


def _probe_page(
    client: Any, api_base: str, api_key: str, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    params = {"cursor": cursor} if cursor else {}
    resp = client.get(f"{api_base}/profiles", headers={"X-Api-Key": api_key}, params=params, timeout=10.0)
    resp.raise_for_status()
    return _validated_profile_page(resp.json())


def _profile_rows_from_listing(client: Any, api_base: str, api_key: str) -> list[dict[str, Any]]:
    """Every row of the account's profile listing, following its cursor.

    FAIL CLOSED: a cursor that repeats or a listing that never ends raises
    ``HarnessAbortError`` — the probe must not protect a partial set and let
    the run start anyway. The cycle bookkeeping is the shared
    ``_ProfilePagination``; only this fatal translation is the probe's own.
    """
    pagination = _ProfilePagination()
    try:
        while True:
            page_rows, next_cursor = _probe_page(client, api_base, api_key, pagination.cursor)
            if pagination.advance(page_rows, next_cursor) is None:
                return pagination.rows
    except _PaginationLoopedError as exc:
        raise HarnessAbortError(
            f"profile-protection probe pagination looped (cursor {exc.cursor!r} repeated); refusing to "
            "run with an unknown pre-existing profile set — set NEXTDNS_PROTECTED_PROFILES "
            "explicitly or fix the API"
        ) from exc
    except _PaginationExhaustedError as exc:
        raise HarnessAbortError(
            f"profile-protection probe did not exhaust the listing within {_MAX_PROFILE_PAGES} pages; "
            "refusing to run with an unknown pre-existing profile set — set "
            "NEXTDNS_PROTECTED_PROFILES explicitly or fix the API"
        ) from exc


def _profile_protection_probe(cfg: HarnessConfig) -> None:
    """Protect every profile that already exists on the account; FAIL CLOSED.

    The probe's answer is what keeps a wrong-id write from reaching a real
    profile. A probe that "fails open" (logs and continues) leaves the run
    holding NEXTDNS_WRITABLE_PROFILES=ALL with an incomplete protected list —
    the exact misconfiguration this step exists to prevent. So every failure
    mode is fatal: a missing httpx, a transport error, a non-2xx answer, an
    unparseable body, a malformed page (missing/null/non-list ``data``, a row
    that is not an object with an ``id``, a cursor that is present but not a
    non-empty string), a cursor that repeats, or a listing that never ends —
    each raises :class:`HarnessAbortError` and ``main`` reports the aborted
    run with a non-zero exit. A run that never starts cannot write to a
    profile it was never told to protect.
    """
    # Re-anchor the config BEFORE anything reads server.env: on a reused config
    # the previous run's denylist is still in that map, and the baseline below
    # would read it as operator intent (shrinking auto_protected to only newly
    # listed ids and excluding every data-bearing profile from plot selection).
    _begin_run(cfg)
    env = effective_child_env(cfg.server)
    api_key = env.get("NEXTDNS_API_KEY")
    if not api_key:
        # "No credential" is itself the answer for this run, and it has to be
        # pinned: without it every later consumer resolves the credential again,
        # and a key file mounted (or restored by a rotation) AFTER this probe
        # would authenticate the measuring client, the actor's server and the
        # lifecycle server as an account this probe never listed — with
        # NEXTDNS_WRITABLE_PROFILES=ALL in force. A later run still re-probes:
        # _begin_run clears the pin at every run entry, so a key file populated
        # between runs is found then, and protected then.
        cfg.run_probe_api_key = ""
        cfg.run_probe_api_base = get_api_base_or_empty(env)
        return
    try:
        api_base = get_api_base(env)
    except ConfigurationError as exc:
        # A malformed base is a probe failure like every other failure mode:
        # the contract is HarnessAbortError, so a direct run_harness caller
        # gets the documented fail-closed abort rather than a bare
        # ConfigurationError escaping the probe.
        raise HarnessAbortError(
            f"profile-protection probe refused the configured NEXTDNS_API_BASE ({exc}); "
            "refusing to run with an unknown pre-existing profile set"
        ) from exc
    # Pin the run's account the moment both halves of it have resolved:
    # every later consumer (the measuring client, the actor's child env, the
    # lifecycle stdio server, teardown's REST delete) reads the pinned answer
    # instead of re-resolving, and get_api_key rereads NEXTDNS_API_KEY_FILE on
    # every call — a credential that rotates mid-run would otherwise send part
    # of the run to an account this probe never listed, writes allowed. The
    # listing below is the last consumer of the unpinned resolution; a failed
    # listing aborts the run, and the next entry clears the pins again.
    cfg.run_probe_api_key = api_key
    cfg.run_probe_api_base = api_base
    rows = _probe_listing(_probe_httpx(), api_base, api_key)
    # The baseline is the operator's denylist as it stands at this run's entry
    # (_begin_run re-reads it there), never the load-time snapshot: a caller who
    # protects one more profile between runs must not have their id counted as
    # this probe's own write and thereby re-opened to plot/log discovery.
    _record_protected_rows(cfg, rows, cfg.operator_protected or frozenset())


def _probe_listing(client: Any, api_base: str, api_key: str) -> list[dict[str, Any]]:
    """Fetch every page, translating transport/shape failures into a fail-closed abort."""
    try:
        return _profile_rows_from_listing(client, api_base, api_key)
    except HarnessAbortError:
        raise
    except Exception as exc:
        raise HarnessAbortError(
            "profile-protection probe failed "
            f"({type(exc).__name__}: {exc}); refusing to run with an unknown pre-existing "
            "profile set — set NEXTDNS_PROTECTED_PROFILES explicitly or fix the API reachability"
        ) from exc


def _record_protected_rows(cfg: HarnessConfig, rows: list[dict[str, Any]], operator_ids: frozenset[str]) -> None:
    """Write the account's pre-existing profiles into the config and remember what the probe added.

    ``auto_protected`` is the probe's delta ONLY: ``operator_ids`` — the denylist
    as the operator wrote it, taken before this run's own defaults and its own
    plot-profile protection reached ``server.env`` — is subtracted, because those
    ids were never probe-written and must stay in the exclusion set the plot
    fallback reads. An operator-protected id is never an auto-selected read
    target; a run-written id is a write guard only.
    """
    listed_ids = normalized_profile_ids(",".join(str(row["id"]) for row in rows))
    cfg.auto_protected = frozenset(listed_ids - operator_ids)
    _protect_server_profiles(cfg, (str(row["id"]) for row in rows))


def _operator_protected_baseline(cfg: HarnessConfig) -> frozenset[str]:
    """The denylist as the operator stated it: config file plus the ACL environment."""
    # A config may spell the denylist as a {env:NAME} reference, which the client
    # expands for the child. Normalizing the literal would put "{env:name}" in the
    # baseline and leave genuinely operator-protected ids in the probe's delta, so
    # the plot fallback could auto-select a profile the operator excluded.
    from_config = _expand_env_refs({"denylist": cfg.server["env"].get("NEXTDNS_PROTECTED_PROFILES", "")})["denylist"]
    from_env = os.environ.get("NEXTDNS_PROTECTED_PROFILES", "")
    return frozenset(normalized_profile_ids(f"{from_config},{from_env}"))


def _profile_page_data(payload: object) -> tuple[dict[str, Any], list[Any]]:
    if not isinstance(payload, dict):
        raise HarnessAbortError(
            f"profile-protection probe got a non-object ProfileList page ({type(payload).__name__}); refusing "
            "to run with an unknown pre-existing profile set — set NEXTDNS_PROTECTED_PROFILES explicitly"
        )
    data = payload.get("data")
    if not isinstance(data, list):
        raise HarnessAbortError(
            "profile-protection probe got a ProfileList page whose 'data' is missing, null, or not a list; "
            "refusing to run with an unknown pre-existing profile set — set NEXTDNS_PROTECTED_PROFILES explicitly"
        )
    return payload, data


def _validated_profile_rows(data: list[Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in data:
        if not isinstance(row, dict) or not row.get("id"):
            raise HarnessAbortError(
                "profile-protection probe got a malformed profile row (not an object with an id); refusing "
                "to run with an unknown pre-existing profile set — set NEXTDNS_PROTECTED_PROFILES explicitly"
            )
        rows.append(row)
    return rows


def _validated_profile_page(payload: object) -> tuple[list[dict[str, Any]], str | None]:
    """One ProfileList page, shape-validated; malformed pages abort the probe.

    A page whose ``data`` is missing, null, or not a list, or whose rows are
    not all objects carrying an ``id``, cannot be trusted to enumerate the
    account's pre-existing profiles: accepting it silently (skipping the odd
    row) would leave whatever it hid writable. Raises :class:`HarnessAbortError`
    on any malformed shape. Returns ``(rows, next_cursor)`` where ``next_cursor``
    is None when the listing ended.
    """
    page, data = _profile_page_data(payload)
    return _validated_profile_rows(data), _profile_list_cursor(page)


def _cursor_candidates(payload: dict[str, Any]) -> list[Any]:
    candidates: list[Any] = [payload.get("cursor")]
    meta = payload.get("meta")
    pagination = meta.get("pagination") if isinstance(meta, dict) else None
    if isinstance(pagination, dict):
        candidates.append(pagination.get("cursor"))
    return candidates


def _checked_cursor(value: Any) -> str:
    if isinstance(value, str) and value:
        return value
    raise HarnessAbortError(
        f"profile-protection probe got a malformed cursor ({value!r}); refusing to run with an unknown "
        "pre-existing profile set — set NEXTDNS_PROTECTED_PROFILES explicitly"
    )


def _profile_list_cursor(payload: dict[str, Any]) -> str | None:
    """The next-page cursor of a ProfileList body, or None when the list ended.

    A cursor that is ABSENT or null ends the listing. A cursor that is present
    but not a non-empty string is malformed: it is refused rather than
    masquerading as the end of the list (a 0 that silently ended pagination
    would leave every later page's profiles writable).
    """
    for value in _cursor_candidates(payload):
        if value is None:
            continue
        return _checked_cursor(value)
    return None


def _protected_id_parts(raw: str) -> tuple[list[str], set[str]]:
    """The existing protected ids (empties dropped) and their lower-cased set."""
    ids = [p for p in raw.split(",") if p.strip()]
    return ids, {p.strip().lower() for p in ids}


# server.env keys a run may write, and how each reverts.
#   NEXTDNS_PROTECTED_PROFILES  the run only ever APPENDS ids to it, so the
#                               revert subtracts exactly the ids it appended.
#   NEXTDNS_PLOT_PROFILE        the run SETS it to a profile it selected; the
#                               revert restores what was there before, but only
#                               while the value is still the one the run wrote.
# NEXTDNS_TOOL_SEARCH and every other entry are caller/operator input (the ACL
# passthrough, --tool-search, the operator denylist): a list of key names cannot
# tell a run-written value from an operator one, so those keys are never touched.
_PROTECTED_ENV_KEY = "NEXTDNS_PROTECTED_PROFILES"
_PLOT_ENV_KEY = "NEXTDNS_PLOT_PROFILE"


@dataclass
class _RunEnvWrite:
    """What one run wrote into ``server.env``, so the next run can undo exactly that.

    ``added`` holds ids the run appended to an accumulate-only key; ``value`` and
    ``previous`` describe a key the run overwrote. A revert that works from a
    static list of key names would also undo whatever the caller changed between
    the two runs — an added protection id, a switched tool-search, a replacement
    credential — so the undo has to be expressed as the inverse of the write.
    """

    added: set[str] = field(default_factory=set)
    value: str | None = None
    previous: str | None = None
    overwritten: bool = False


def _run_local_env(config: HarnessConfig) -> dict[str, str]:
    """The config's server env, detached from whatever map the caller handed in.

    Every write of a generated value goes through here so it swaps in a NEW
    dict: the map an operator (or a previous run) owns stays untouched, and
    :func:`_begin_run` can roll the config back to it at the next run's entry
    instead of picking run one's answers up as run two's inputs.
    """
    env = {str(k): str(v) for k, v in (config.server.get("env") or {}).items()}
    config.server["env"] = env
    return env


def _note_run_append(config: HarnessConfig, key: str, ids: Iterable[str]) -> None:
    """Record the ids this run appended to an accumulate-only key."""
    journal = config.run_env_writes
    if journal is None:
        return
    entry = journal.setdefault(key, _RunEnvWrite())
    entry.added.update(i.strip().lower() for i in ids if i.strip())


def _journal_set(config: HarnessConfig, key: str, value: str) -> None:
    """Record that this run is about to set ``key`` to ``value``.

    Call it BEFORE the write: what it captures as ``previous`` is the value that
    stands now, and after the write that question can no longer be answered. The
    first write of the run records the pre-run value; a later write by the same
    run updates its own ``value`` and keeps that ``previous``.
    """
    journal = config.run_env_writes
    if journal is None:
        return
    entry = journal.get(key)
    if entry is None:
        entry = _RunEnvWrite(previous=(config.server.get("env") or {}).get(key))
        journal[key] = entry
    entry.value = value
    entry.overwritten = True


def _without_ids(value: str, added: set[str]) -> str | None:
    """The comma list minus the given ids; None when nothing of it is left.

    None means the key held only this run's additions, so it goes away rather
    than being written back as an empty value.
    """
    kept = [p for p in value.split(",") if p.strip() and p.strip().lower() not in added]
    return ",".join(kept) if kept else None


def _revert_run_id_additions(env: dict[str, str], key: str, added: set[str]) -> None:
    """Subtract the ids a run appended, leaving anything the caller added standing."""
    kept = _without_ids(env.get(key, ""), added)
    if kept is None:
        env.pop(key, None)
    else:
        env[key] = kept


def _revert_run_overwrite(env: dict[str, str], key: str, entry: _RunEnvWrite) -> None:
    """Undo a run's overwrite — but only while the value is still the run's.

    If the caller changed the key after the run wrote it, that change is this
    run's input and the stale value is left exactly where the caller put it.
    """
    if env.get(key) != entry.value:
        return
    if entry.previous is None:
        env.pop(key, None)
    else:
        env[key] = entry.previous


def _revert_run_env_writes(config: HarnessConfig) -> None:
    """Undo only what a previous run wrote into ``server.env``.

    A journal is None between runs (config loading writes are not run answers),
    so the first run of a process reverts nothing. Every revert swaps in a fresh
    map so the caller's own dict is never mutated underneath them.
    """
    journal = config.run_env_writes
    if not journal:
        return
    env = dict(config.server.get("env") or {})
    for key, entry in journal.items():
        _revert_one_run_write(env, key, entry)
    config.server["env"] = env


def _revert_one_run_write(env: dict[str, str], key: str, entry: _RunEnvWrite) -> None:
    """Undo one recorded write: subtract an append, restore an overwrite."""
    if entry.added:
        _revert_run_id_additions(env, key, entry.added)
    if entry.overwritten:
        _revert_run_overwrite(env, key, entry)


def _begin_run(config: HarnessConfig) -> None:
    """Start one run on this config: undo the previous run, keep the caller's input.

    Clears the previous run's answers — the pinned credential and base, the
    ``auto_protected`` delta, and every ``server.env`` value that run wrote (the
    ids it appended to the denylist, the plot profile it selected) — then opens a
    fresh journal for this run. Run two's probe answer therefore cannot be seeded
    from run one's, while anything the caller changed in between (a protection id,
    a tool-search switch, a replacement credential or base) stands untouched,
    because the undo is the inverse of a recorded write rather than a snapshot of
    key names.

    Every consumer of the run's environment has to call this (or run the probe,
    which does) BEFORE reading ``server.env``: the credential check, the probe
    baseline and the plot selection all read that map, and reading it first
    answers for the previous run.
    """
    _revert_run_env_writes(config)
    config.run_env_writes = {}
    config.run_probe_api_key = None
    config.run_probe_api_base = ""
    config.auto_protected = frozenset()
    # Re-read the operator's denylist HERE — after the previous run's writes are
    # undone and before this run adds its own. The set captured at load() is
    # stale the moment a caller protects one more profile between two runs of one
    # config: their new id would be classified as probe-written (it is not in the
    # stale baseline), and plot/log discovery subtracts the probe's delta from its
    # exclusion set — so a profile they just put off limits becomes an automatic
    # read target, even though it stays protected from writes.
    config.operator_protected = _operator_protected_baseline(config)


def _protect_server_profiles(config: HarnessConfig, profile_ids: Iterable[str]) -> None:
    """Add every id in ``profile_ids`` to NEXTDNS_PROTECTED_PROFILES in one pass.

    The existing list is parsed once, the new ids are deduplicated against it
    (and against each other) in a single lower-cased set, and the value is
    serialized once at the end. The protection probe enumerates a whole
    account across pages, so a per-id call would re-split, re-normalize and
    re-join the growing string for every profile on the account - quadratic in
    the account's profile count.
    """
    env = _run_local_env(config)
    ids, seen = _protected_id_parts(env.get(_PROTECTED_ENV_KEY, ""))
    appended: list[str] = []
    for profile_id in profile_ids:
        if profile_id.lower() not in seen:
            seen.add(profile_id.lower())
            ids.append(profile_id)
            appended.append(profile_id)
    env[_PROTECTED_ENV_KEY] = ",".join(ids)
    _note_run_append(config, _PROTECTED_ENV_KEY, appended)


def set_run_plot_profile(config: HarnessConfig, profile_id: str) -> None:
    """Record the plot profile this run selected, on the run's own server env.

    The selection is a run answer: it must reach the child server for THIS run
    and never become the next run's explicit selection (which would skip
    discovery and query a profile from the previous account). Journaling it is
    what lets the next run's ``_begin_run`` undo exactly this write.
    """
    _protect_server_profile(config, profile_id)
    env = _run_local_env(config)
    _journal_set(config, _PLOT_ENV_KEY, profile_id)
    env[_PLOT_ENV_KEY] = profile_id


def _protect_server_profile(config: HarnessConfig, profile_id: str) -> None:
    """Add ``profile_id`` to the child server's NEXTDNS_PROTECTED_PROFILES.

    The protected set is what stops an actor holding WRITABLE=ALL from
    deleting a profile it was only meant to read. Both paths that pick a
    data-bearing plot/log profile - the explicit env var and the resolved
    fallback - go through here, so neither can select a profile the child
    server leaves writable.
    """
    _protect_server_profiles(config, (profile_id,))


def write_mcp_config(config: HarnessConfig, dest_dir: str | Path) -> Path:
    """Write the generated MCP client config (``opencode.json``) into workdir.

    The file declares the in-tree MCP server as a *local* stdio server under
    the name ``nextdns``, which is how the default opencode harness (and any
    harness that reads opencode's config format) mounts it natively. It is
    client plumbing only: nothing in it is model-facing text. The harness
    injects no instructions of its own — how the server is to be used is the
    server's business, and it publishes that through the MCP ``initialize``
    instructions, its tool descriptions, and its usage prompt/resource.
    Returns the written path (exposed to templates as ``{config_file}``).
    """
    srv = config.server
    # Never write the API key into the file. A live run showed the model can
    # browse the workdir with opencode's `read` tool, and this file is what it
    # reads first; an inlined key would then reach the model endpoint. The
    # harness launches the actor with NEXTDNS_API_KEY in its environment, and
    # opencode expands `{env:...}` when it loads the config, so the server
    # still receives the key while the file carries only a reference. The
    # redaction also covers a `--config` file that inlined a real key: it is
    # reduced to the reference before it reaches this document too.
    srv_env = _redacted_server_env(srv, config)
    # The server records here every tool call it actually executes. A read
    # leaves no trace in the NextDNS API, so this is the only evidence that a
    # step's operation really happened — the harness reads it back per step.
    srv_env.setdefault("NEXTDNS_CALL_LOG", str(Path(dest_dir) / CALL_LOG_NAME))
    doc: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        # Side-channel tools are disabled so the ONLY way the model can act is
        # through the nextdns MCP tools — one tool call per step, as designed.
        "tools": {
            "nextdns*": True,
            "shell": False,
            "bash": False,
            "search": False,
            "websearch": False,
            "webfetch": False,
            "write": False,
            "edit": False,
            "patch": False,
            # `execute` is deliberately NOT listed here. It was added as
            # `"execute": False` to stop Code Mode (`execute` survived
            # opencode 2.2.5's per-server `codemode: false` and reach
            # `require('fs')`), but on opencode 2.4.2 that line removes every
            # MCP tool from the model's tool list: with it the actor answers
            # "I don't have access to a tool that can ..." and never calls the
            # server (2/2 runs, one strong and one weak model); with it removed
            # the same actor calls `nextdns_search_tools` on the first try
            # (4/4). A 100-step sweep went 43/100 -> 99/100 on the same model.
            # The workdir is protected without the deny on this version - the
            # JS layer still runs, but filesystem access is refused inside it
            # (`fetch('file:///…')` answers "fetch cannot be used for
            # filesystem access"), so a browsing model cannot read the config
            # back. What `execute` does still expose is every other client tool
            # by name inside JS (`tools.generate_video`, `tools.automation.*`),
            # which no entry in this map can close from the outside; the server
            # call log is what keeps a bypass from scoring as a pass.
            # `--codemode on` intentionally restores native Code Mode, so this
            # holds for the default `--codemode off` only.
            # Filesystem browsing was live-observed (a live run read this very
            # config back into model context, and a step failed on a model
            # that poked the workdir instead of calling the contract): with the
            # key now only env-referenced the read is inert, but a browsing
            # model wastes its one session on it, so the tools are off too.
            "read": False,
            "glob": False,
            "grep": False,
            "list": False,
            # Observed in a live run: the model delegated a step to a subagent,
            # which is a second actor with its own context and tool access.
            "subagent": False,
            "task": False,
            # Nemotron live-run forensics: the remaining escape hatches were
            # opencode's own meta-tools — opencode_list_mcp_resources fired
            # before the model gave up on a step, experimental_image_generate
            # fabricated a plot PNG (google/gemini-nano-banana) instead of
            # calling plotAnalytics, and question asked the user instead of
            # calling. The wildcards close the families, not just the three
            # instances seen.
            "opencode_*": False,
            "experimental_*": False,
            "question": False,
        },
        "mcp": {
            "nextdns": {
                "type": "local",
                "command": [srv["command"], *[str(a) for a in srv["args"]]],
                "cwd": srv.get("cwd"),
                "environment": srv_env,
                "enabled": True,
                "codemode": config.codemode,
            }
        },
    }
    out = Path(dest_dir) / "opencode.json"
    common.write_private_text(out, json.dumps(doc, indent=2) + "\n")
    return out
