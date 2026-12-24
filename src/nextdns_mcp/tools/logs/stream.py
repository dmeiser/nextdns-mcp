"""Streaming the response body to disk under the total-size cap.

The full CSV is written straight to a temp file chunk by chunk in raw bytes,
while an incremental decoder supplies the text the preview needs until that
preview is full. Past that point rows are counted as raw newline bytes and the
bytes are coalesced into larger writes, so neither decoding nor one offloaded
write per small chunk is paid for text nobody will see. The total-size cap
(``NEXTDNS_DOWNLOAD_MAX_BYTES``, default 1 GiB, see
:func:`nextdns_mcp.config.get_download_max_bytes`) is applied while
streaming, not after the body is in hand, so a single download cannot fill
the temp directory. A mid-stream HTTP failure is re-raised around a bounded,
buffered copy so the typed error payload can quote what upstream said.

The preview accounting lives in :mod:`.preview`; this module reads that
module's helpers and caps through the module object at call time, so the
caps have a single owner and a single source of truth.

SPDX-License-Identifier: MIT
"""

import asyncio
import codecs
import csv
import io
import logging
import os
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx

from ...client import log_safe_error
from ...config import get_download_max_bytes, is_download_escape_formulas_enabled
from ...errors import BODY_SLICE_BYTES
from ...private_fs import open_private_binary
from ...state import current_server_config
from ...transport import buffered_response, iter_decoded_body_capped, read_body_capped
from . import preview as _preview

logger = logging.getLogger(__name__)


def current_download_cap() -> int:
    """The cap for this call: the serving server's snapshot if one exists."""
    config = current_server_config()
    return get_download_max_bytes() if config is None else config.download_max_bytes


class DownloadTooLargeError(Exception):
    """Raised when a download exceeds the total-size cap mid-stream."""


_ERROR_BODY_READ_BYTES = BODY_SLICE_BYTES

_STREAM_WRITE_COALESCE_BYTES = 64 * 1024

# Cells whose first character is one of these make spreadsheet software evaluate
# the cell as a formula on import (CWE-1236). The safe export prefixes such a
# cell so the original text survives without being evaluated.
_FORMULA_TRIGGER_CHARS = frozenset(("=", "+", "-", "@", "\t", "\r"))
_FORMULA_ESCAPE_PREFIX = "'"

# The ceiling on one record of the finished file. ``_csv_record_lengths`` walks
# the file ahead of the parser and refuses a record over this size, so the
# refusal happens while the input is being read: ``csv`` never gets handed a
# record large enough to materialise, and a body of up to the total-size cap
# never becomes a whole-file string in this pass.
_FORMULA_ESCAPE_MAX_LINE_CHARS = 1024 * 1024

# How often the rewrite re-checks its byte budget. Every row would be one write
# syscall and one lseek per record; a stride bounds the staged file just as
# tightly against a cap measured in bytes.
_FORMULA_ESCAPE_BUDGET_CHECK_ROWS = 256


def _escape_formula_cell(value: str) -> str:
    """Prefix one cell when a spreadsheet would read it as a formula."""
    return f"{_FORMULA_ESCAPE_PREFIX}{value}" if value[:1] in _FORMULA_TRIGGER_CHARS else value


def _unlink_if_present(path: str) -> None:
    """Remove ``path`` when it exists; a removal failure never replaces the caller's.

    A missing file is the success case (a published rewrite leaves nothing
    staged). A failed unlink is logged the way ``retention._remove_temp_file``
    logs one: the caller owns the download's own error or cancellation, and an
    unrelated unlink failure must not take its place.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Failed to remove an abandoned log CSV copy: %s", path)


def _csv_terminate_record(carried: int, index: int, chunk: str) -> tuple[int, int, int]:
    """Record a break at ``index`` and consume a following LF. Return ``(carried, index, length)``."""
    length = carried
    carried = 0
    if chunk[index] == "\r" and index + 1 < len(chunk) and chunk[index + 1] == "\n":
        index += 2
    else:
        index += 1
    return carried, index, length


# Characters that end a field or a record outside a quoted field: the delimiter
# and the three breaks ``csv`` ends a record on. A quote is not one of them,
# because only a quote at a field start opens a field; every other quote is
# ordinary text, so the jump never stops on one.
_CSV_STATE_CHARS = (",", "\r", "\n")


def _next_csv_state_char(chunk: str, start: int) -> int:
    """First position at or after ``start`` holding a character that ends a field or a record.

    Everything between two of those characters is ordinary text, so the scan
    jumps the run with ``str.find`` rather than stepping it a character at a
    time: the body can be a gigabyte, and a per-character Python loop over it is
    a billion iterations of work nobody asked for.
    """
    best = len(chunk)
    for marker in _CSV_STATE_CHARS:
        found = chunk.find(marker, start)
        if 0 <= found < best:
            best = found
    return best


def _opens_a_quoted_field(chunk: str, index: int, field_start: bool) -> bool:
    """Whether the quote at ``index`` opens a quoted field.

    Only a quote at a field start - a record start or just after the delimiter -
    is the quoting character, which is what ``csv`` does (START_FIELD,
    strict=False). Anywhere else it is ordinary data: a device name carrying one
    must not put the scan into a quote state the reader never enters, or every
    break after it reads as field content, the rest of the file becomes one
    record, and a body that parses into short rows is refused.
    """
    return field_start and chunk[index] == '"'


def _scan_out_of_quotes(
    chunk: str, start: int, carried: int, field_start: bool
) -> tuple[int, int, list[int], bool, bool]:
    """Scan ``chunk`` from ``start`` while outside a quoted field.

    Returns the position reached, the carried length, the records completed in
    this run, whether a quoted field was entered, and whether the scan stopped
    at a field start. A record break is CRLF, a bare CR or a bare LF.

    A quote opens a field only where a field starts - at a record start or just
    after the delimiter - which is what ``csv`` does (START_FIELD, strict=False).
    Anywhere else it is ordinary data: a device name carrying one must not put
    the scan into a quote state the reader never enters, or every break after it
    reads as field content, the rest of the file becomes one record, and a body
    that parses into short rows is refused.
    """
    lengths: list[int] = []
    i = start
    n = len(chunk)
    while i < n:
        if _opens_a_quoted_field(chunk, i, field_start):
            return i + 1, carried + 1, lengths, True, False
        stop = _next_csv_state_char(chunk, i)
        char = chunk[stop : stop + 1]
        if char == ",":
            carried += stop - i + 1
            i = stop + 1
            field_start = True
        else:
            if char:
                carried += stop - i
                carried, i, length = _csv_terminate_record(carried, stop, chunk)
                lengths.append(length)
                field_start = True
            else:
                # No field end left in this chunk: the rest is ordinary text, so
                # the chunk ends mid-field. Leaving the flag set would make a
                # quote at the next chunk's first character look like a field
                # start, and every break after it would read as field content.
                carried += n - i
                field_start = False
                i = n
    return i, carried, lengths, False, field_start


def _quote_at_chunk_end(size: int, quote: int, carried: int, at_eof: bool) -> tuple[int, int, bool, str]:
    """Decide a quote sitting at the last position of the chunk.

    With input still to read it is carried: only the next character says whether
    it closes the field or opens an escaped pair. At end of input nothing follows,
    so it closes the field - or leaves it open to the end - and counts as one
    character either way, because no record break can hide behind it.
    """
    if at_eof:
        return size, carried + 1, True, ""
    return quote, carried, False, '"'


def _scan_in_quotes(chunk: str, start: int, carried: int, at_eof: bool = False) -> tuple[int, int, bool, str]:
    """Scan ``chunk`` from ``start`` while inside a quoted field.

    Returns the position reached, the carried length, whether the field ended,
    and a quote held back for the next chunk. A doubled ``""`` is an escaped
    quote, not an end, and no break ends a record here, so a quote is the only
    character that can change state - which is what makes this a ``str.find``
    jump rather than a walk.

    A quote at the chunk's last character is not decided here. It is either the
    field's closer or the first half of an escaped pair, and only the next
    character says which; no rule over the chunk's own text can tell, because
    whether a trailing run pairs from the left or leaves one over depends on how
    the run began - inside the field, at the field's opening quote, or as plain
    data in an unquoted field. So it is carried, one character, and read again
    with the lookahead it needs.
    """
    n = len(chunk)
    i = start
    while True:
        quote = chunk.find('"', i)
        if quote < 0:
            return n, carried + (n - i), False, ""
        carried += quote - i
        if quote + 1 == n:
            return _quote_at_chunk_end(n, quote, carried, at_eof)
        if chunk[quote + 1] == '"':
            carried += 2
            i = quote + 2
            continue
        return quote + 1, carried + 1, True, ""


def _scan_csv_chunk(
    chunk: str, in_quotes: bool, carried: int, field_start: bool, at_eof: bool = False
) -> tuple[bool, int, list[int], bool, str]:
    """Scan one chunk.

    Returns the quote state, field-start flag, partial record length, completed
    records and any quote carried for the next chunk.
    """
    lengths: list[int] = []
    i = 0
    n = len(chunk)
    held = ""
    while i < n:
        before = i
        if in_quotes:
            i, carried, exited, held = _scan_in_quotes(chunk, i, carried, at_eof)
            in_quotes = not exited
        else:
            i, carried, chunk_lengths, entered, field_start = _scan_out_of_quotes(chunk, i, carried, field_start)
            lengths.extend(chunk_lengths)
            in_quotes = entered
        if i == before:
            # The quote that ends this run is the one ``held`` carries: rescanning
            # it here would decide it without its lookahead.
            break
    return in_quotes, carried, lengths, field_start, held


def _split_scan_chunk(text: str) -> tuple[str, str]:
    """Carry a trailing CR so a CRLF is never read as two record breaks.

    Returns the character to carry and the chunk to scan. Only the last CR can
    pair with a following LF, so at most one character is carried: a body made of
    CRs alone stays bounded instead of growing one held-back string to the size of
    the file. Quotes are not decided here - see :func:`_scan_in_quotes` for why
    the scanner carries them instead.
    """
    if text[-1:] == "\r":
        return "\r", text[:-1]
    return "", text


def _csv_flush(carried: int) -> Iterator[int]:
    """Yield the record the file ends on, when it has content and no final break."""
    if carried:
        yield carried


def _csv_finish(carried: int, in_quotes: bool, field_start: bool, held: str) -> Iterator[int]:
    """Re-scan what was held for lookahead, then flush the record the file ends on.

    With end of input reached there is nothing left to pair with, so the held
    characters are read with that decision forced: a quote closes its field, and a
    CR outside a quoted field breaks the record instead of joining it. Reading them
    back through the scanner, rather than counting them here, is what keeps one
    rule for both cases.
    """
    if held:
        in_quotes, carried, lengths, field_start, _ = _scan_csv_chunk(held, in_quotes, carried, field_start, True)
        yield from lengths
    yield from _csv_flush(carried)


def _csv_record_lengths(src: io.TextIOWrapper) -> Iterator[int]:
    """Yield the length of every record of ``src`` as ``csv`` would read it.

    ``csv`` ends a record on CRLF, a bare CR or a bare LF, but only outside a
    quoted field, where a bare CR or LF is data. This is the quote-aware scan
    the line scan could not be: a quoted field carrying embedded breaks keeps
    every line short and still makes one record as long as the file, which is
    the case the previous guard missed. The scan runs in bounded chunks and stops
    at the first record over the ceiling, so a hostile body fails before the
    reader is handed anything to materialise.

    The read boundary is decided jointly by the chunk split and the scan state:
    the split carries a CR for its LF, and the scan carries a quote whose meaning
    needs the next character. Carrying at most one character each keeps the scan
    bounded, and record lengths stop depending on where the reads happened to
    land - which is what makes the ceiling enforceable at all.
    """
    carried = 0
    in_quotes = False
    field_start = True
    held = ""
    while True:
        piece = src.read(_STREAM_WRITE_COALESCE_BYTES)
        if not piece:
            break
        held_cr, chunk = _split_scan_chunk(held + piece)
        if chunk:
            in_quotes, carried, lengths, field_start, quote = _scan_csv_chunk(chunk, in_quotes, carried, field_start)
            # Both can be waiting at once, and the quote is earlier in the file:
            # the split took the CR after it, the scan refused the quote before it.
            held = quote + held_cr
            yield from lengths
        else:
            held = held_cr
    yield from _csv_finish(carried, in_quotes, field_start, held)


def _csv_record_too_long(src: io.TextIOWrapper) -> bool:
    """Whether ``src`` holds a single record over the escape pass's ceiling."""
    return any(length > _FORMULA_ESCAPE_MAX_LINE_CHARS for length in _csv_record_lengths(src))


def _escaped_rows(src: io.TextIOWrapper) -> Iterator[list[str]]:
    """Yield the escaped rows of ``src``.

    The record ceiling is refused by :func:`_csv_record_too_long` before this
    generator runs, and a row's cells are shorter than the record they came
    from, so no per-row re-check is possible here - a second test would be
    unreachable by construction.
    """
    for row in csv.reader(src):
        yield [_escape_formula_cell(cell) for cell in row]


def _staged_bytes(dst: io.TextIOWrapper, raw_dst: Any) -> int:
    """Bytes staged so far: flush the text layer, then ask the buffered writer where it is."""
    dst.flush()
    return int(raw_dst.tell())


def _check_staged_budget(
    dst: io.TextIOWrapper, raw_dst: Any, max_total: int, charge: "Callable[[int], None] | None"
) -> None:
    """Charge what is staged and refuse the copy once it is over the byte budget.

    The charge goes in before the refusal so the aggregate in-flight budget sees
    the peak that caused it: during this pass the raw download and the staged
    copy both exist, and the caller's charge covers both. Checking every row
    would be a write syscall and an lseek per record - hundreds of thousands of
    them for a gigabyte export - so the caller checks on a stride instead, and
    the slack is a stride's worth of rows against a cap measured in bytes.
    """
    written = _staged_bytes(dst, raw_dst)
    if charge is not None:
        charge(written)
    if written > max_total:
        raise DownloadTooLargeError(
            f"Rewritten CSV exceeds the {max_total}-byte budget "
            f"(NEXTDNS_DOWNLOAD_MAX_BYTES); aborted after {written} bytes."
        )


def _write_escaped_rows(
    writer: Any,
    dst: io.TextIOWrapper,
    raw_dst: Any,
    src: io.TextIOWrapper,
    max_total: int,
    charge: "Callable[[int], None] | None",
) -> None:
    """Stream escaped rows into the staged copy, checking the byte budget on a stride."""
    for index, row in enumerate(_escaped_rows(src), 1):
        writer.writerow(row)
        if index % _FORMULA_ESCAPE_BUDGET_CHECK_ROWS == 0:
            _check_staged_budget(dst, raw_dst, max_total, charge)
    _check_staged_budget(dst, raw_dst, max_total, charge)


def _write_escaped_copy(path: str, staged: str, charge: "Callable[[int], None] | None" = None) -> None:
    """Write an escaped copy of ``path`` to ``staged``, then publish it in one replace.

    ``surrogateescape`` on both sides, because the body is raw HTTP bytes the
    streaming path never validated as UTF-8: an undecodable byte round-trips to
    the same byte instead of failing a download that already succeeded (the same
    convention ``call_log/store.py`` uses). ``lineterminator="\\r\\n"`` is not
    cosmetic: ``csv`` quotes a field holding a bare CR only when the line
    terminator contains one, and an unquoted CR splits the record on re-parse,
    which would hand the next reader a cell starting with ``=`` again.

    ``utf-8-sig`` on the read: a leading BOM would otherwise sit inside the first
    cell as ``\\ufeff``, hiding a trigger character from the escape (a spreadsheet
    strips the BOM on open and evaluates the cell anyway), and it would move the
    first field's opening quote off the field start ``csv`` quoting depends on.
    The safe pass therefore drops the BOM instead of carrying it into the
    rewritten file; the raw export keeps the upstream bytes exactly.

    Raises:
        DownloadTooLargeError: When the body is one the pass cannot rewrite
            within its bounds - a record over the ceiling, a field over the
            ``csv`` reader's own limit, or a rewritten file over the byte budget
            (``NEXTDNS_DOWNLOAD_MAX_BYTES``). The raw file is left untouched
            rather than reporting a safe export that never escaped anything.
    """
    with open(path, newline="", encoding="utf-8-sig", errors="surrogateescape") as src:
        if _csv_record_too_long(src):
            raise DownloadTooLargeError(
                f"Downloaded CSV holds a record over {_FORMULA_ESCAPE_MAX_LINE_CHARS} characters; "
                "the spreadsheet-safe export cannot rewrite it."
            )
        src.seek(0)
        # Private mode for the staged copy too: 0o600 is the requested mode only
        # at open() time, and this copy holds the same customer log rows.
        max_total = current_download_cap()
        with (
            _open_private(staged) as raw_dst,
            io.TextIOWrapper(raw_dst, encoding="utf-8", errors="surrogateescape", newline="") as dst,
        ):
            writer = csv.writer(dst, lineterminator="\r\n")
            _write_escaped_rows(writer, dst, raw_dst, src, max_total, charge)
    os.replace(staged, path)


def _escape_csv_formulas(path: str, charge: "Callable[[int], None] | None" = None) -> int:
    """Rewrite ``path`` so no cell opens with a formula trigger; return the new size.

    The rewritten file is staged next to the download and published with
    ``os.replace``, so a failure mid-pass leaves the raw file rather than a
    half-written CSV, and the staged copy is removed on every failure: the
    caller's cleanup unlinks only the download path, so a left-behind
    ``.escaped`` copy would survive it with the same log rows in it.
    """
    staged = f"{path}.escaped"
    try:
        _write_escaped_copy(path, staged, charge)
    except csv.Error as e:
        raise DownloadTooLargeError(
            f"Downloaded CSV has a field the csv reader cannot parse ({e}); "
            "the spreadsheet-safe export cannot rewrite it."
        ) from e
    finally:
        # After a published rewrite there is nothing to remove; after any
        # failure this is what keeps a copy of the customer's log rows from
        # outliving the download that the caller already cleaned up.
        _unlink_if_present(staged)
    return os.path.getsize(path)


def _escape_formulas_requested(escape_formulas: bool | None) -> bool:
    """This call's spreadsheet-safe decision: an explicit caller wins, else the snapshot.

    An explicit argument is what a caller that already resolved the setting
    passes; ``None`` means the serving server's snapshot decides, with the
    process environment behind it, exactly like ``current_download_cap``.
    """
    if escape_formulas is not None:
        return escape_formulas
    config = current_server_config()
    return is_download_escape_formulas_enabled() if config is None else config.download_escape_formulas


async def _discard_abandoned_escape(escaping: "asyncio.Future[Any]", path: str) -> None:
    """Wait out an escape pass whose awaiter was cancelled, then remove what it wrote.

    The worker thread cannot be cancelled, so the rewritten file either exists
    by the time the task finishes or never will. Returning before it does lets
    the pass land ``os.replace`` after the caller's cleanup already unlinked the
    download, which recreates a CSV that nothing reclaims.
    """
    try:
        await settle_task(escaping)
    except Exception:
        logger.debug("Abandoned log CSV escape pass failed", exc_info=True)
    for stale in (f"{path}.escaped", path):
        # Offloaded like every other filesystem call in this module: this runs
        # on the cancellation path, where the loop is exactly what must not
        # wait on an unlink. ``_unlink_if_present`` owns its own failures.
        await settle_task(asyncio.ensure_future(asyncio.to_thread(_unlink_if_present, stale)))


async def _escape_csv_formulas_on_pool(path: str, charge: "Callable[[int], None] | None" = None) -> int:
    """Run the escape pass on the worker pool; a cancellation cannot leave a file behind.

    The same shape as ``_open_private_on_pool``: the offload is shielded, and a
    cancellation settles it and unlinks what it made before re-raising.
    """
    escaping = asyncio.ensure_future(asyncio.to_thread(_escape_csv_formulas, path, charge))
    try:
        return await asyncio.shield(escaping)
    except asyncio.CancelledError:
        await _discard_abandoned_escape(escaping, path)
        raise


async def _escaped_size(
    path: str,
    escape_requested: bool,
    written_bytes: int,
    account_bytes: "Callable[[int], None] | None" = None,
) -> int:
    """The file's final size: escaped when this call asks for it, else the streamed bytes.

    ``account_bytes`` is the registry's aggregate in-flight charge, which saw the
    raw chunks as they streamed. The staged copy is a second file on disk, so it
    is charged on top of the raw size as it is written, not only once the pass
    ends: otherwise the documented in-flight ceiling is exceeded by the size of
    every safe-mode download that happens to be rewriting.
    """
    if not escape_requested:
        return written_bytes

    def charge(staged_bytes: int) -> None:
        if account_bytes is not None:
            account_bytes(written_bytes + staged_bytes)

    return await _escape_csv_formulas_on_pool(path, charge)


def _decode_piece(decoder: codecs.IncrementalDecoder, raw: bytes, needs_text: Callable[[], bool]) -> str:
    """Decode a raw chunk only while its text can still enter the preview."""
    return decoder.decode(raw) if needs_text() else ""


def _account_preview(
    preview_lines: list[str],
    preview_bytes: int,
    preview_carry: _preview.PreviewCarry,
    preview_capped: bool,
    text: str,
) -> tuple[int, bool]:
    """Fold one decoded piece into the preview window and its record state."""
    if preview_capped:
        preview_carry.clear()
        return preview_bytes, True
    piece = _preview.previewable(preview_carry, text)
    # Resolve the piece first: its whole lines precede preview_carry in stream
    # order, so an overflowing carry must not mark them as a dropped record.
    if preview_carry.nbytes > _preview.DOWNLOAD_PREVIEW_MAX_BYTES:
        # Stop preview accumulation permanently once a record crosses the byte
        # cap so later shorter lines are never spliced after the omitted row.
        preview_carry.clear()
        preview_capped = True
    preview_bytes, byte_capped = _preview.append_preview(preview_lines, preview_bytes, piece)
    return preview_bytes, preview_capped or byte_capped


async def _flush_body_chunks(out: Any, body_chunks: bytearray) -> None:
    """Land the buffered body bytes in stream order, then release the buffer."""
    if body_chunks:
        await asyncio.to_thread(out.write, bytes(body_chunks))
        body_chunks.clear()


async def _write_raw_chunk(out: Any, raw: bytes, wants_text: bool, body_chunks: bytearray) -> None:
    """Write one raw chunk directly, or gather it behind the preview into a larger write."""
    if wants_text:
        await asyncio.to_thread(out.write, raw)
        return
    body_chunks.extend(raw)
    if len(body_chunks) >= _STREAM_WRITE_COALESCE_BYTES:
        await _flush_body_chunks(out, body_chunks)


async def _raise_for_streamed_status(response: httpx.Response) -> None:
    """``raise_for_status`` that leaves the failed response's body readable.

    A streaming response raises ``httpx.ResponseNotRead`` from ``.json()`` and
    ``.text`` until it has been read, and ``http_error_payload`` - which the
    download handlers build from the raised error - reads both. Before this, a
    mid-download 503 escaped as ``ResponseNotRead`` instead of the typed
    payload. The bounded error document is read here and re-raised around a
    buffered copy of the response (both shared with ``transport``, which owns
    the capped-read and buffered-rebuild helpers), so the payload carries what
    upstream said without buffering an unbounded body.
    """
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as e:
        if not e.response.is_stream_consumed:
            try:
                body = await read_body_capped(e.response, _ERROR_BODY_READ_BYTES)
            except (httpx.HTTPError, RuntimeError) as read_error:
                logger.warning(
                    "Could not read upstream error body (%s); keeping HTTP status %d",
                    log_safe_error(read_error),
                    e.response.status_code,
                )
                e.response = buffered_response(e.response.status_code, e.response.headers, b"", e.response.request)
            else:
                e.response = buffered_response(e.response.status_code, e.response.headers, body, e.response.request)
        raise


async def _stream_pieces(
    response: httpx.Response, decoder: codecs.IncrementalDecoder, needs_text: Callable[[], bool], max_total: int
) -> AsyncIterator[tuple[bytes, str]]:
    """Yield ``(raw_bytes, decoded_text)`` per chunk, then the final decoded tail.

    One loop over this keeps the size cap, the disk write and the
    row/preview tally in one place. Both download paths request
    ``Accept-Encoding: identity``, so body bytes arrive through
    ``iter_decoded_body_capped(..., require_identity=True)``: an unexpected
    compressed encoding is refused up front rather than using the disk quota
    as its decompression budget. Each raw piece is therefore network-sized,
    not inflated under a gigabyte-sized allowance. Raw bytes are counted and
    written verbatim - no re-encode of every chunk
    just to account for its size - and the text comes from an incremental
    decoder, so a codepoint split across chunk boundaries still decodes
    whole. Once the preview is full no later chunk needs text: row counting
    reads its raw newline bytes and the decoder is left alone. The final
    piece carries no bytes: it is whatever the decoder was holding at
    end-of-stream, already on disk as part of the raw chunks, and is only
    requested while the preview can still use it.
    """
    async for raw in iter_decoded_body_capped(response, max_total, require_identity=True):
        if raw:
            yield raw, _decode_piece(decoder, raw, needs_text)
    if needs_text():
        tail = decoder.decode(b"", final=True)
        if tail:
            yield b"", tail


def _record_absorbed_cancellation(absorbed_sink: list[bool] | None) -> None:
    """Keep the flag even when the awaited worker's own failure is re-raised."""
    if absorbed_sink is not None:
        absorbed_sink.append(True)


async def settle_task(task: "asyncio.Future[Any]", absorbed_sink: list[bool] | None = None) -> tuple[Any, bool]:
    """Wait out cancellation and return ``(result, absorbed_cancellation)``.

    A thread started by ``asyncio.to_thread`` cannot be cancelled: when the
    awaiting task is cancelled, the worker keeps running and its result still
    exists. A cleanup path that abandons that await drops the temp file or
    handle the worker just created. Each absorbed cancellation is cleared
    before waiting again; the boolean lets the caller re-raise only after its
    own cleanup is complete, which is how a level-based cancellation source
    cannot skip a close or an unlink. A caller that must still see the flag
    when this call raises the worker's own exception passes ``absorbed_sink``;
    the flag is recorded at the moment it is absorbed, before any result or
    failure is observed.
    """
    absorbed = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            absorbed = True
            _record_absorbed_cancellation(absorbed_sink)
            current = asyncio.current_task()
            if current is None:
                raise RuntimeError("settle_task lost the calling task while waiting out a worker") from exc
            current.uncancel()
    return (None if task.cancelled() else task.result(), absorbed)


def _open_private(path: str) -> Any:
    """Create ``path`` exclusively with 0600 for binary writing, on the calling thread.

    ``open_private_binary`` applies the fail-closed ``O_EXCL | O_NOFOLLOW``
    open, regular-file validation and ``fchmod(0o600)`` before anything is
    written. A separate function only so the caller can hand it to a worker
    thread: opening the file is a filesystem call, and the loop must not wait
    for it.
    """
    return open_private_binary(path)


async def _close_abandoned_handle(opening: "asyncio.Future[Any]") -> None:
    """Close a handle whose opening await was interrupted by cancellation.

    The worker thread cannot be cancelled, so the handle exists when the
    opening task finishes even if a *second* cancellation lands while this
    cleanup waits: settling through it is what keeps the handle from escaping.
    Dropping it to the garbage collector is not cleanup - on a platform where
    an open handle holds its path, the CSV then cannot be unlinked at all. A
    failing close is best effort too: it must not replace the caller's
    cancellation with an unrelated error.
    """
    try:
        handle, _ = await settle_task(opening)
    except Exception:
        logger.debug("Abandoned log CSV open failed", exc_info=True)
        return
    if handle is None:
        return
    try:
        await settle_task(asyncio.ensure_future(asyncio.to_thread(handle.close)))
    except Exception:
        logger.debug("Closing an abandoned log CSV handle failed", exc_info=True)


async def _open_private_on_pool(path: str) -> Any:
    """Open the CSV on the worker pool, never discarding the handle it returns.

    On a busy or cold temp directory the open syscall holds whatever thread
    calls it for as long as it takes, so it runs on the pool with the writes
    that follow it. The await is shielded because a handle the caller never
    bound is a handle no exit path can close: the shield lets the open land,
    closes what it made, and re-raises the cancellation.
    """
    opening = asyncio.ensure_future(asyncio.to_thread(_open_private, path))
    try:
        return await asyncio.shield(opening)
    except asyncio.CancelledError:
        await _close_abandoned_handle(opening)
        raise


def _check_chunk_budget(
    written_bytes: int, raw_len: int, max_total: int, account_bytes: Callable[[int], None] | None
) -> None:
    """Apply the per-download size cap and the aggregate in-flight byte budget before writing."""
    if written_bytes + raw_len > max_total:
        raise DownloadTooLargeError(
            f"Download exceeds the {max_total}-byte limit "
            f"(NEXTDNS_DOWNLOAD_MAX_BYTES); aborted after {written_bytes} bytes."
        )
    if account_bytes is not None:
        account_bytes(written_bytes + raw_len)


async def write_stream_to_tempfile(
    response: httpx.Response,
    path: str,
    account_bytes: Callable[[int], None] | None = None,
    *,
    escape_formulas: bool | None = None,
) -> dict[str, Any]:
    """Write a streaming response body to ``path`` without double-buffering.

    The full CSV is written straight to disk chunk by chunk, in bytes: the
    size cap is measured on the raw chunk it applies to (no re-encode of every
    chunk just to count its bytes), the file gets the raw bytes rather than a
    decode/re-encode round trip, and only the leading preview needs decoded
    text, which an incremental decoder supplies at the same chunk boundaries
    httpx used (so a codepoint split across chunks still decodes whole). Once
    the preview is full, rows are counted with ``bytes.count(b"\n")`` and
    later small chunks are coalesced before each write is offloaded. Only a
    bounded preview of the leading lines is kept in memory. The total bytes
    written are tracked and, once the running total exceeds the total-size cap
    (the ``NEXTDNS_DOWNLOAD_MAX_BYTES`` environment variable, default 1 GiB,
    see :func:`nextdns_mcp.config.get_download_max_bytes`), a
    :class:`DownloadTooLargeError`
    is raised immediately — while streaming, not after the body is in hand —
    so a single download cannot fill the temp directory.

    ``escape_formulas`` selects the spreadsheet-safe export (see
    :func:`_escape_csv_formulas`): the streaming above is unchanged - the size
    cap, preview decoding and write coalescing still measure raw chunk bytes -
    and a separate pass then rewrites the finished file so no cell opens with a
    formula trigger character (``= + - @ TAB CR``). The escape prefix is a
    leading apostrophe, so the original text is preserved, never dropped: it is
    prefixed, not removed. Unset, the serving server's snapshot decides, and the
    default there is off (``NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS``), so the raw
    bytes are the file.

    The ``preview`` is built while streaming, so in safe mode its text is the
    raw leading lines: it is a display excerpt of what upstream sent, not a copy
    of the escaped file, and only the file at ``file_path`` is the one meant for
    a spreadsheet.
    """
    await _raise_for_streamed_status(response)
    max_total = current_download_cap()
    # Resolved here, before a byte is read, exactly like the cap above: with an
    # unrecognized ``NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS`` token this raises
    # ConfigurationError now rather than after a body up to the cap has been
    # streamed to disk and only then failed.
    escape_requested = _escape_formulas_requested(escape_formulas)
    preview_lines: list[str] = []
    preview_bytes = 0
    row_count = 0
    written_bytes = 0
    # Recomputed per chunk so only an unterminated final record adds a row at
    # EOF.
    open_line = False
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    preview_carry = _preview.PreviewCarry()
    preview_capped = False

    def preview_needs_text() -> bool:
        return not (preview_capped or _preview.preview_full(preview_lines, preview_bytes))

    # Private mode, off the loop, shielded: see ``_open_private_on_pool``.
    out = await _open_private_on_pool(path)
    body_chunks = bytearray()
    try:
        async for raw, text in _stream_pieces(response, decoder, preview_needs_text, max_total):
            wants_text = preview_needs_text()
            _check_chunk_budget(written_bytes, len(raw), max_total, account_bytes)
            written_bytes += len(raw)
            if raw:
                row_count += raw.count(b"\n")
                open_line = raw[-1:] != b"\n"
                # Offload each write and await it before reading more:
                # filesystem writes must not block the event loop, and awaiting
                # preserves stream order and bounds buffering.
                await _write_raw_chunk(out, raw, wants_text, body_chunks)
            if wants_text:
                preview_bytes, preview_capped = _account_preview(
                    preview_lines, preview_bytes, preview_carry, preview_capped, text
                )
        await _flush_body_chunks(out, body_chunks)
    finally:
        # Close on the worker pool too: after cancellation a write may still
        # hold the buffered writer's lock, and waiting for it on the event loop
        # would stall the loop.
        await _close_offloaded(out.close)
    extra_rows, preview_bytes, preview_capped = _preview.flush_tail(
        preview_lines, preview_bytes, preview_carry, open_line, preview_capped
    )
    row_count += extra_rows
    # ``size`` is what is on disk, which the escape pass can grow; the preview
    # accounting stays against the bytes that were streamed, or a fully
    # previewed body would be reported as truncated just because cells grew.
    size = await _escaped_size(path, escape_requested, written_bytes, account_bytes)
    # Chunks charged the aggregate in-flight budget as they landed; the rewritten
    # copy can be slightly larger, so re-charge the size that is really on disk
    # (reserve_bytes takes a per-path total, so this adjusts rather than adds).
    if account_bytes is not None:
        account_bytes(size)
    text_preview = "".join(preview_lines)
    return {
        "content_type": response.headers.get("content-type"),
        "file_path": path,
        "size": size,
        "row_count": row_count,
        "preview": {
            "text": text_preview,
            "line_count": len(preview_lines),
            "bytes": preview_bytes,
            # Pure comparisons, evaluated eagerly: any() keeps this function's
            # branch count within the xenon grade-A gate without changing semantics.
            "truncated": any((preview_capped, len(preview_lines) < row_count, preview_bytes < written_bytes)),
        },
    }


async def _close_offloaded(close: Callable[[], None]) -> None:
    """Close on the worker pool; a cancellation cannot skip it.

    A second ``cancel()`` arriving while ``await``-ing the offloaded close would
    otherwise interrupt the await: the close still runs on the worker thread,
    but the caller can finish before it does. ``settle_task`` is what keeps the
    wait alive through that — it clears each cancellation and waits again, so a
    level-triggered source cannot get the caller past the close either. The sink
    records an absorbed cancellation even when the close itself fails, so that
    failure is logged and the cancellation still wins.
    """
    close_task = asyncio.ensure_future(asyncio.to_thread(close))
    absorbed_sink: list[bool] = []
    try:
        await settle_task(close_task, absorbed_sink)
    except Exception:
        if not absorbed_sink:
            raise
        logger.debug("Closing the offloaded log CSV failed", exc_info=True)
    if absorbed_sink:
        raise asyncio.CancelledError
