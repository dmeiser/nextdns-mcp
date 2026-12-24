"""Fresh-subprocess import purity tests (ADR 0004 §1, §7, ADR 0011).

The default server's import-and-build stays off the heavy stack, the errors
and call-log package roots resolve their heavier names lazily (PEP 562) so a
consumer that never asks for them never executes them, and the logs package
binds its own modules' objects rather than copying them.

SPDX-License-Identifier: MIT
"""

import os
import subprocess
import sys

import pytest

from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.logs import retention, tool


def _fresh_interpreter(code: str) -> str:
    """Run ``code`` in an interpreter that has imported nothing of ours yet.

    These probes need a process of their own: this test module has already
    imported the package surface, so ``sys.modules`` here says nothing about
    what one import pulls in.
    """
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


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
    "nextdns_mcp.apps.generative",
)
loaded = [name for name in forbidden if name in sys.modules or any(m.startswith(name + ".") for m in sys.modules)]
assert not loaded, f"forbidden modules loaded: {loaded}"
print("ok")
"""
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr or result.stdout
    assert result.stdout.strip() == "ok"


def test_lightweight_import_loads_no_parser_stack() -> None:
    """The errors root costs nothing but itself until a consumer asks for a parser.

    ``codes`` and ``exceptions`` are the lightweight surface every consumer
    needs; the body/http/upstream names resolve lazily (PEP 562), so branching
    on ``ErrorCode`` never executes the response-body slicing and header
    parsing. Asking for one parser lands its module in ``sys.modules``.
    """
    code = "import sys\n"
    code += "import nextdns_mcp.errors.codes\n"
    code += "from nextdns_mcp.errors import ErrorCode, NextDNSError, error_payload\n"
    code += "assert ErrorCode and NextDNSError and error_payload\n"
    code += "parsers = ('body', 'http', 'rate_limit', 'upstream')\n"
    code += "loaded = [p for p in parsers if f'nextdns_mcp.errors.{p}' in sys.modules]\n"
    code += "assert not loaded, loaded\n"
    code += "from nextdns_mcp.errors import http_error_payload\n"
    code += "assert 'nextdns_mcp.errors.http' in sys.modules\n"
    code += "print('ok')\n"
    assert _fresh_interpreter(code) == "ok"


def test_store_import_loads_no_middleware_and_no_fastmcp() -> None:
    """Reading rows is plain Python: the FastMCP hook stays on the write side.

    Importing ``nextdns_mcp.call_log.store`` - what the e2e harness and every
    row reader does - pulls no middleware and no fastmcp. The hook resolves
    lazily, and asking for it still loads it.
    """
    code = "import sys\n"
    code += "import nextdns_mcp.call_log.store\n"
    code += "from nextdns_mcp.call_log import CALL_LOG_ENV, read_call_log_rows, result_error\n"
    code += "assert CALL_LOG_ENV and read_call_log_rows and result_error\n"
    code += "assert 'nextdns_mcp.call_log.middleware' not in sys.modules\n"
    code += "assert not any(m == 'fastmcp' or m.startswith('fastmcp.') for m in sys.modules)\n"
    code += "from nextdns_mcp.call_log import CallLogMiddleware\n"
    code += "assert CallLogMiddleware and 'nextdns_mcp.call_log.middleware' in sys.modules\n"
    code += "print('ok')\n"
    assert _fresh_interpreter(code) == "ok"


def test_logs_package_surface_binds_owning_module_objects() -> None:
    """Callers resolve these names on the package, so the package binds the owning module's object."""
    surface = {
        "cleanup_successful_downloads": retention,
        "download_logs_to_tempfile": tool,
        "MAX_RETAINED_DOWNLOADS": retention,
    }
    for name, owner in surface.items():
        assert getattr(logs_module, name) is getattr(owner, name), f"logs.{name} is not retention/tool's own"
