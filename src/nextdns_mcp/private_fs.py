"""The one fail-closed private-file open (issue #804).

SPDX-License-Identifier: MIT

The call log and the E2E harness both hold account data, so both write through
this function: a descriptor is created ``0600`` and validated before anything
is written or truncated. It depends on the standard library only, so the
call-log file contract stays importable without a server.
"""

import errno
import os
import stat
from typing import BinaryIO, Literal, TextIO, cast, overload


def _private_fd(path: str | os.PathLike[str], append: bool, truncate: bool) -> int:
    """A validated, 0600 write descriptor; close and re-raise if setup fails."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else 0)
    fd = os.open(os.fspath(path), flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "private file is not a regular file", os.fspath(path))
        os.fchmod(fd, 0o600)
        if truncate:
            os.ftruncate(fd, 0)
    except OSError:
        os.close(fd)
        raise
    return fd


@overload
def open_private_file(path: str | os.PathLike[str], mode: Literal["w", "a"] = "w") -> TextIO: ...


@overload
def open_private_file(path: str | os.PathLike[str], mode: Literal["wb", "ab"]) -> BinaryIO: ...


def open_private_file(path: str | os.PathLike[str], mode: Literal["w", "a", "wb", "ab"] = "w") -> TextIO | BinaryIO:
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

    ``mode`` is the mode handed to ``os.fdopen``. Text modes ``"w"``/``"a"``
    and binary modes ``"wb"``/``"ab"`` are supported; the chosen flags must
    agree with the mode, so any other mode is rejected before the path is
    touched. Truncation is deferred until after validation: if 0600 cannot be
    established, an existing file keeps its contents rather than being
    destroyed on the way out.
    """
    if mode not in ("w", "a", "wb", "ab"):
        raise ValueError(f"open_private_file supports only 'w', 'a', 'wb', or 'ab', not {mode!r}")
    append = mode in ("a", "ab")
    truncate = mode in ("w", "wb")
    fd = _private_fd(path, append=append, truncate=truncate)
    if mode in ("wb", "ab"):
        return cast(BinaryIO, os.fdopen(fd, mode))
    return cast(TextIO, os.fdopen(fd, mode, encoding="utf-8"))
