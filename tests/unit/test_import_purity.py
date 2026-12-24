"""Fresh-subprocess import purity tests for the default server (ADR 0004 §1, §7, ADR 0011).

SPDX-License-Identifier: MIT
"""

import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("gen_ui_value", [None, "off"])
def test_default_server_import_and_build_are_pure(gen_ui_value: str | None) -> None:
    """Importing ``nextdns_mcp.server`` and building the default server loads no UI/sandbox stack."""
    env = dict(os.environ)
    if gen_ui_value is None:
        env.pop("NEXTDNS_GENERATIVE_UI", None)
    else:
        env["NEXTDNS_GENERATIVE_UI"] = gen_ui_value

    code = """
import os
import sys

before_env = dict(os.environ)
import nextdns_mcp.server as server

after_import_env = dict(os.environ)
assert after_import_env == before_env, f"import mutated env: {set(before_env.items()) ^ set(after_import_env.items())}"

mcp = server.build_mcp_server()
assert mcp is not None

after_build_env = dict(os.environ)
assert after_build_env == before_env, f"build mutated env: {set(before_env.items()) ^ set(after_build_env.items())}"

forbidden = (
    "prefab_ui",
    "nextdns_mcp.generative_validation",
    "nextdns_mcp.generative_sandbox",
)
loaded = [name for name in forbidden if name in sys.modules or any(m.startswith(name + ".") for m in sys.modules)]
assert not loaded, f"forbidden modules loaded: {loaded}"
print("ok")
"""
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr or result.stdout
    assert result.stdout.strip() == "ok"
