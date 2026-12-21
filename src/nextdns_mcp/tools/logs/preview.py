"""Bounded preview accounting: pure text-line and byte bookkeeping, no I/O.

The download's caller receives only a bounded preview of the leading lines so
a CSV export cannot blow up the LLM context. Everything here is a pure
function over strings and integers: no ``httpx``, no ``os``, no file or
network access, so the caps can be reasoned about (and tested) without a
stream. The caps are module globals read at call time, so tests rebind them
on THIS module to exercise the boundaries.

SPDX-License-Identifier: MIT
"""

DOWNLOAD_PREVIEW_MAX_LINES = 20
DOWNLOAD_PREVIEW_MAX_BYTES = 256 * 1024


def _preview_full(preview: list[str], preview_bytes: int) -> bool:
    return len(preview) >= DOWNLOAD_PREVIEW_MAX_LINES or preview_bytes >= DOWNLOAD_PREVIEW_MAX_BYTES


def _append_preview(preview: list[str], preview_bytes: int, text: str) -> tuple[int, bool]:
    """Add this chunk's leading lines to the preview, within the line and byte caps.

    Returns ``(new_preview_bytes, byte_capped)``. A preview that already hit
    either cap returns before the chunk is split into lines at all: past 20
    lines or 256 KB there is nothing any later chunk can add, and ``splitlines()``
    on every remaining chunk of a 1 GiB CSV is work that buys nothing. Once a
    line would cross the byte cap, ``byte_capped`` is ``True`` so callers stop
    preview accumulation permanently instead of splicing later shorter lines
    after the omitted row.
    """
    if _preview_full(preview, preview_bytes):
        return preview_bytes, False
    for line in text.splitlines(keepends=True):
        if _preview_full(preview, preview_bytes):
            return preview_bytes, False
        line_bytes = len(line.encode("utf-8"))
        if preview_bytes + line_bytes > DOWNLOAD_PREVIEW_MAX_BYTES:
            return preview_bytes, True
        preview.append(line)
        preview_bytes += line_bytes
    return preview_bytes, False


class PreviewCarry:
    """Unterminated record tail buffered as fragments with a running UTF-8 byte count.

    Concatenating ``carry + text`` on every chunk copies the whole growing
    record each time (quadratic work for a long unterminated CSV line). Keeping
    fragments in a list defers the join to the moment a newline (or EOF)
    completes the record, and counting UTF-8 bytes rather than characters keeps
    the carry bounded by the same byte cap as the preview itself.
    """

    def __init__(self) -> None:
        self._fragments: list[str] = []
        self._nbytes = 0

    @property
    def nbytes(self) -> int:
        """Total UTF-8 bytes buffered so far."""
        return self._nbytes

    def add(self, fragment: str) -> None:
        """Buffer one unterminated tail fragment and its UTF-8 byte length."""
        if fragment:
            self._fragments.append(fragment)
            self._nbytes += len(fragment.encode("utf-8"))

    def join(self) -> str:
        """Join and reset the buffered fragments once the record terminates."""
        if not self._fragments:
            return ""
        text = "".join(self._fragments)
        self.clear()
        return text

    def clear(self) -> None:
        """Drop the buffered fragments, e.g. once the record exceeds the byte cap."""
        self._fragments.clear()
        self._nbytes = 0


def _previewable(carry: PreviewCarry, text: str) -> str:
    """Fold one chunk into ``carry`` and return the whole lines it completes.

    A chunk boundary is not a record boundary: only whole lines reach the
    preview, and the unterminated tail rides over to the next chunk, so a CSV
    record is never previewed as two fragments (or dropped and counted).
    """
    cut = text.rfind("\n")
    if cut == -1:
        carry.add(text)
        return ""
    whole = carry.join() + text[: cut + 1]
    carry.add(text[cut + 1 :])
    return whole


def _skip_dropped_record_tail(piece: str, dropping: bool) -> tuple[str, bool]:
    """Cut the leading fragment of a record already dropped from the preview.

    ``piece`` is whole lines, so a non-empty piece always ends with a newline:
    its first line is the dropped record's tail (or several lines of it), and
    only what follows the first newline is a record of its own and previewable.
    Without this, a record longer than the preview cap would re-surface in the
    preview as a fresh record every time its tail crossed a chunk boundary.
    """
    if not dropping or not piece:
        return piece, dropping
    return piece[piece.find("\n") + 1 :], False


def _flush_tail(
    preview: list[str], preview_bytes: int, carry: PreviewCarry, open_line: bool, dropping_record: bool
) -> tuple[int, int, bool]:
    """The stream's final unterminated record: extra rows, preview size, and capped flag.

    ``dropping_record`` means an earlier line or the record still being read
    was already dropped from the preview for crossing the byte cap; its
    leftover tail at EOF belongs to that omitted range, so previewing it would
    splice or resurrect omitted data. The row itself still counts - it exists
    in the file whether or not the preview shows it.
    """
    byte_capped = False
    if carry.nbytes and not dropping_record:
        preview_bytes, byte_capped = _append_preview(preview, preview_bytes, carry.join())
    return (1 if open_line else 0), preview_bytes, dropping_record or byte_capped
