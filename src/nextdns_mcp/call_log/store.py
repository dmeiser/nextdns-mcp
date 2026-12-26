"""Where the call log lives and how one row reaches or leaves it.

SPDX-License-Identifier: MIT

Owns the log file: the configured path, the append that writes one JSON
object per line, and the shared reader verifying against the log. The rows
carry account data, so the file is created ``0600`` and refuses to append
when it cannot guarantee that mode.
"""

import json
import logging
import os
import threading
from collections.abc import Mapping
from typing import Any, TextIO

from ..config import process_environ
from ..private_fs import open_private_file, open_private_reader

logger = logging.getLogger(__name__)

CALL_LOG_ENV = "NEXTDNS_CALL_LOG"

_write_lock = threading.Lock()


def call_log_path(environ: Mapping[str, str] | None = None) -> str:
    """The log path in ``environ`` (the process environment by default), or "" when call logging is off."""
    env = process_environ() if environ is None else environ
    return env.get(CALL_LOG_ENV, "").strip()


def _parse_log_line(line: str) -> Any:
    """The JSON object on one log line, or None when the line is blank or malformed."""
    line = line.strip()
    if not line:
        return None
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return None


def read_call_log_rows(path: str, offset: int = 0) -> list[dict[str, Any]]:
    """The dict rows of a call-log file from ``offset`` on, skipping bad lines.

    The shared reader for anything verifying against the log (the server's own
    ``get_call_log`` and any harness reading it back): one place decides what a
    row is - a JSON object on its own line - so a malformed, non-UTF-8 or
    partial trailing line is skipped identically everywhere. ``offset`` supports
    reading only what a run appended after capturing the file's previous end.
    The open delegates to ``private_fs.open_private_reader`` for the shared
    symlink, FIFO and regular-file guard.
    """
    rows: list[dict[str, Any]] = []
    # surrogateescape keeps universal newlines (\r, \r\n, \n) and byte offsets;
    # a line holding escaped bytes fails strict re-encoding and is skipped.
    with open_private_reader(path, errors="surrogateescape") as fh:
        fh.seek(offset)
        for line in fh:
            try:
                line.encode("utf-8")
            except UnicodeEncodeError:
                continue
            row = _parse_log_line(line)
            if isinstance(row, dict):
                rows.append(row)
    return rows


def get_call_log(path: str | None = None) -> list[dict[str, Any]]:
    """Read back the recorded calls (empty when unset, absent or malformed)."""
    target = call_log_path() if path is None else path
    if not target or not os.path.exists(target):
        return []
    try:
        return read_call_log_rows(target)
    except OSError as exc:
        logger.warning("call log read failed: %s", exc)
        return []


def append_row(path: str, row: dict[str, Any]) -> None:
    """Write one row to the log. Runs on a worker thread (``_record`` offloads here)."""
    line = json.dumps(row, sort_keys=True) + "\n"
    try:
        with _write_lock, _open_log_file(path) as fh:
            fh.write(line)
    except OSError as exc:
        logger.warning("call log write failed: %s", exc)


class CallLogWriter:
    """Owns one persistent ``0600`` ``O_APPEND | O_CREAT`` handle for a middleware's lifetime."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._fh: TextIO | None = None

    def write_row(self, row: dict[str, Any]) -> None:
        """Append one JSONL row using the persistent handle, reopening only when closed."""
        line = json.dumps(row, sort_keys=True) + "\n"
        try:
            with self._lock:
                if self._fh is None or self._fh.closed:
                    self._fh = _open_log_file(self._path)
                try:
                    self._fh.write(line)
                    self._fh.flush()
                except OSError:
                    self._close_locked()
                    raise
        except OSError as exc:
            logger.warning("call log write failed: %s", exc)

    def _close_locked(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is not None and not fh.closed:
            fh.close()

    def close(self) -> None:
        """Serialized by the write lock, so a close racing an in-flight write
        cannot half-close the handle out from under it."""
        with self._lock:
            self._close_locked()


def _open_log_file(path: str) -> Any:
    """Open the log for append, creating it ``0600`` and refusing less.

    The rows carry profile ids, entry names and bounded result content -
    account data - so the file must not be group- or world-readable from the
    moment it exists. The fail-closed open itself is the shared
    ``private_fs.open_private_file`` - including the symlink/FIFO and
    regular-file guard - ; this name stays because tests patch it here.
    A failure to enforce the mode propagates to
    ``append_row``'s except path, which drops the row and warns - the
    correct cost for a log that cannot be made private.
    """
    return open_private_file(path, "a")
