"""The one fail-closed private-file open (issue #804).

SPDX-License-Identifier: MIT

The call log, the log download, and the E2E harness all hold account data, so
they open files through this module: a descriptor is created ``0600`` and
validated before anything is written or truncated. It depends on the standard
library only, so the call-log file contract stays importable without a server.
"""

import errno
import os
import stat
from collections.abc import Callable
from typing import BinaryIO, Literal, TextIO, cast, overload


def _private_opener(truncate: bool) -> Callable[[str, int], int]:
    """An ``open(..., opener=...)`` callback owning the descriptor until it returns.

    ``open`` computes the base flags from the mode; stripping ``O_TRUNC`` keeps
    truncation deferred until after the regular-file check and ``fchmod(0600)``.
    If setup raises before returning, the callback closes the descriptor itself.
    Once returned, ``open`` owns the descriptor: a later stream-construction
    failure closes it inside ``io.open``, so cleanup never closes it twice.
    """

    def open_checked(_file: str, open_flags: int) -> int:
        fd = os.open(_file, (open_flags & ~os.O_TRUNC) | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "private file is not a regular file", _file)
            if open_flags & (os.O_WRONLY | os.O_RDWR):
                os.fchmod(fd, 0o600)
                if truncate:
                    os.ftruncate(fd, 0)
        except BaseException:
            os.close(fd)
            raise
        return fd

    return open_checked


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

    ``mode`` selects the text modes ``"w"``/``"a"`` or binary modes
    ``"wb"``/``"ab"``; any other mode is rejected before the path is touched,
    so the mode and the flags cannot disagree. Truncation is deferred until
    after validation: if 0600 cannot be established, an existing file keeps
    its contents rather than being destroyed on the way out. The path is
    normalized with ``os.fspath`` so a caller-supplied descriptor is refused
    rather than wrapped without the guard. Any ``BaseException`` during setup
    or stream construction closes the descriptor exactly once.
    """
    if mode not in ("w", "a", "wb", "ab"):
        raise ValueError(f"open_private_file supports only 'w', 'a', 'wb', or 'ab', not {mode!r}")
    truncate = mode in ("w", "wb")
    if mode in ("wb", "ab"):
        return cast(BinaryIO, open(os.fspath(path), mode, opener=_private_opener(truncate=truncate)))
    return cast(TextIO, open(os.fspath(path), mode, encoding="utf-8", opener=_private_opener(truncate=truncate)))


def open_private_reader(path: str | os.PathLike[str], errors: str = "strict") -> TextIO:
    """Open ``path`` read-only as UTF-8 text after the shared regular-file guard."""
    return open(os.fspath(path), "r", encoding="utf-8", errors=errors, opener=_private_opener(truncate=False))


def open_private_binary(path: str | os.PathLike[str]) -> BinaryIO:
    """Create ``path`` exclusively, 0600, and open it for binary writing.

    ``"xb"`` requests ``O_CREAT | O_EXCL``: a pre-existing file or symlink is
    refused instead of truncated or followed, which the fresh ``0o700``
    download directory makes safe. The shared regular-file guard and
    ``fchmod(0600)`` run inside the opener before ownership transfers to
    ``open``, so any setup or stream-construction failure closes the
    descriptor exactly once.
    """
    return open(os.fspath(path), "xb", opener=_private_opener(truncate=False))
