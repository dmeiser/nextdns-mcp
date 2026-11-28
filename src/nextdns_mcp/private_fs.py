"""The one fail-closed private-file open (issue #804).

SPDX-License-Identifier: MIT

The call log and the E2E harness both hold account data, so both write through
this function: a descriptor is created ``0600`` and validated before anything
is written. It depends on the standard library only, so the call-log file
contract stays importable without a server - ``utils`` re-exports the name for
existing callers, but this is where the implementation lives.
"""

import errno
import os
import stat
from typing import TextIO, cast


def open_private_file(path: str | os.PathLike[str], mode: str = "w") -> TextIO:
    """Open ``path`` for writing with its permissions guaranteed 0600, or raise.

    ``open(..., "w")`` applies the process umask (often ``0022``) at creation;
    ``os.open`` with an explicit mode does not, and the tightening ``fchmod``
    covers a pre-existing permissive file. Fail closed: if 0600 cannot be
    established, the descriptor is closed and the error propagates - an
    artifact that cannot be made private is not written at all.

    The descriptor is validated before the ``fchmod`` (issue #332):
    ``O_NOFOLLOW`` refuses a symlink (ELOOP), ``O_NONBLOCK`` refuses a FIFO
    with no reader before the open can hang, and ``fstat`` refuses anything
    not regular. Both callers get the same guard from this one open.

    ``mode`` is the text mode handed to ``os.fdopen``; only ``"w"`` (truncate)
    and ``"a"`` (append) are supported, so the mode and the flags cannot
    disagree. Any other mode - including binary modes - is rejected before
    the file is touched.
    """
    if mode not in ("w", "a"):
        raise ValueError(f"open_private_file supports only 'w' or 'a', not {mode!r}")
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if mode == "a" else os.O_TRUNC)
    fd = os.open(os.fspath(path), flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "private file is not a regular file", os.fspath(path))
        os.fchmod(fd, 0o600)
    except OSError:
        os.close(fd)
        raise
    # os.fdopen is typed IO[Any]; the text mode chosen above makes it text.
    return cast(TextIO, os.fdopen(fd, mode, encoding="utf-8"))
