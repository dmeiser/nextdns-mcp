"""Shared subprocess import-isolation probe for the unit suite.

Several boundary tests must prove a fresh interpreter does not pull a heavy
optional tree (``prefab_ui``, ``matplotlib``) into ``sys.modules``. Each test
used to hand-roll the same subprocess boilerplate; this helper runs the
probe once-shaped code and asserts the excluded module stayed out.

SPDX-License-Identifier: MIT
"""

import subprocess
import sys
from collections.abc import Iterable


def assert_import_excludes(
    import_lines: Iterable[str],
    excluded: str,
    extra_assertions: Iterable[str] = (),
) -> None:
    """Run ``import_lines`` in a fresh interpreter and assert ``excluded`` never loads.

    ``extra_assertions`` are source lines run after the exclusion check, for
    callers that also assert a value or a second module's absence.
    """
    if isinstance(import_lines, str):
        import_lines = (import_lines,)
    if isinstance(extra_assertions, str):
        extra_assertions = (extra_assertions,)
    lines = [
        "import sys",
        *import_lines,
        f"assert not any(m == {excluded!r} or m.startswith({excluded + '.'!r}) for m in sys.modules)",
        *extra_assertions,
        "print('ok')",
    ]
    result = subprocess.run(
        [sys.executable, "-c", "\n".join(lines) + "\n"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
