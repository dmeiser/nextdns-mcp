"""Unit tests for the E2E harness's secret handling and protection probes.

The key travels as a reference, never a value; the https base is required; the
profile-protection probe fails closed and follows pagination; and an abnormal
exit kills the whole process group. The rest of the harness suite lives in
``test_ai_e2e_harness.py``, ``test_ai_e2e_measure.py``,
``test_ai_e2e_steps.py``, and ``test_ai_e2e_run.py``.

SPDX-License-Identifier: MIT
"""

import asyncio
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import ai_e2e_actor as actor_mod
from scripts import ai_e2e_config as cfg_mod
from scripts import ai_e2e_measure as measure_mod
from scripts import ai_e2e_run as run_mod
from tests.unit._ai_e2e_support import install_probe_httpx_stub


@pytest.fixture(autouse=True)
def _stub_probe_httpx(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake the profile-protection probe's HTTP answer for the whole module."""
    install_probe_httpx_stub(monkeypatch)


def _load_and_probe(harness) -> None:
    """Assemble the config, then run the fail-closed probe explicitly.

    ``HarnessConfig.load`` is pure (no network I/O); the probe runs on the
    run entrypoint (``run_harness``), so a probe test calls it directly.
    """
    cfg_mod._profile_protection_probe(harness.HarnessConfig.load(None))


class TestSecretHandling:
    def test_api_base_reads_env_at_call_time(self, harness, monkeypatch):
        """Resolved when used, not at import: main() loads dotenv after importing."""
        monkeypatch.setenv("NEXTDNS_API_BASE", "https://api.example.test/base/")
        assert harness.api_base() == "https://api.example.test/base"
        monkeypatch.delenv("NEXTDNS_API_BASE")
        assert harness.api_base() == "https://api.nextdns.io"

    def test_api_base_raises_the_config_error_on_a_plaintext_base(self, harness, monkeypatch):
        """The harness refuses a plaintext base through the server's own getter."""
        from nextdns_mcp.errors import ConfigurationError

        monkeypatch.setenv("NEXTDNS_API_BASE", "http://plain.example.test")
        with pytest.raises(ConfigurationError, match="NEXTDNS_API_BASE must use https://"):
            harness.api_base()

    def test_config_server_env_uses_the_api_base_as_loaded(self, harness, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_BASE", "https://late.example")
        cfg = harness.HarnessConfig.load(None)
        assert cfg.server["env"]["NEXTDNS_API_BASE"] == "https://late.example"

    def test_each_config_owns_its_own_server_tree(self, harness):
        """The default server description is deep-copied, not shared.

        A shallow copy would hand every HarnessConfig the same nested ``env``
        and ``args`` objects, so one run's server env or launch-argument edit
        would leak into the next run and into the module default.
        """
        first = harness.HarnessConfig()
        second = harness.HarnessConfig()
        assert first.server["env"] is not second.server["env"]
        assert first.server["args"] is not second.server["args"]
        first.server["env"]["NEXTDNS_API_KEY"] = "sk-one-run-only"
        first.server["args"].append("--one-run-only")
        assert "NEXTDNS_API_KEY" not in second.server["env"]
        assert "--one-run-only" not in second.server["args"]

    def test_redacted_server_env_masks_an_inlined_key(self, harness):
        srv = {"env": {"NEXTDNS_API_KEY": "sk-inline-9f3a", "NEXTDNS_TOOL_SEARCH": "off"}}
        out = harness._redacted_server_env(srv)
        assert out["NEXTDNS_API_KEY"] == harness.ENV_REF_API_KEY
        assert out["NEXTDNS_TOOL_SEARCH"] == "off"
        assert "sk-inline-9f3a" not in json.dumps(out)
        assert harness._redacted_server_env({}) == {}
        assert harness._redacted_server_env({"env": {}}) == {}

    def test_expand_env_refs_resolves_against_the_process_environment(self, harness, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-real-value")
        out = harness._expand_env_refs({"NEXTDNS_API_KEY": harness.ENV_REF_API_KEY, "NEXTDNS_TOOL_SEARCH": "off"})
        assert out == {"NEXTDNS_API_KEY": "sk-real-value", "NEXTDNS_TOOL_SEARCH": "off"}
        monkeypatch.delenv("NEXTDNS_API_KEY")
        assert harness._expand_env_refs({"K": "{env:NEXTDNS_API_KEY}"}) == {"K": ""}

    def test_render_argv_does_not_rescan_substituted_values(self, harness):
        """One pass: a placeholder token inside a VALUE must stay literal.

        The prompt is model-facing text; a prompt that spells {server_env}
        would otherwise have the server environment — including the API key —
        expanded into the rendered command line through it.
        """
        argv = harness.render_argv(
            ["harness", "{prompt}", "{server_env}"],
            {"{prompt}": "type {server_env} verbatim", "{server_env}": '{"NEXTDNS_API_KEY": "x"}'},
        )
        assert argv == ["harness", "type {server_env} verbatim", '{"NEXTDNS_API_KEY": "x"}']

    def test_run_actor_renders_the_server_env_redacted(self, harness, monkeypatch, tmp_path):
        """The {server_env} placeholder that reaches argv never carries the key."""

        async def go():
            cfg = harness.HarnessConfig()
            cfg.server["env"] = {"NEXTDNS_API_KEY": "sk-inline-9f3a"}
            captured: dict = {}

            def fake_render(self, values):
                captured.update(values)
                return []

            monkeypatch.setattr(harness.HarnessConfig, "render_argv", fake_render)
            run = await harness.run_actor(cfg, "prompt text", tmp_path)
            assert run.error
            env_json = captured[harness.PLACEHOLDER_SERVER_ENV]
            assert "sk-inline-9f3a" not in env_json
            assert harness.ENV_REF_API_KEY in env_json

        import asyncio

        asyncio.run(go())


def _paging_pages(monkeypatch, pages: list[dict]) -> list[dict]:
    """Serve ``pages`` from httpx.get in order, recording the params of each call.

    Pages without a cursor end the listing (the normalized NextDNS shape puts the
    cursor at ``meta.pagination.cursor``); a page served without one is terminal.
    """
    calls: list[dict] = []

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            page = pages[len(calls) - 1]
            pagination = page.get("meta", {}).get("pagination", {})
            if "cursor" not in pagination:
                pagination = {**pagination, "cursor": None}
            return {**page, "meta": {**page.get("meta", {}), "pagination": pagination}}

    def _get(url, **kw):
        calls.append(kw.get("params") or {})
        if len(calls) > len(pages):
            raise AssertionError("the probe requested more pages than were served")
        return _Resp()

    monkeypatch.setattr("httpx.get", _get)
    return calls


class TestEffectiveChildEnvironment:
    """The child server's env drives the probe, the catalog, and the measuring client."""

    def test_config_load_performs_no_network_calls(self, harness, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        calls: list[str] = []
        monkeypatch.setattr("httpx.get", lambda url, **kw: calls.append(url))
        cfg = harness.HarnessConfig.load(None)
        assert cfg.server["env"]["NEXTDNS_API_KEY"] == harness.ENV_REF_API_KEY
        assert calls == []

    def test_probe_uses_the_child_environment_over_the_ambient_process(self, harness, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-ambient")
        monkeypatch.setenv("NEXTDNS_API_BASE", "https://ambient.example")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        calls: list[tuple[str, str]] = []

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"data": [{"id": "childprofile"}]}

        def _get(url, **kw):
            calls.append((url, kw["headers"]["X-Api-Key"]))
            return _Resp()

        monkeypatch.setattr("httpx.get", _get)
        cfg = harness.HarnessConfig.load(None)
        cfg.server["env"]["NEXTDNS_API_KEY"] = "sk-child"
        cfg.server["env"]["NEXTDNS_API_BASE"] = "https://child.example"
        cfg_mod._profile_protection_probe(cfg)
        assert calls == [("https://child.example/profiles", "sk-child")]
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] == "childprofile"

    def test_a_child_http_base_is_refused_before_any_request(self, harness, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        calls: list[str] = []
        monkeypatch.setattr("httpx.get", lambda url, **kw: calls.append(url))
        cfg = harness.HarnessConfig.load(None)
        cfg.server["env"]["NEXTDNS_API_BASE"] = "http://plain.example.test"
        with pytest.raises(harness.HarnessAbortError, match="NEXTDNS_API_BASE"):
            cfg_mod._profile_protection_probe(cfg)
        assert calls == []

    def test_run_harness_probes_before_the_run_starts(self, harness, monkeypatch, tmp_path):
        import httpx

        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_API_BASE", "https://api.example.test")

        def _timeout(url, **kw):
            raise httpx.ConnectTimeout("timed out")

        monkeypatch.setattr("httpx.get", _timeout)
        prepared: list[str] = []
        monkeypatch.setattr(run_mod, "_prepare_scratch_dir", lambda: prepared.append("scratch"))
        cfg = harness.HarnessConfig.load(None)
        with pytest.raises(harness.HarnessAbortError, match="profile-protection probe failed"):
            asyncio.run(harness.run_harness("sk-test", cfg))
        assert prepared == [], "the run must abort on the probe before preparing scratch"

    def test_run_passes_the_child_environment_to_the_probe_and_measure_client(self, harness, monkeypatch):
        class _StopRun(Exception):
            pass

        seen: dict = {}

        class _StubClient:
            def __init__(self, api_key, api_base=None, plot_profile=""):
                seen["api_key"] = api_key
                seen["api_base"] = api_base

            async def __aenter__(self):
                raise _StopRun

            async def __aexit__(self, *exc):
                return False

        def _probe(config):
            seen["probe_env"] = config.effective_env()

        monkeypatch.setattr(run_mod, "_profile_protection_probe", _probe)
        monkeypatch.setattr(run_mod, "MeasureClient", _StubClient)
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-ambient")
        monkeypatch.setenv("NEXTDNS_API_BASE", "https://ambient.example")
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY": "sk-child", "NEXTDNS_API_BASE": "https://child.example"}

        had_tmpdir = "TMPDIR" in os.environ
        old_tmpdir = os.environ.get("TMPDIR")
        try:
            with pytest.raises(_StopRun):
                asyncio.run(harness.run_harness("sk-ambient", cfg))
        finally:
            if had_tmpdir:
                os.environ["TMPDIR"] = old_tmpdir  # type: ignore[index]
            else:
                os.environ.pop("TMPDIR", None)

        assert seen["probe_env"]["NEXTDNS_API_KEY"] == "sk-child"
        assert seen["probe_env"]["NEXTDNS_API_BASE"] == "https://child.example"
        assert seen["api_key"] == "sk-child"
        assert seen["api_base"] == "https://child.example"

    def test_run_actor_resolves_the_config_key_reference_to_the_probed_account(self, harness, monkeypatch, tmp_path):
        """The {env:NEXTDNS_API_KEY} reference in opencode.json expands in the actor's env.

        With an ambient key and a config-file key override, the probe and
        MeasureClient used the override while the actor expanded the
        reference to the ambient key — protecting account A on a server
        running as account B.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-ambient")
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY": "sk-child", "NEXTDNS_API_BASE": "https://child.example"}
        marker = tmp_path / "actor-key"
        cfg.command = ["sh", "-c", f'printf %s "$NEXTDNS_API_KEY" > {marker}; exit 0']
        harness.write_mcp_config(cfg, tmp_path)

        run = asyncio.run(harness.run_actor(cfg, "prompt", tmp_path))
        assert run.exit_code == 0
        assert marker.read_text(encoding="utf-8") == "sk-child"
        # The file still carries only the reference, and the argv never holds the key.
        doc = (tmp_path / "opencode.json").read_text(encoding="utf-8")
        assert "sk-child" not in doc
        assert harness.ENV_REF_API_KEY in doc
        assert "sk-child" not in " ".join(run.command)

    def test_an_empty_key_override_reaches_the_child_actor_too(self, harness, monkeypatch, tmp_path):
        """An empty override stays empty in the child server as well as the probe and client."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-ambient")
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY": ""}
        marker = tmp_path / "actor-key-len"
        cfg.command = ["sh", "-c", f'printf %s "${{#NEXTDNS_API_KEY}}" > {marker}; exit 0']
        harness.write_mcp_config(cfg, tmp_path)

        run = asyncio.run(harness.run_actor(cfg, "prompt", tmp_path))
        assert run.exit_code == 0
        assert marker.read_text(encoding="utf-8") == "0"

    def test_actor_key_matches_probe_for_reference_and_empty_overrides(self, harness, monkeypatch):
        """A {env:OTHER} override resolves identically for probe and actor; an empty key stays empty."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-ambient")
        monkeypatch.setenv("CHILD_KEY", "sk-via-other-name")
        seen: dict = {}
        monkeypatch.setattr(
            run_mod,
            "_profile_protection_probe",
            lambda cfg: seen.update(probe=cfg.effective_env().get("NEXTDNS_API_KEY")),
        )

        class _StopRun(Exception):
            pass

        class _StubClient:
            def __init__(self, api_key, api_base=None, plot_profile=""):
                seen["client"] = api_key

            async def __aenter__(self):
                raise _StopRun

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(run_mod, "MeasureClient", _StubClient)
        had_tmpdir = "TMPDIR" in os.environ
        old_tmpdir = os.environ.get("TMPDIR")
        try:
            for override, expected in (("{env:CHILD_KEY}", "sk-via-other-name"), ("", "")):
                cfg = harness.HarnessConfig()
                cfg.server["env"] = {"NEXTDNS_API_KEY": override}
                try:
                    # An explicit empty override must not fall back to the
                    # ambient argument handed to run_harness.
                    asyncio.run(harness.run_harness("sk-ambient", cfg))
                except _StopRun:
                    pass
                assert seen["probe"] == expected
                assert seen["client"] == expected
        finally:
            if had_tmpdir:
                os.environ["TMPDIR"] = old_tmpdir  # type: ignore[index]
            else:
                os.environ.pop("TMPDIR", None)

    def test_a_key_file_reaches_the_probe_and_the_child_alike(self, harness, monkeypatch, tmp_path):
        """The child resolves its credential through get_api_key; so must the probe.

        A key file is a real credential. A probe that reads only the
        NEXTDNS_API_KEY variable sees no key, protects nothing, and measures
        nothing, while the child server — which does read the file — writes
        under NEXTDNS_WRITABLE_PROFILES=ALL. The effective child environment
        materializes the key the server itself would use, so all three paths
        name one account.
        """
        key_file = tmp_path / "key"
        key_file.write_text("sk-from-file\n", encoding="utf-8")
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"data": [{"id": "fileprofile"}]}

        seen: list[str] = []
        monkeypatch.setattr("httpx.get", lambda url, **kw: seen.append(kw["headers"]["X-Api-Key"]) or _Resp())
        cfg = harness.HarnessConfig.load(None)
        cfg_mod._profile_protection_probe(cfg)
        assert seen == ["sk-from-file"], "the probe must authenticate with the key file's key"
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] == "fileprofile"
        assert cfg.effective_env()["NEXTDNS_API_KEY"] == "sk-from-file"

    def test_an_empty_key_override_disables_the_key_file_for_the_child(self, harness, monkeypatch, tmp_path):
        """An explicit empty key means no credential — for the child too, not just the probe.

        The probe and the measuring client honored the empty override, but the
        child server fell through to NEXTDNS_API_KEY_FILE and wrote under ALL
        with a key nothing had protected against. The actor child carries the
        key file only when the effective key came from it.
        """
        key_file = tmp_path / "key"
        key_file.write_text("sk-from-file", encoding="utf-8")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-ambient")
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY": ""}
        marker = tmp_path / "child"
        cfg.command = [
            "sh",
            "-c",
            f'printf "key=%s file=%s" "${{#NEXTDNS_API_KEY}}" "${{NEXTDNS_API_KEY_FILE:-none}}" > {marker}; exit 0',
        ]
        harness.write_mcp_config(cfg, tmp_path)
        run = asyncio.run(harness.run_actor(cfg, "prompt", tmp_path))
        assert run.exit_code == 0
        assert marker.read_text(encoding="utf-8") == "key=0 file=none"

    def test_a_key_file_account_is_measured_by_the_same_key_it_is_guarded_by(self, harness, monkeypatch, tmp_path):
        """MeasureClient gets the key-file credential, not an empty string."""
        key_file = tmp_path / "key"
        key_file.write_text("sk-from-file", encoding="utf-8")
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
        seen: dict[str, object] = {}

        monkeypatch.setattr(run_mod, "_profile_protection_probe", lambda cfg: None)

        class _StubClient:
            def __init__(self, api_key, api_base=None, plot_profile=""):
                seen["client"] = api_key

            async def __aenter__(self):
                raise _Stop

            async def __aexit__(self, *exc):
                return False

        class _Stop(Exception):
            pass

        monkeypatch.setattr(run_mod, "MeasureClient", _StubClient)
        cfg = harness.HarnessConfig()
        with pytest.raises(_Stop):
            asyncio.run(harness.run_harness("", cfg))
        assert seen["client"] == "sk-from-file"

    def test_operator_protected_ids_stay_out_of_the_probe_s_delta(self, harness, monkeypatch, tmp_path):
        """The baseline is the operator's denylist, taken before the run writes anything.

        ``load`` copies the environment's denylist into ``server.env`` and
        protects the configured plot profile before the probe runs. Splitting
        the probe's additions against whatever ``server.env`` holds at that
        point counts run-written ids as operator intent, and the plot fallback
        is left excluding nothing — or everything — depending on the order.
        """
        key_file = tmp_path / "unused"
        assert not key_file.exists()
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "envprot")
        monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
        cfg_path = tmp_path / "cfg.json"
        cfg_path.write_text('{"server": {"env": {"NEXTDNS_PROTECTED_PROFILES": "cfgprot"}}}', encoding="utf-8")
        _paging_pages(monkeypatch, [{"data": [{"id": "cfgprot"}, {"id": "envprot"}, {"id": "acct1"}]}])
        cfg = harness.HarnessConfig.load(str(cfg_path))
        assert cfg.operator_protected == frozenset({"cfgprot", "envprot"})
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.auto_protected == frozenset({"acct1"}), "the delta is what the probe added, nothing else"
        protected = {p.strip().lower() for p in cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"].split(",")}
        assert protected == {"cfgprot", "envprot", "acct1"}

    def test_an_ambient_denylist_is_operator_intent_for_a_direct_config(self, harness, monkeypatch):
        """A directly constructed HarnessConfig has no captured baseline; the effective env is."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "envprot")
        _paging_pages(monkeypatch, [{"data": [{"id": "envprot"}, {"id": "acct1"}]}])
        cfg = harness.HarnessConfig()
        assert cfg.server["env"].get("NEXTDNS_PROTECTED_PROFILES") is None
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.auto_protected == frozenset({"acct1"}), "the ambient denylist is not probe-written"

    def test_a_declared_key_file_never_reaches_the_child_server(self, harness, monkeypatch, tmp_path):
        """The suppression must land where the child server's env is BUILT, not only in the actor's.

        The probe and MeasureClient read the effective child env, but opencode
        and the harness's own transport launch the server from ``server.env``
        (through ``_redacted_server_env``). A declared ``NEXTDNS_API_KEY_FILE``
        beside a declared empty key survived into opencode.json, so the child
        authenticated from the file and wrote under ALL on an account nothing
        had protected — with the probe reporting nothing to do.
        """
        key_file = tmp_path / "key"
        key_file.write_text("sk-from-file", encoding="utf-8")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-ambient")
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY": "", "NEXTDNS_API_KEY_FILE": str(key_file)}
        doc = json.loads(harness.write_mcp_config(cfg, tmp_path).read_text(encoding="utf-8"))
        environment = doc["mcp"]["nextdns"]["environment"]
        assert "NEXTDNS_API_KEY_FILE" not in environment
        assert cfg_mod._redacted_server_env(cfg.server) == {"NEXTDNS_API_KEY": ""}
        assert cfg.effective_env()["NEXTDNS_API_KEY_FILE"] != str(key_file) or (
            cfg.effective_env()["NEXTDNS_API_KEY"] == ""
        )

    @pytest.mark.parametrize(
        "declared_key",
        ["", "   ", "{env:QA_MISSING_KEY}"],
        ids=["empty", "whitespace", "reference-to-nothing"],
    )
    def test_an_empty_credential_suppresses_the_key_file_however_it_is_written(
        self, harness, monkeypatch, tmp_path, declared_key: str
    ):
        """The suppression decision reads the RESOLVED value, not the raw string.

        ``_effective_api_key`` treats a whitespace-only key and a {env:NAME}
        reference that expands to empty as "declared but empty" and hides the key
        file from the probe and the measuring client. Deciding the serialized /
        launch env from the raw truthiness suppressed only the literal "" case, so
        the child authenticated from the file and wrote under ALL on an account
        the probe never guarded.
        """
        key_file = tmp_path / "key"
        key_file.write_text("sk-from-file-account", encoding="utf-8")
        monkeypatch.delenv("QA_MISSING_KEY", raising=False)
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY": declared_key, "NEXTDNS_API_KEY_FILE": str(key_file)}
        assert cfg.effective_env()["NEXTDNS_API_KEY"] == ""
        assert "NEXTDNS_API_KEY_FILE" not in cfg_mod._redacted_server_env(cfg.server)
        launch_env = cfg_mod.child_server_env(cfg.server, cfg)
        assert "NEXTDNS_API_KEY_FILE" not in launch_env
        assert launch_env.get("NEXTDNS_API_KEY", "") == ""
        assert not cfg_mod._credential_suppressed({"env": {"NEXTDNS_API_KEY": "sk-real"}})

    def test_the_lifecycle_stdio_server_gets_the_resolved_key(self, harness, monkeypatch):
        """A stdio child has no config loader, so the reference must be expanded.

        ``_redacted_server_env`` is the SERIALIZATION view: it writes the literal
        ``{env:NEXTDNS_API_KEY}``, which only opencode expands. Passing that map
        to StdioTransport left the harness's own lifecycle server (the
        createProfile/deleteProfile path a targeted run takes) authenticating with
        that literal — every request 401 — and threw away a key the config
        declared literally.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-real-ambient")
        cfg = harness.HarnessConfig.load(None)
        assert cfg.server["env"]["NEXTDNS_API_KEY"] == harness.ENV_REF_API_KEY
        launch_env = cfg_mod.child_server_env(cfg.server, cfg)
        assert launch_env["NEXTDNS_API_KEY"] == "sk-real-ambient"

    def test_a_config_declared_literal_key_reaches_the_lifecycle_server(self, harness, monkeypatch, tmp_path):
        """SEC-4 keeps the literal out of opencode.json, but the launch env needs it."""
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY": "sk-from-config"}
        doc = json.loads(harness.write_mcp_config(cfg, tmp_path).read_text(encoding="utf-8"))
        assert doc["mcp"]["nextdns"]["environment"]["NEXTDNS_API_KEY"] == harness.ENV_REF_API_KEY
        assert cfg_mod.child_server_env(cfg.server, cfg)["NEXTDNS_API_KEY"] == "sk-from-config"

    def test_the_measuring_transport_launches_with_the_resolved_key(self, harness, monkeypatch):
        """_mcp_transport is the harness's own server launch; it must not get a reference."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-real-ambient")
        cfg = harness.HarnessConfig.load(None)
        transport = measure_mod._mcp_transport(cfg)
        assert transport.env["NEXTDNS_API_KEY"] == "sk-real-ambient"
        assert harness.ENV_REF_API_KEY not in str(transport.env.get("NEXTDNS_API_KEY"))

    def test_no_base_anywhere_leaves_the_server_on_its_default(self, harness, monkeypatch, tmp_path):
        """An empty NEXTDNS_API_BASE is not the same as no NEXTDNS_API_BASE.

        get_api_base only falls back to https://api.nextdns.io when the variable
        is absent; an empty value fails its https check, so writing "" for a
        config that never set a base left the child server unable to start.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_API_BASE", raising=False)
        cfg = harness.HarnessConfig()
        marker = tmp_path / "base"
        cfg.command = [
            "sh",
            "-c",
            f'printf "%s" "${{NEXTDNS_API_BASE-unset}}" > {marker}; exit 0',
        ]
        harness.write_mcp_config(cfg, tmp_path)
        run = asyncio.run(harness.run_actor(cfg, "prompt", tmp_path))
        assert run.exit_code == 0
        assert marker.read_text(encoding="utf-8") == "unset"
        from nextdns_mcp.config import get_api_base
        from scripts import ai_e2e_actor

        assert get_api_base(ai_e2e_actor._child_env(tmp_path, cfg)) == "https://api.nextdns.io"

    def test_a_reused_config_probes_again_on_the_next_run(self, harness, monkeypatch):
        """The probe answer belongs to one run, not to the config object forever.

        A cached answer meant a second in-process run over the same config skipped
        the probe entirely, so a profile that appeared between runs stayed
        writable under NEXTDNS_WRITABLE_PROFILES=ALL.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        listings = [
            [{"data": [{"id": "firstprofile"}]}],
            [{"data": [{"id": "firstprofile"}, {"id": "newprofile"}]}],
        ]

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return listings[0][0]

        monkeypatch.setattr("httpx.get", lambda url, **kw: _Resp())
        cfg = harness.HarnessConfig()
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] == "firstprofile"
        listings.pop(0)
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] == "firstprofile,newprofile"
        assert "newprofile" in cfg.auto_protected

    def test_the_lifecycle_child_resolves_the_same_key_as_the_probe(self, harness, monkeypatch, tmp_path):
        """A declared-only launch map drops the ambient environment entirely.

        MCP's stdio_client launches the child with get_default_environment()
        updated by the transport env, so the ambient NEXTDNS_* variables never
        reach the lifecycle server unless the launch map carries them. With
        only an ambient NEXTDNS_API_KEY_FILE set, the declared-only map gave
        the child no credential at all, while the probe guarded the file's
        account through effective_child_env. And a config declaring only the
        key file beside an ambient key made the child authenticate from the
        file — the wrong account, the split this ticket is about.
        """
        key_file = tmp_path / "key"
        key_file.write_text("sk-from-ambient-key-file", encoding="utf-8")
        from nextdns_mcp.config import get_api_key

        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
        cfg = harness.HarnessConfig()
        launch_env = cfg_mod.child_server_env(cfg.server, cfg)
        assert get_api_key(launch_env) == "sk-from-ambient-key-file"
        assert get_api_key(cfg.effective_env()) == "sk-from-ambient-key-file"

        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-ambient-account")
        cfg2 = harness.HarnessConfig()
        cfg2.server["env"] = {"NEXTDNS_API_KEY_FILE": str(key_file)}
        assert get_api_key(cfg2.effective_env()) == "sk-ambient-account"
        assert get_api_key(cfg_mod.child_server_env(cfg2.server, cfg2)) == "sk-ambient-account"

    def test_the_measuring_transport_child_resolves_the_probe_s_account(self, harness, monkeypatch, tmp_path):
        """End to end through the real transport spawn, not just the composed map."""
        key_file = tmp_path / "key"
        key_file.write_text("sk-from-ambient-key-file", encoding="utf-8")
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
        script = tmp_path / "keydump.py"
        script.write_text(
            "import json, os\n"
            "print(json.dumps({'key': os.environ.get('NEXTDNS_API_KEY'), "
            "'file': os.environ.get('NEXTDNS_API_KEY_FILE')}))\n",
            encoding="utf-8",
        )
        cfg = harness.HarnessConfig()
        cfg.server["command"] = "python3"
        cfg.server["args"] = [str(script)]
        transport = measure_mod._mcp_transport(cfg)
        env = transport.env
        assert env["NEXTDNS_API_KEY"] == "sk-from-ambient-key-file"

    def test_an_explicitly_empty_base_reaches_the_actor_child(self, harness, monkeypatch, tmp_path):
        """Absent is not the same as explicitly empty.

        get_api_base defaults only when NEXTDNS_API_BASE is absent; an empty
        value fails its https check. Collapsing absent and explicitly-empty
        into one falsy bucket let the actor child silently fall back to the
        default base while the probe aborts the same value fail-closed.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_API_BASE", "")
        cfg = harness.HarnessConfig()
        marker = tmp_path / "base"
        cfg.command = [
            "sh",
            "-c",
            f'printf "%s" "${{NEXTDNS_API_BASE-unset}}" > {marker}; exit 0',
        ]
        harness.write_mcp_config(cfg, tmp_path)
        from scripts import ai_e2e_actor

        child = ai_e2e_actor._child_env(tmp_path, cfg)
        assert "NEXTDNS_API_BASE" in child
        assert child["NEXTDNS_API_BASE"] == ""

    def test_a_credential_that_rotates_mid_run_cannot_split_the_run(self, harness, monkeypatch, tmp_path):
        """One resolution per run: the probe's answer, pinned for every consumer.

        The probe resolves the environment once (rereading NEXTDNS_API_KEY_FILE
        through get_api_key). Measurement, the actor child, the lifecycle
        transport and teardown then resolve it AGAIN, so a key file that rotates
        mid-run lets a later consumer act on another account while
        NEXTDNS_WRITABLE_PROFILES=ALL still lets it write — an account whose
        profiles the probe never protected. Pinning at the probe makes the whole
        run answer for the account that was listed.
        """
        key_file = tmp_path / "key"
        key_file.write_text("sk-run-account", encoding="utf-8")
        from nextdns_mcp.config import get_api_key

        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        calls = _paging_pages(monkeypatch, [{"data": [{"id": "runprofile"}]}])
        assert calls == []
        cfg = harness.HarnessConfig()
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.run_probe_api_key == "sk-run-account"
        # The file rotates AFTER the probe answered.
        key_file.write_text("sk-other-account", encoding="utf-8")
        assert get_api_key(effective := cfg.effective_env()) == "sk-run-account"
        assert get_api_key(cfg_mod.effective_child_env(cfg.server, cfg)) == "sk-run-account"
        assert effective["NEXTDNS_API_KEY"] == "sk-run-account"
        launch_env = cfg_mod.child_server_env(cfg.server, cfg)
        assert get_api_key(launch_env) == "sk-run-account"
        from scripts import ai_e2e_actor

        child_env = ai_e2e_actor._child_env(tmp_path, cfg)
        assert child_env.get("NEXTDNS_API_KEY") == "sk-run-account"

    def test_a_plot_profile_selected_by_one_run_is_not_inherited_by_the_next(self, harness, monkeypatch):
        """Generated env carries per-run answers; a reused config must not inherit them.

        Run one auto-selects a data-bearing plot profile and writes it into the
        shared ``server.env`` (which is also the step config). Run two reads it
        back there as if the operator had SELECTED it: discovery is skipped
        (MeasureClient._ensure_plot_profile treats a non-empty env value as an
        explicit selection) and the read-only plot/log steps query run one's
        account on an id that may not exist — or, on a shared account, belongs
        to someone else's data. The protection denylist had the same failure:
        run two's baseline was seeded from run one's probe answer.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PLOT_PROFILE", raising=False)
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        # one page per probe call: run 1, run 2, and the two operator-declared runs
        account = [{"id": "dataprofile"}, {"id": "keepme"}]
        grew = account + [{"id": "newprofile"}]
        calls = _paging_pages(
            monkeypatch,
            [{"data": account}, {"data": grew}, {"data": grew}, {"data": grew}],
        )
        cfg = harness.HarnessConfig()
        cfg_mod._profile_protection_probe(cfg)
        # Run one's plot resolution writes through the journaled setter.
        cfg_mod.set_run_plot_profile(cfg, "dataprofile")
        assert cfg.effective_env().get("NEXTDNS_PLOT_PROFILE") == "dataprofile"
        # Run two over the SAME config re-probes; its origin must be restored.
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.server["env"].get("NEXTDNS_PLOT_PROFILE") is None
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] == "dataprofile,keepme,newprofile"
        assert "newprofile" in cfg.auto_protected
        # A plot profile the operator declared survives: the run's own write is
        # undone, and the declared value it replaced is put back.
        cfg2 = harness.HarnessConfig()
        cfg2.server["env"]["NEXTDNS_PLOT_PROFILE"] = "operatorchosen"
        cfg_mod._profile_protection_probe(cfg2)
        cfg_mod.set_run_plot_profile(cfg2, "runautopick")
        cfg_mod._profile_protection_probe(cfg2)
        assert cfg2.server["env"]["NEXTDNS_PLOT_PROFILE"] == "operatorchosen"
        assert len(calls) == 4

    def test_the_actor_step_config_carries_the_pinned_run_account(self, harness, monkeypatch, tmp_path):
        """The actor is launched from a derived step config, not the run's config.

        run_harness_scoped builds step_cfg by copying command/model/server/
        timeout only, so the derivation it launches from never saw the probe's
        pin. Its child env then re-resolved the credential through get_api_key —
        rereading a rotated key file — while the unit rotation test asserted the
        original config, which is not the config the actor runs on.
        """
        key_file = tmp_path / "key"
        key_file.write_text("sk-run-account", encoding="utf-8")
        from nextdns_mcp.config import get_api_key

        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        _paging_pages(monkeypatch, [{"data": [{"id": "runprofile"}]}])
        cfg = harness.HarnessConfig()
        cfg_mod._profile_protection_probe(cfg)
        key_file.write_text("sk-rotated-account", encoding="utf-8")
        # Built through the real step-config derivation, not a copy of it.
        step_cfg = run_mod._step_config(cfg)
        from scripts import ai_e2e_actor

        assert step_cfg.run_probe_api_key == "sk-run-account"
        child_env = ai_e2e_actor._child_env(tmp_path, step_cfg)
        assert get_api_key(child_env) == "sk-run-account"
        assert child_env.get("NEXTDNS_API_KEY") == "sk-run-account"

    def test_a_declared_credential_survives_a_reused_config(self, harness, monkeypatch):
        """The origin snapshot must keep the operator's credential declaration.

        Nothing materializes a resolved key into server["env"], so taking
        NEXTDNS_API_KEY out of the origin threw the declaration itself away: on
        run two the rollover rebuilt server.env without it, and run three probed
        the ambient account (or nothing) instead of the declared one.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-ambient-account")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        calls = _paging_pages(
            monkeypatch,
            [
                {"data": [{"id": "p1"}]},
                {"data": [{"id": "p1"}]},
                {"data": [{"id": "p1"}]},
            ],
        )
        cfg = harness.HarnessConfig()
        cfg.server["env"]["NEXTDNS_API_KEY"] = "sk-declared"
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.effective_env()["NEXTDNS_API_KEY"] == "sk-declared"
        assert cfg.server["env"]["NEXTDNS_API_KEY"] == "sk-declared"
        # A later run writes a generated key, so the rollover rebuilds server.env.
        harness._protect_server_profile(cfg, "p1")
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.server["env"].get("NEXTDNS_API_KEY") == "sk-declared"
        assert cfg.effective_env()["NEXTDNS_API_KEY"] == "sk-declared"
        assert cfg.run_probe_api_key == "sk-declared"
        # The {env:NAME} spelling is an operator declaration too.
        cfg2 = harness.HarnessConfig()
        cfg2.server["env"]["NEXTDNS_API_KEY"] = "{env:NEXTDNS_API_KEY}"
        cfg_mod._profile_protection_probe(cfg2)
        assert cfg2.effective_env()["NEXTDNS_API_KEY"] == "sk-ambient-account"
        assert cfg2.server["env"]["NEXTDNS_API_KEY"] == "{env:NEXTDNS_API_KEY}"
        assert len(calls) == 3

    def test_a_reused_config_records_the_second_runs_probe_delta(self, harness, monkeypatch):
        """Run two's baseline must not read run one's written denylist.

        The probe resolved its environment before the rollback, so on a directly
        constructed config (no operator baseline captured at load) the baseline
        fallback read run one's probe-written NEXTDNS_PROTECTED_PROFILES as
        operator intent. auto_protected then shrank to only newly listed ids,
        and plot discovery excluded the account's own data-bearing profiles.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        account = [{"id": "dataprofile"}, {"id": "keepme"}]
        calls = _paging_pages(monkeypatch, [{"data": account}, {"data": account}])
        cfg = harness.HarnessConfig()
        assert cfg.operator_protected is None
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.auto_protected == frozenset({"dataprofile", "keepme"})
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.auto_protected == frozenset({"dataprofile", "keepme"})
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] == "dataprofile,keepme"
        assert len(calls) == 2

    def test_a_key_file_mounted_after_the_probe_cannot_authenticate(self, harness, monkeypatch, tmp_path):
        """The no-credential answer is an answer, and it is pinned for the run.

        The probe returns when it resolves no credential. Without recording that
        answer, every later consumer resolves again through get_api_key, so a key
        file mounted after the probe (secret timing, a rotation that briefly
        empties the file) authenticates the measuring client, the actor's server
        and the lifecycle server as an account the probe never listed — with
        NEXTDNS_WRITABLE_PROFILES=ALL in force. A later run still re-probes,
        because _begin_run clears the pin at every entry.
        """
        key_file = tmp_path / "key"
        from nextdns_mcp.config import get_api_key

        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        _paging_pages(monkeypatch, [{"data": []}])
        cfg = harness.HarnessConfig()
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.run_probe_api_key == ""
        # The secret appears AFTER the probe answered.
        key_file.write_text("sk-late-account", encoding="utf-8")
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
        assert cfg.effective_env()["NEXTDNS_API_KEY"] == ""
        launch = cfg_mod.child_server_env(cfg.server, cfg)
        assert launch.get("NEXTDNS_API_KEY", "") == ""
        assert "NEXTDNS_API_KEY_FILE" not in launch
        assert get_api_key(launch) in (None, "")
        from scripts import ai_e2e_actor

        assert ai_e2e_actor._child_env(tmp_path, cfg).get("NEXTDNS_API_KEY") is None
        # And the next run over the same config re-probes the now-credentialed account.
        listings = [{"data": [{"id": "lateprofile"}]}]
        _paging_pages(monkeypatch, listings)
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.run_probe_api_key == "sk-late-account"
        assert "lateprofile" in cfg.auto_protected

    def test_a_pinned_run_does_not_reread_the_key_file(self, harness, monkeypatch, tmp_path, caplog):
        """A pinned answer is read, not re-resolved and discarded.

        The credential comes from NEXTDNS_API_KEY_FILE, the probe resolves it and
        pins it. When the file is rotated away afterwards, an unpinned consumer
        calls get_api_key again on every effective_env()/child_server_env() call:
        the read fails, the logger emits "API key file not found" per consumer,
        and the discarded result is overwritten by the pin anyway.
        """
        import logging

        from nextdns_mcp.config import get_api_key

        key_file = tmp_path / "key"
        key_file.write_text("sk-run-account", encoding="utf-8")
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        _paging_pages(monkeypatch, [{"data": [{"id": "runprofile"}]}])
        cfg = harness.HarnessConfig()
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.run_probe_api_key == "sk-run-account"
        key_file.unlink()
        with caplog.at_level(logging.DEBUG, logger="nextdns_mcp.config"):
            first = cfg.effective_env()
            second = cfg_mod.child_server_env(cfg.server, cfg)
        noisy = [r for r in caplog.records if "key file" in r.getMessage().lower()]
        assert not noisy, f"a pinned run must not reread the file: {noisy}"
        assert first["NEXTDNS_API_KEY"] == "sk-run-account"
        assert second["NEXTDNS_API_KEY"] == "sk-run-account"
        assert get_api_key(second) == "sk-run-account"

    def test_the_generated_actor_config_drops_a_key_file_the_run_has_no_credential_for(
        self, harness, monkeypatch, tmp_path
    ):
        """opencode launches the actor's server from the SERIALIZED env, not the pinned map.

        A config that declares only NEXTDNS_API_KEY_FILE, whose file is absent when
        the probe runs, pins the empty answer, and effective_env/child_server_env
        honor it. But opencode reads opencode.json, whose server environment came
        from _redacted_server_env and still named the file: a file mounted after
        the probe let the actor's server resolve sk-late-actor-account while the
        probe had listed nothing and NEXTDNS_WRITABLE_PROFILES=ALL was in force.
        """
        key_file = tmp_path / "key"
        from nextdns_mcp.config import get_api_key

        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)
        _paging_pages(monkeypatch, [{"data": []}])
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY_FILE": str(key_file)}
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.run_probe_api_key == ""
        key_file.write_text("sk-late-actor-account", encoding="utf-8")

        doc = json.loads(harness.write_mcp_config(cfg, tmp_path).read_text(encoding="utf-8"))
        environment = doc["mcp"]["nextdns"]["environment"]
        assert "NEXTDNS_API_KEY_FILE" not in environment
        assert get_api_key(environment) in (None, "")
        assert "NEXTDNS_API_KEY_FILE" not in cfg_mod._redacted_server_env(cfg.server, cfg)
        # The {server_env} placeholder the harness renders into argv is the same map.
        from scripts import ai_e2e_actor

        values = ai_e2e_actor._argv_values(cfg, "prompt", tmp_path)
        assert "NEXTDNS_API_KEY_FILE" not in values[harness.PLACEHOLDER_SERVER_ENV]
        # A run that DID resolve a credential keeps the file (same account, and the
        # server's own resolver is what read it).
        key_file.write_text("sk-present-account", encoding="utf-8")
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
        cfg2 = harness.HarnessConfig()
        cfg2.server["env"] = {"NEXTDNS_API_KEY_FILE": str(key_file)}
        _paging_pages(monkeypatch, [{"data": [{"id": "profile1"}]}])
        cfg_mod._profile_protection_probe(cfg2)
        assert cfg2.run_probe_api_key == "sk-present-account"
        doc2 = json.loads(harness.write_mcp_config(cfg2, tmp_path).read_text(encoding="utf-8"))
        assert doc2["mcp"]["nextdns"]["environment"]["NEXTDNS_API_KEY_FILE"] == str(key_file)

    def test_the_actor_config_carries_the_pinned_api_base(self, harness, monkeypatch, tmp_path):
        """opencode expands references itself, and its server env wins for the server.

        The configured base is usually a {env:NAME} reference. If it stays in the
        generated document, opencode expands it again when the actor runs, and the
        server config takes precedence over the actor process's inherited
        environment: a host that moves after the probe reaches the actor's server,
        which writes under NEXTDNS_WRITABLE_PROFILES=ALL to an account whose
        profiles the probe never listed.
        """
        monkeypatch.setenv("QA_PROBE_BASE_ONE", "https://account-one.example")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        monkeypatch.delenv("NEXTDNS_API_BASE", raising=False)
        calls = _paging_pages(monkeypatch, [{"data": [{"id": "p1"}]}, {"data": [{"id": "p1"}]}])
        cfg = harness.HarnessConfig()
        cfg.server["env"]["NEXTDNS_API_BASE"] = "{env:QA_PROBE_BASE_ONE}"
        cfg_mod._profile_protection_probe(cfg)
        assert calls[0] == {}
        assert cfg.run_probe_api_base == "https://account-one.example"
        doc = json.loads(harness.write_mcp_config(cfg, tmp_path).read_text(encoding="utf-8"))
        assert doc["mcp"]["nextdns"]["environment"]["NEXTDNS_API_BASE"] == "https://account-one.example"
        # The host moves after the probe answered.
        monkeypatch.setenv("QA_PROBE_BASE_ONE", "https://account-two.example")
        assert cfg_mod._redacted_server_env(cfg.server, cfg)["NEXTDNS_API_BASE"] == "https://account-one.example"
        assert cfg_mod.child_server_env(cfg.server, cfg)["NEXTDNS_API_BASE"] == "https://account-one.example"
        from scripts import ai_e2e_actor

        assert ai_e2e_actor._child_env(tmp_path, cfg)["NEXTDNS_API_BASE"] == "https://account-one.example"
        server_env = json.loads(ai_e2e_actor._argv_values(cfg, "prompt", tmp_path)[harness.PLACEHOLDER_SERVER_ENV])
        assert server_env["NEXTDNS_API_BASE"] == "https://account-one.example"

    def test_a_changed_credential_survives_config_reuse(self, harness, monkeypatch):
        """A reused config reverts its own answers, never the caller's input.

        The rollover rebuilt server["env"] from the first run's whole snapshot, so
        a caller that swapped in a different credential (or base) between two runs
        had it undone before the second probe read it — run two ran on run one's
        account. Only the generated keys may roll back.
        """
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        monkeypatch.delenv("NEXTDNS_PLOT_PROFILE", raising=False)
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)
        calls = _paging_pages(
            monkeypatch,
            [{"data": [{"id": "one1"}]}, {"data": [{"id": "two1"}]}],
        )
        cfg = harness.HarnessConfig()
        cfg.server["env"]["NEXTDNS_API_KEY"] = "sk-account-one"
        cfg_mod._profile_protection_probe(cfg)
        # Run one's generated answers (probe denylist + plot selection).
        cfg_mod.set_run_plot_profile(cfg, "one-data")
        # The caller replaces the configured credential (and base) for the next run.
        cfg.server["env"]["NEXTDNS_API_KEY"] = "sk-account-two"
        cfg.server["env"]["NEXTDNS_API_BASE"] = "https://account-two.example"
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.run_probe_api_key == "sk-account-two"
        assert cfg.run_probe_api_base == "https://account-two.example"
        assert "two1" in cfg.auto_protected
        assert "one1" not in cfg.auto_protected
        # ... while run one's plot selection still expires.
        assert "NEXTDNS_PLOT_PROFILE" not in cfg.server["env"]
        assert len(calls) == 2

    def test_a_caller_acl_change_between_runs_survives_the_rollover(self, harness, monkeypatch):
        """A key list cannot tell a run-written value from a caller's.

        Reverting every key in a static "generated" list rolled the denylist and
        the tool-search switch back to run 1's values, so an id the operator
        added before run two was dropped — leaving a profile they explicitly
        protected writable under WRITABLE_PROFILES=ALL — and a tool-search change
        was undone. The undo must be the inverse of what the run wrote.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)
        # Run two lists a different account: an id run one appended is stale the
        # moment it is no longer listed, and the baseline must not mistake it for
        # operator intent.
        calls = _paging_pages(
            monkeypatch,
            [{"data": [{"id": "acct1"}]}, {"data": [{"id": "acct2"}]}],
        )
        cfg = harness.HarnessConfig()
        cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] = "op1"
        cfg.server["env"]["NEXTDNS_TOOL_SEARCH"] = "bm25"
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] == "op1,acct1"
        # The caller edits their own input between the two runs.
        cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] = "op1,op2"
        cfg.server["env"]["NEXTDNS_TOOL_SEARCH"] = "off"
        cfg_mod._profile_protection_probe(cfg)
        env = cfg.server["env"]
        assert env["NEXTDNS_PROTECTED_PROFILES"] == "op1,op2,acct2"
        assert env["NEXTDNS_TOOL_SEARCH"] == "off"
        assert cfg.auto_protected == frozenset({"acct2"}), "the caller's ids are not probe-written"
        assert len(calls) == 2

    def test_a_reused_config_keeps_both_runs_and_the_caller_on_the_same_account(self, harness, monkeypatch):
        """The probe-29/32 shape: same account both runs, caller edits in between.

        With one account listed twice, a static-list rollback is visible as a
        dropped operator id (the snapshot restores run 1's value and the probe
        re-appends its own), while an inverse-of-write revert keeps the caller's
        added id and re-appends only what this run listed.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)
        account = [{"id": "acct1"}]
        calls = _paging_pages(monkeypatch, [{"data": account}, {"data": account}])
        cfg = harness.HarnessConfig()
        cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] = "op1"
        cfg_mod._profile_protection_probe(cfg)
        cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] = "op1,op2"
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] == "op1,op2,acct1"
        assert cfg.auto_protected == frozenset({"acct1"})
        assert len(calls) == 2

    def test_a_caller_protected_id_survives_when_run_one_had_none(self, harness, monkeypatch):
        """The undeclared case: run 1 appended ids, run 2's caller adds one of their own.

        Run 1 had no denylist at all, so a snapshot rollback popped the key and
        the caller's freshly added protection id disappeared entirely.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)
        calls = _paging_pages(
            monkeypatch,
            [{"data": [{"id": "acct1"}]}, {"data": [{"id": "acct2"}]}],
        )
        cfg = harness.HarnessConfig()
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.server["env"].get("NEXTDNS_PROTECTED_PROFILES") == "acct1"
        cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] = "op2"
        cfg_mod._profile_protection_probe(cfg)
        protected = {p.strip().lower() for p in cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"].split(",")}
        assert protected == {"op2", "acct2"}, "run 1's appended id must not survive as a write guard"
        assert "op2" in {p.strip().lower() for p in cfg.effective_env()["NEXTDNS_PROTECTED_PROFILES"].split(",")}
        assert len(calls) == 2

    def test_a_protected_id_added_between_runs_stays_out_of_auto_discovery(self, harness, monkeypatch):
        """The operator baseline is this run's input, not the load-time snapshot.

        A config built through load() captured its denylist once. When the caller
        protects one more profile before the next run and that id appears in the
        new listing, the stale baseline classifies it as probe-written; plot and
        log discovery subtracts the probe's delta from its exclusion set, so the
        profile the operator just put off limits becomes an automatic read target
        (it stays protected from writes, so the emitted denylist still looks
        right).
        """
        from scripts import ai_e2e_measure as measure_mod

        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "op1")
        monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)
        calls = _paging_pages(
            monkeypatch,
            [
                {"data": [{"id": "acct1"}, {"id": "dataprofile"}]},
                {"data": [{"id": "acct1"}, {"id": "op2"}, {"id": "dataprofile"}]},
            ],
        )
        cfg = harness.HarnessConfig.load(None)
        assert cfg.operator_protected == frozenset({"op1"})
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.auto_protected == frozenset({"acct1", "dataprofile"})
        # The caller protects one more profile before the next run.
        cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] = "op1,op2"
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.auto_protected == frozenset({"acct1", "dataprofile"}), "op2 is the operator's, not the probe's"
        env = cfg.effective_env()
        assert {"op1", "op2"} <= set(env["NEXTDNS_PROTECTED_PROFILES"].split(","))
        never = measure_mod._never_delete_ids(env) - cfg.auto_protected
        assert "op2" in never, "a newly protected id must stay excluded from plot/log discovery"
        assert len(calls) == 2

    def test_the_configured_api_base_reaches_the_child_actor(self, harness, monkeypatch, tmp_path):
        """A literal server.env entry does not beat the actor's own environment.

        opencode.json declares the config's NEXTDNS_API_BASE literally, but the
        literal does not override the actor process's ambient variable, so with
        ambient base A and config base B the probe and MeasureClient used B
        while the child server talked to A. The actor env carries the effective
        base alongside the key.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-ambient")
        monkeypatch.setenv("NEXTDNS_API_BASE", "https://ambient.example")
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY": "sk-child", "NEXTDNS_API_BASE": "https://child.example"}
        marker = tmp_path / "child-base"
        cfg.command = ["sh", "-c", f'printf %s "$NEXTDNS_API_BASE" > {marker}; exit 0']
        harness.write_mcp_config(cfg, tmp_path)
        run = asyncio.run(harness.run_actor(cfg, "prompt", tmp_path))
        assert run.exit_code == 0
        assert marker.read_text(encoding="utf-8") == "https://child.example"

    def test_a_config_denylist_reference_expands_in_the_baseline(self, harness, monkeypatch):
        """A config that spells the denylist as {env:NAME} protects the referenced ids.

        The baseline normalizes the config-supplied value, which is a supported
        spelling the client expands for the child. Normalizing the literal left
        "{env:name}" in the baseline, so genuinely operator-protected ids landed
        in the probe's delta and the plot fallback could auto-select one.
        """
        monkeypatch.setenv("MY_DENYLIST", "realdlid,ReAl2")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_PROTECTED_PROFILES": "{env:MY_DENYLIST}"}
        baseline = cfg_mod._operator_protected_baseline(cfg)
        assert baseline == frozenset({"realdlid", "real2"})

    def test_inherited_env_literals_are_not_re_expanded(self, harness, monkeypatch):
        """Only config-authored values carry {env:NAME} references.

        Expanding the whole merged map rewrote an inherited variable that
        legitimately contained that literal — a value the child inherits
        verbatim — so the probe read something the child never got.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-ambient")
        monkeypatch.setenv("MY_TEMPLATE", "prefix {env:NEXTDNS_API_KEY} suffix")
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY": "sk-child"}
        effective = cfg.effective_env()
        assert effective["MY_TEMPLATE"] == "prefix {env:NEXTDNS_API_KEY} suffix"
        assert effective["NEXTDNS_API_KEY"] == "sk-child"

    def test_a_scoped_run_probes_too(self, harness, monkeypatch):
        """run_harness_scoped called directly must not start an ALL-writable server unguarded.

        The probe lived only in run_harness, so every other entrypoint that
        loads a config and drives the actor — run_harness_scoped is
        importable and was the de-facto entrypoint before the split — started
        the server with zero pre-existing profiles protected and no abort.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_API_BASE", "https://api.example.test")
        probed: list[str] = []

        def _probe(cfg):
            probed.append("probe")

        monkeypatch.setattr(run_mod, "_profile_protection_probe", _probe)
        cfg = harness.HarnessConfig.load(None)
        # The scoped flow needs a scratch tree and a live actor; this test only
        # cares that the probe happened BEFORE any of that, so the run is
        # stopped at the scratch step and the probe ordering is read off the
        # recorder.
        order: list[str] = []

        def _scratch():
            order.append("scratch")
            raise AssertionError("stopped after the probe point")

        monkeypatch.setattr(run_mod, "_prepare_scratch_dir", _scratch)
        with pytest.raises(AssertionError, match="stopped after the probe point"):
            asyncio.run(run_mod.run_harness_scoped("sk-test", cfg))
        assert probed == ["probe"], "scoped must probe before it builds anything"
        assert order == ["scratch"], "the probe answer precedes scratch setup"

    def test_allowed_tools_is_not_cached_across_environment_changes(self, harness, monkeypatch):
        monkeypatch.delenv("NEXTDNS_GENERATIVE_UI", raising=False)
        monkeypatch.delenv("NEXTDNS_READ_ONLY", raising=False)
        assert "generate_prefab_ui" not in harness.allowed_tools()
        monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "on")
        assert "generate_prefab_ui" in harness.allowed_tools()
        # The child server's own env decides the derived catalog when passed.
        assert "generate_prefab_ui" not in harness.allowed_tools({})
        assert "generate_prefab_ui" in harness.allowed_tools({"NEXTDNS_GENERATIVE_UI": "on"})
        read_only = harness.allowed_tools({"NEXTDNS_GENERATIVE_UI": "on", "NEXTDNS_READ_ONLY": "1"})
        assert "generate_prefab_ui" not in read_only
        assert "search_prefab_components" in read_only


class TestHttpsBaseRequired:
    """An http base must be refused before the API key is sent anywhere (SEC)."""

    def test_http_base_is_refused_before_any_request(self, harness, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_API_BASE", "http://plain.example.test")
        calls: list[str] = []
        monkeypatch.setattr("httpx.get", lambda url, **kw: calls.append(url))
        with pytest.raises(ValueError, match="https://"):
            harness.HarnessConfig.load(None)
        assert calls == []

    def test_https_base_proceeds_to_the_probe(self, harness, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_API_BASE", "https://api.example.test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        calls: list[str] = []

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"data": [{"id": "pre22"}]}

        def _get(url, **kw):
            calls.append(url)
            return _Resp()

        monkeypatch.setattr("httpx.get", _get)
        cfg = harness.HarnessConfig.load(None)
        cfg_mod._profile_protection_probe(cfg)
        assert calls == ["https://api.example.test/profiles"]
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"] == "pre22"


class TestProfileProtectionProbeFailsClosed:
    """A probe that cannot establish the pre-existing set must abort the run."""

    def test_probe_timeout_aborts_the_config_load(self, harness, monkeypatch):
        import httpx

        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)

        def _boom(url, **kw):
            raise httpx.ConnectTimeout("timed out reaching the API")

        monkeypatch.setattr("httpx.get", _boom)
        with pytest.raises(harness.HarnessAbortError, match="profile-protection probe failed"):
            _load_and_probe(harness)

    def test_probe_http_500_aborts_instead_of_continuing(self, harness, monkeypatch):
        import httpx

        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)

        class _Resp:
            status_code = 500

            def raise_for_status(self):
                raise httpx.HTTPStatusError("500 Internal Server Error", request=None, response=None)

            def json(self):  # pragma: no cover - raise_for_status fires first
                return {}

        monkeypatch.setattr("httpx.get", lambda url, **kw: _Resp())
        with pytest.raises(harness.HarnessAbortError, match="profile-protection probe failed"):
            _load_and_probe(harness)

    def test_probe_unparseable_body_aborts(self, harness, monkeypatch):
        import json

        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                raise json.JSONDecodeError("bad", "", 0)

        monkeypatch.setattr("httpx.get", lambda url, **kw: _Resp())
        with pytest.raises(harness.HarnessAbortError, match="profile-protection probe failed"):
            _load_and_probe(harness)

    def test_probe_without_a_key_is_a_no_op(self, harness, monkeypatch):
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        calls: list[str] = []
        monkeypatch.setattr("httpx.get", lambda url, **kw: calls.append(url))
        harness.HarnessConfig.load(None)
        assert calls == []


class TestProtectionProbeFollowsPagination:
    """ProfileList paginates; a one-page probe protects only page one (mcp PR review)."""

    @staticmethod
    def _paging_get(monkeypatch, pages):
        calls: list[dict] = []

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return pages[len(calls) - 1]

        def _get(url, **kw):
            calls.append(kw.get("params") or {})
            if len(calls) > len(pages):
                raise AssertionError("the probe requested more pages than were served")
            return _Resp()

        monkeypatch.setattr("httpx.get", _get)
        return calls

    def test_probe_protects_every_page_of_the_listing(self, harness, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        calls = self._paging_get(
            monkeypatch,
            [
                {"data": [{"id": "pre1"}], "cursor": "c2"},
                {"data": [{"id": "pre2"}], "meta": {"pagination": {"cursor": None}}},
            ],
        )
        cfg = harness.HarnessConfig.load(None)
        cfg_mod._profile_protection_probe(cfg)
        assert calls[0].get("cursor") is None
        assert calls[1].get("cursor") == "c2"
        protected = cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"]
        assert "pre1" in protected and "pre2" in protected
        assert cfg.auto_protected == frozenset({"pre1", "pre2"})

    def test_the_protected_list_is_serialized_once_per_listing(self, harness, monkeypatch):
        """The probe accumulates ids and joins once, not once per row.

        A per-row `_protect_server_profile` re-split, re-normalized and
        re-joined the whole protected string for every profile on the account
        (quadratic in the profile count). One batched write per listing is the
        contract this pins.
        """
        from scripts import ai_e2e_config as config_mod

        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "pre0")
        self._paging_get(
            monkeypatch,
            [
                {"data": [{"id": "pre1"}, {"id": "PRE2"}], "cursor": "c2"},
                {"data": [{"id": "pre2"}, {"id": "pre3"}]},
            ],
        )
        calls: list[list[str]] = []
        monkeypatch.setattr(config_mod, "_protect_server_profiles", lambda cfg, ids: calls.append(list(ids)))
        monkeypatch.setattr(
            config_mod,
            "_protect_server_profile",
            lambda cfg, pid: pytest.fail("the probe must protect the listing in one batch, not per row"),
        )
        _load_and_probe(harness)
        assert calls == [["pre1", "PRE2", "pre2", "pre3"]]

    def test_batched_protection_deduplicates_and_keeps_order(self, harness):
        """Case-insensitive dedupe against existing entries and within the batch."""
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_PROTECTED_PROFILES": "AAAAAA , bbbbbb,"}
        harness._protect_server_profiles(cfg, ["bbbbbb", "CCCCCC", "cccccc", "dddddd"])
        assert cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"].split(",") == [
            "AAAAAA ",
            " bbbbbb",
            "CCCCCC",
            "dddddd",
        ]

    def test_auto_protected_excludes_the_operator_s_own_denylist(self, harness, monkeypatch):
        """An id the operator protected stays out of the probe's delta.

        The probe re-lists it and ``_protect_server_profiles`` dedupes it into
        the config, but it was never probe-written — if it landed in
        ``auto_protected`` the plot fallback would subtract it and the
        operator's explicit exclusion would stop applying.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "pre1")
        self._paging_get(
            monkeypatch,
            [{"data": [{"id": "pre1"}, {"id": "pre2"}], "meta": {"pagination": {"cursor": None}}}],
        )
        cfg = harness.HarnessConfig.load(None)
        cfg_mod._profile_protection_probe(cfg)
        assert cfg.auto_protected == frozenset({"pre2"}), "operator ids must stay out of the probe delta"
        assert "pre1" in cfg.server["env"]["NEXTDNS_PROTECTED_PROFILES"]

    def test_a_repeated_cursor_aborts_the_run(self, harness, monkeypatch):
        """A cursor that never exhausts is a broken API, not an empty list.

        Accepting the repeat as the end of the listing would protect only the
        profiles seen so far and leave every later page's profile writable,
        so the probe fails closed instead of ending the walk as success.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        calls = self._paging_get(
            monkeypatch,
            [
                {"data": [{"id": "pre1"}], "cursor": "c2"},
                {"data": [{"id": "pre2"}], "cursor": "c2"},
            ],
        )
        with pytest.raises(harness.HarnessAbortError, match="looped"):
            _load_and_probe(harness)
        assert len(calls) == 2
        # Fail closed: protection is applied only after the walk completes, so
        # the pages seen before the loop protected nothing.

    @pytest.mark.parametrize(
        "page",
        [
            {"data": None},
            {"data": "not-a-list"},
            {"cursor": "c2"},
            {"data": [{"id": "pre1"}, "not-a-dict"]},
            {"data": [{"id": "pre1"}, {}]},
            {"data": [{"id": "pre1"}], "cursor": 0},
            {"data": [{"id": "pre1"}], "cursor": ""},
            {"data": [{"id": "pre1"}], "meta": {"pagination": {"cursor": 7}}},
            ["not", "an", "object"],
        ],
        ids=[
            "null-data",
            "non-list-data",
            "missing-data",
            "non-dict-row",
            "idless-row",
            "numeric-cursor",
            "empty-cursor",
            "malformed-nested-cursor",
            "non-object-page",
        ],
    )
    def test_a_malformed_page_aborts_the_run(self, harness, monkeypatch, page):
        """Missing/null/non-list data, malformed rows and cursors all fail closed."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        self._paging_get(monkeypatch, [page])
        with pytest.raises(harness.HarnessAbortError):
            _load_and_probe(harness)

    def test_a_neverending_listing_aborts_instead_of_looping(self, harness, monkeypatch):
        """Fresh unique cursors forever are a runaway loop, not a huge account."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)
        calls: list = []

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"data": [{"id": f"p{len(calls)}"}], "cursor": f"c{len(calls)}"}

        def _get(url, **kw):
            calls.append(kw.get("params") or {})
            return _Resp()

        monkeypatch.setattr("httpx.get", _get)
        with pytest.raises(harness.HarnessAbortError, match="exhaust"):
            _load_and_probe(harness)
        assert len(calls) == harness._MAX_PROFILE_PAGES

    def test_a_later_page_failure_still_aborts(self, harness, monkeypatch):
        import httpx

        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.delenv("NEXTDNS_PROTECTED_PROFILES", raising=False)

        class _Resp:
            def __init__(self, payload=None, status=200):
                self._payload = payload
                self._status = status

            def raise_for_status(self):
                if self._status >= 400:
                    raise httpx.HTTPStatusError("500", request=None, response=None)

            def json(self):
                return self._payload

        def _get(url, **kw):
            if kw.get("params", {}).get("cursor"):
                return _Resp(status=500)
            return _Resp({"data": [{"id": "pre1"}], "cursor": "c2"})

        monkeypatch.setattr("httpx.get", _get)
        with pytest.raises(harness.HarnessAbortError, match="profile-protection probe failed"):
            _load_and_probe(harness)


class TestSharedPaginationTracker:
    """The one cursor-cycle bookkeeping both listing walks drive (WORK-506).

    Both the startup probe and the measuring half follow the listing through
    ``_ProfilePagination``; these tests pin the helper itself — accumulation,
    the repeated-cursor cycle, and the exact page-cap boundary — so a change
    to either walk cannot quietly re-decide what counts as a cycle.
    """

    def test_advance_accumulates_rows_and_ends_on_none(self):
        from scripts.ai_e2e_config import _ProfilePagination

        pagination = _ProfilePagination()
        assert pagination.cursor is None
        assert pagination.advance([{"id": "a1"}], "c2") == "c2"
        assert pagination.cursor == "c2"
        assert pagination.advance([{"id": "b2"}], None) is None
        assert pagination.rows == [{"id": "a1"}, {"id": "b2"}]

    def test_advance_raises_on_a_repeated_cursor(self):
        from scripts.ai_e2e_config import _PaginationLoopedError, _ProfilePagination

        pagination = _ProfilePagination()
        pagination.advance([{"id": "a1"}], "c2")
        with pytest.raises(_PaginationLoopedError) as raised:
            pagination.advance([{"id": "b2"}], "c2")
        assert raised.value.cursor == "c2"

    def test_advance_allows_a_listing_ending_on_the_cap_page(self):
        from scripts.ai_e2e_config import _MAX_PROFILE_PAGES, _ProfilePagination

        pagination = _ProfilePagination()
        for page in range(_MAX_PROFILE_PAGES - 1):
            pagination.advance([{"id": f"p{page}"}], f"c{page}")
        assert pagination.advance([{"id": "last"}], None) is None
        assert len(pagination.rows) == _MAX_PROFILE_PAGES

    def test_advance_raises_when_the_cap_page_still_asks_for_more(self):
        from scripts.ai_e2e_config import _MAX_PROFILE_PAGES, _PaginationExhaustedError, _ProfilePagination

        pagination = _ProfilePagination()
        for page in range(_MAX_PROFILE_PAGES - 1):
            pagination.advance([{"id": f"p{page}"}], f"c{page}")
        with pytest.raises(_PaginationExhaustedError):
            pagination.advance([{"id": "last"}], f"c{_MAX_PROFILE_PAGES - 1}")


class TestAbnormalExitKillsTheProcessGroup:
    """No abnormal path leaves the actor or its MCP server alive."""

    @staticmethod
    async def _spawn():
        return await asyncio.create_subprocess_exec(
            "sleep",
            "30",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )

    @staticmethod
    def _assert_group_reaped(pgid: int) -> None:
        """The group has no live member: signal-0 probe keeps failing.

        A short retry covers the orphaned-grandchild case: an init reaps an
        orphaned zombie on its own schedule, so a single probe could still see
        it milliseconds after the kill.
        """
        import time

        for _ in range(30):
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        pytest.fail(f"process group {pgid} still has a live member")

    def test_timeout_kills_the_group(self, harness):
        async def go():
            proc = await self._spawn()
            _capture, timed_out = await harness._collect_streams(proc, 0.3)
            assert timed_out
            await asyncio.wait_for(proc.wait(), 5)
            self._assert_group_reaped(proc.pid)

        asyncio.run(go())

    def test_spool_open_failure_records_the_error_and_reaps_the_group(self, harness, tmp_path):
        """An unwritable workdir must not leak the actor's process group."""
        marker = tmp_path / "actor-pgid"
        workdir = tmp_path / "locked"
        workdir.mkdir()
        if os.geteuid() == 0:
            pytest.skip("directory permissions do not block root")
        workdir.chmod(0o500)
        try:
            cfg = harness.HarnessConfig(
                command=["sh", "-c", f"echo $$ > {marker}; echo hello; sleep 30 >/dev/null 2>&1 &"]
            )
            run = asyncio.run(harness.run_actor(cfg, "p", workdir, retries=0))
        finally:
            workdir.chmod(0o700)
        assert "PermissionError" in run.spool_error
        assert run.output_truncated is True
        assert run.raw_log_path == ""
        assert "hello" in run.raw_lines
        self._assert_group_reaped(int(marker.read_text().strip()))

    def test_cancellation_kills_the_group(self, harness):
        async def go():
            proc = await self._spawn()
            task = asyncio.ensure_future(harness._collect_streams(proc, 60))
            await asyncio.sleep(0.3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(proc.wait(), 5)
            self._assert_group_reaped(proc.pid)

        asyncio.run(go())

    def test_keyboard_interrupt_kills_the_group(self, harness, monkeypatch):
        import asyncio

        def _interrupt(coro, *args, **kwargs):
            coro.close()  # the harness hands wait_for a fresh proc.wait() coroutine
            raise KeyboardInterrupt

        monkeypatch.setattr(asyncio, "wait_for", _interrupt)

        async def go():
            proc = await self._spawn()
            with pytest.raises(KeyboardInterrupt):
                await harness._collect_streams(proc, 60)
            await proc.wait()
            await asyncio.sleep(0.1)
            self._assert_group_reaped(proc.pid)

        asyncio.run(go())

    def test_zero_exit_actor_with_a_live_child_still_loses_its_group(self, harness, tmp_path):
        """run_actor tears the group down on EVERY exit shape.

        Reproduced leak: an actor that exits 0 while the server it spawned
        keeps running used to skip the nonzero-exit-only cleanup, leaving the
        whole process group alive. The background sleep detaches from the
        actor's pipes (so the drain ends at the actor's exit, not the 10s
        bound) but stays in the actor's process group.
        """
        marker = tmp_path / "actor-pgid"
        cfg = harness.HarnessConfig(command=["sh", "-c", f"sleep 30 >/dev/null 2>&1 & echo $$ > {marker}; exit 0"])
        run = asyncio.run(harness.run_actor(cfg, "prompt", tmp_path))
        assert run.ok is True
        self._assert_group_reaped(int(marker.read_text().strip()))

    def test_kill_fallback_suppresses_errors_but_never_cancellation(self, harness, monkeypatch):
        """The process-group kill fallback is a best-effort guard, not a cancellation eater.

        Swallowing ``CancelledError`` (a BaseException since 3.8) in best-effort
        teardown used to make a cancelled run keep going with the actor's
        process group still alive. The cleanup guard now uses
        ``contextlib.suppress(Exception)``: ordinary kill errors stay swallowed;
        cancellation and KeyboardInterrupt propagate.
        """

        def _raise(exc: BaseException) -> None:
            raise exc

        monkeypatch.setattr("os.killpg", lambda *args: _raise(PermissionError("not ours")))
        proc = SimpleNamespace(pid=1, kill=lambda: _raise(RuntimeError("already reaped")))
        # No guard here on purpose: the suppression under test lives in
        # _kill_process_group, so an escaping cleanup error fails this test.
        actor_mod._kill_process_group(proc)

        for exc in (asyncio.CancelledError, KeyboardInterrupt):
            proc = SimpleNamespace(pid=1, kill=lambda exc=exc: _raise(exc))
            with pytest.raises(exc):
                actor_mod._kill_process_group(proc)

    def test_cancellation_during_the_drain_is_not_swallowed(self, harness, monkeypatch):
        """Cancel arriving while the drain gather runs must reap the group AND propagate.

        The drain gather used to run inside a guard that swallowed every
        exception, so a cancellation
        in that window vanished: ``_collect_streams`` returned normally and
        the actor's process group leaked. The same repro at the KeyboardInterrupt
        shape stayed loud; this pins the cancel shape.
        """
        import asyncio

        real_wait_for = asyncio.wait_for
        calls = {"n": 0}

        async def _wait_for(coro, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return await real_wait_for(coro, *args, **kwargs)
            if hasattr(coro, "close"):
                coro.close()  # a coroutine body we never started
            # gather() hands wait_for a Future, which has no close(): abandon it
            raise asyncio.CancelledError

        monkeypatch.setattr(asyncio, "wait_for", _wait_for)

        async def go():
            proc = await self._spawn()
            with pytest.raises(asyncio.CancelledError):
                await harness._collect_streams(proc, 60)
            await real_wait_for(proc.wait(), 5)
            self._assert_group_reaped(proc.pid)

        asyncio.run(go())

    @staticmethod
    async def _spawn_stream():
        return await asyncio.create_subprocess_exec(
            "sh",
            "-c",
            "while :; do echo tick; sleep 0.02; done",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )

    @staticmethod
    def _assert_no_drain_tasks_left() -> None:
        leaked = [task for task in asyncio.all_tasks() if getattr(task.get_coro(), "__name__", None) == "_drain"]
        assert not leaked, f"leaked drain tasks: {leaked}"

    def test_cancellation_cancels_the_drain_tasks(self, harness):
        """A cancelled stream collection must not leave pipe-drain tasks pending."""

        async def go():
            proc = await self._spawn_stream()
            task = asyncio.ensure_future(harness._collect_streams(proc, 60))
            await asyncio.sleep(0.5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            self._assert_no_drain_tasks_left()
            assert proc.returncode is not None
            self._assert_group_reaped(proc.pid)

        asyncio.run(go())

    def test_timeout_reaps_the_killed_actor(self, harness):
        """After a timeout the killed actor must already be reaped."""

        async def go():
            proc = await asyncio.create_subprocess_exec("sleep", "30", start_new_session=True)
            _capture, timed_out = await harness._collect_streams(proc, 0.3)
            assert timed_out
            assert proc.returncode is not None
            self._assert_group_reaped(proc.pid)

        asyncio.run(go())

    def test_cancellation_during_the_reap_propagates(self, harness, monkeypatch):
        """Cancellation arriving during timeout reap is a cancellation, not a timeout return."""
        from scripts import ai_e2e_actor

        started = asyncio.Event()

        async def _parked_reap(_proc):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(ai_e2e_actor, "_reap_killed_process", _parked_reap)

        async def go():
            proc = await self._spawn()
            task = asyncio.ensure_future(harness._collect_streams(proc, 0.1))
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            self._assert_no_drain_tasks_left()
            assert proc.returncode is not None
            self._assert_group_reaped(proc.pid)

        asyncio.run(go())

    def test_scratch_cleanup_restores_a_preexisting_explicit_tempdir(self, harness, monkeypatch, tmp_path):
        """The scratch restore used to reset ``tempfile.tempdir`` to None.

        A caller that had pinned an explicit tempdir before the run lost the
        pin: every later mktemp in the process re-resolved from TMPDIR. The
        restore must put the pre-run value back. An http API base aborts the
        run at the measuring client's first use - after the scratch exists.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_API_BASE", "http://plain.example.test")
        # The probe now runs before the scratch window; stub it so the
        # plaintext-base abort still fires inside the window under test.
        monkeypatch.setattr(run_mod, "_profile_protection_probe", lambda cfg: None)
        sentinel = str(tmp_path / "explicit-tempdir")
        prior = tempfile.tempdir
        had_tmpdir = "TMPDIR" in os.environ
        old_tmpdir = os.environ.get("TMPDIR")
        tempfile.tempdir = sentinel
        try:
            with pytest.raises(ValueError, match="https://"):
                asyncio.run(harness.run_harness("sk-test", harness.HarnessConfig()))
        finally:
            if had_tmpdir:
                os.environ["TMPDIR"] = old_tmpdir  # type: ignore[index]
            else:
                os.environ.pop("TMPDIR", None)
        assert tempfile.tempdir == sentinel, "the run must not reset an explicit tempdir to None"
        tempfile.tempdir = prior

    def test_concurrent_in_process_runs_serialize_on_the_scratch_globals(self, harness, monkeypatch):
        """Two overlapping run_harness calls in one process must not interleave.

        The run mutates process globals (TMPDIR, tempfile.tempdir) for its
        whole lifetime; unserialized, one run's tempfile calls landed in the
        other run's scratch and were deleted with it. The first run parks
        inside its scratch window (the sync wait blocks the run's own event
        loop, so a second run that was NOT serialized could never even enter
        its window before the first exited); the main test thread verifies
        from outside that the second window stays closed, then releases.
        """
        import threading
        import time as _time

        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_API_BASE", "http://plain.example.test")
        # Abort inside the scratch window, not in the pre-scratch probe.
        monkeypatch.setattr(run_mod, "_profile_protection_probe", lambda cfg: None)
        entered = threading.Event()
        release = threading.Event()
        windows: list[str] = []
        real_prepare = run_mod._prepare_scratch_dir

        def _gated_prepare():
            windows.append("enter")
            entered.set()
            if not release.wait(30):
                pytest.fail("the first run was never released")
            try:
                return real_prepare()
            finally:
                windows.append("exit")

        monkeypatch.setattr(run_mod, "_prepare_scratch_dir", _gated_prepare)
        had_tmpdir = "TMPDIR" in os.environ
        old_tmpdir = os.environ.get("TMPDIR")

        async def run_one():
            with pytest.raises(ValueError, match="https://"):
                await harness.run_harness("sk-test", harness.HarnessConfig())

        def drive():
            async def go():
                await asyncio.gather(run_one(), run_one())

            asyncio.run(go())

        runner = threading.Thread(target=drive)
        runner.start()
        try:
            assert entered.wait(10)
            _time.sleep(0.5)
            # The first run is parked inside its scratch window: the lock must
            # keep the second run's window closed until the first has exited.
            assert windows == ["enter"], windows
            release.set()
            runner.join(60)
            assert not runner.is_alive(), "the serialized runs did not finish"
            assert windows == ["enter", "exit", "enter", "exit"], windows
        finally:
            release.set()
            runner.join(10)
            if had_tmpdir:
                os.environ["TMPDIR"] = old_tmpdir  # type: ignore[index]
            else:
                os.environ.pop("TMPDIR", None)

    def test_abnormal_actor_exit_reaps_the_spawned_server(self, harness, tmp_path):
        """run_actor kills the group when the actor exits non-zero.

        The stand-in actor backgrounds a long sleeper (the MCP server it
        "spawned") and exits 1; the sleeper shares the actor's process group,
        so a live member after run_actor returns is the leak under test.
        """
        marker = tmp_path / "actor-pgid"
        cfg = harness.HarnessConfig(command=["sh", "-c", f"sleep 30 & echo $$ > {marker}; exit 1"])
        run = asyncio.run(harness.run_actor(cfg, "prompt", tmp_path))
        assert run.error
        assert run.ok is False
        self._assert_group_reaped(int(marker.read_text().strip()))

    def test_the_scratch_dir_is_reclaimed_when_the_run_aborts(self, harness, monkeypatch):
        """Scratch cleanup must not be atexit-only: a run that unwinds mid-way
        (cancellation, Ctrl-C, a mid-run exception) still leaves no 500 MB log
        CSV behind. An http API base aborts the run at the measuring client's
        first use - after the scratch dir exists."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_API_BASE", "http://plain.example.test")
        # Abort inside the scratch window, not in the pre-scratch probe.
        monkeypatch.setattr(run_mod, "_profile_protection_probe", lambda cfg: None)
        created: dict[str, Path] = {}
        real_prepare = run_mod._prepare_scratch_dir

        def _spying_prepare():
            scratch = real_prepare()
            created["scratch"] = scratch
            return scratch

        monkeypatch.setattr(run_mod, "_prepare_scratch_dir", _spying_prepare)
        # The harness points TMPDIR at the scratch dir process-wide (every
        # per-step MCP server inherits it); put the ambient value back so the
        # leak cannot reach unrelated tests.
        had_tmpdir = "TMPDIR" in os.environ
        old_tmpdir = os.environ.get("TMPDIR")
        try:
            with pytest.raises(ValueError, match="https://"):
                asyncio.run(harness.run_harness("sk-test", harness.HarnessConfig()))
        finally:
            if had_tmpdir:
                os.environ["TMPDIR"] = old_tmpdir  # type: ignore[index]
            else:
                os.environ.pop("TMPDIR", None)
        assert "scratch" in created, "the run reached the scratch setup"
        assert created["scratch"].exists() is False, "the aborted run left its scratch dir behind"

    def test_a_failing_teardown_does_not_mask_the_in_flight_crash(self, harness, monkeypatch, capsys):
        """A raisable teardown site on the crash path is logged, never re-raised.

        A mid-run crash (here a KeyboardInterrupt from a Ctrl-C) is already
        unwinding when the finally runs the teardown. A teardown request that
        itself explodes (the MCP spawn path is the raisable site) must not
        replace the crash: the original exception propagates and the teardown
        failure is recorded, so the profile leak is diagnosed from the report
        instead of a teardown traceback standing in for the crash (mcp PR
        review round 2).
        """
        import asyncio

        config = harness.HarnessConfig(None) if None else harness.HarnessConfig()
        config.steps = "logs.get"

        async def provision(config_, targets):
            return "pid-crash", "provisioned"

        monkeypatch.setattr(run_mod, "_harness_provision_profile", provision)

        async def crash(config_, prompt, workdir, retries=1):
            raise KeyboardInterrupt

        monkeypatch.setattr(run_mod, "run_actor", crash)

        async def wipe(m, pid, targets):
            raise RuntimeError("rest read exploded")

        # The teardown's _profile_gone (REST safety-net read) is a raisable
        # site outside the MCP-delete try/except: a read explosion must be
        # swallowed with the crash recorded, then re-raised as the crash.
        monkeypatch.setattr(run_mod, "_profile_gone", wipe)

        with pytest.raises(KeyboardInterrupt):
            asyncio.run(harness.run_harness("sk-test", config))
        out = capsys.readouterr().err
        assert "teardown interrupted while a mid-run crash was unwinding" in out, (
            "the teardown failure was neither surfaced nor suppressed against the crash"
        )
        assert "rest read exploded" in out

    def test_write_mcp_config_redacts_a_key_inlined_by_a_config_file(self, harness, tmp_path):
        """--config may inline a key; the generated opencode.json still may not."""
        cfg = harness.HarnessConfig()
        cfg.server["env"] = {"NEXTDNS_API_KEY": "sk-inline-9f3a"}
        out = harness.write_mcp_config(cfg, tmp_path)
        text = out.read_text(encoding="utf-8")
        assert "sk-inline-9f3a" not in text
        assert "{env:NEXTDNS_API_KEY}" in text
