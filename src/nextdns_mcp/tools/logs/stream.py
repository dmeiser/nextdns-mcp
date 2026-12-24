"""Streaming the response body to disk under the total-size cap.

The response is streamed through a single pass into one ``0600`` temporary file.
An incremental UTF-8 decoder supplies text for the bounded preview until the
preview fills, while a byte-level RFC-4180 CSV state machine computes the exact
logical ``row_count`` across arbitrary chunk boundaries (including embedded
CRLF/LF/CR inside quoted fields and doubled ``""`` quotes). When formula
escaping is enabled, formula-leading CSV cells are escaped inline before
writing directly to that single file; no ``.escaped`` staging copy is created.

The preview accounting lives in :mod:`.preview`; this module reads that
module's helpers and caps through the module object at call time, so the
caps have a single owner and a single source of truth.

SPDX-License-Identifier: MIT
"""

import asyncio
import codecs
import logging
import re
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

from ...clients import log_safe_error
from ...config import get_download_max_bytes, is_download_escape_formulas_enabled
from ...errors import BODY_SLICE_BYTES
from ...private_fs import open_private_binary
from ...resources import current_server_config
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
_FORMULA_TRIGGER_BYTES = frozenset(b"=+-@\t\r")
_FORMULA_ESCAPE_PREFIX = "'"
_FORMULA_ESCAPE_PREFIX_BYTES = b"'"

# Per-record and per-field ceilings enforced inline during the safe export so a
# pathological unclosed quote or huge line fails fast without buffering the file
# or handing an oversized field to downstream ``csv.reader`` callers.
_FORMULA_ESCAPE_MAX_LINE_CHARS = 1024 * 1024
_FORMULA_ESCAPE_MAX_FIELD_BYTES = 131_072

_UTF8_BOM = b"\xef\xbb\xbf"
_CRLF = b"\r\n"
_QUOTE = ord('"')
_COMMA = ord(",")
_CR = ord("\r")
_LF = ord("\n")
_FAST_TRIGGER_RE = re.compile(rb"^[=+\-@\t]|,[=+\-@\t]")
_FAST_ESCAPE_RE = re.compile(rb"(^|,)([=+\-@\t])")
_FAST_ESCAPE_REPL = rb"\1'\2"
_OUT_OF_QUOTE_RE = re.compile(rb"[,\r\n]")
_LINE_BREAK_RE = re.compile(rb"[\r\n]")


def _escape_formula_cell(value: str) -> str:
    """Prefix one cell when a spreadsheet would read it as a formula."""
    return f"{_FORMULA_ESCAPE_PREFIX}{value}" if value[:1] in _FORMULA_TRIGGER_CHARS else value


def _next_out_of_quote_byte(data: bytes, start: int) -> int:
    """Return the first index at or after ``start`` holding ``,``, ``\\r``, or ``\\n``."""
    match = _OUT_OF_QUOTE_RE.search(data, start)
    return match.start() if match is not None else len(data)


class _CsvStreamProcessor:
    """Single-pass RFC-4180 CSV row counter and optional inline formula escaper.

    Operates directly on raw bytes because every CSV syntax byte (``,``, ``"``,
    ``\\r``, ``\\n``), formula trigger (``= + - @ TAB CR``), and escape prefix
    is ASCII (< 0x80) and cannot appear inside a multi-byte UTF-8 sequence or an
    undecodable byte. State carries at most a 3-byte BOM prefix and scalar flags
    across chunk boundaries.
    """

    def __init__(self, *, escape_formulas: bool) -> None:
        self.escape_formulas = escape_formulas
        self.row_count = 0
        self._in_quotes = False
        self._field_start = True
        self._field_has_content = False
        self._check_trigger = False
        self._pending_quote = False
        self._pending_cr = False
        self._has_data = False
        self._bom_pending = escape_formulas
        self._bom_buf = bytearray()
        self._record_bytes = 0
        self._field_bytes = 0

    def _strip_bom(self, raw: bytes) -> bytes:
        """Drop one leading UTF-8 BOM even when split across initial chunks."""
        if not self._bom_pending:
            return raw
        need = len(_UTF8_BOM) - len(self._bom_buf)
        take = raw[:need]
        rest = raw[need:]
        self._bom_buf.extend(take)
        prefix = bytes(self._bom_buf)
        if _UTF8_BOM.startswith(prefix):
            if len(prefix) == len(_UTF8_BOM):
                self._bom_pending = False
                self._bom_buf.clear()
            return rest
        self._bom_pending = False
        self._bom_buf.clear()
        return prefix + rest

    def _charge_record(self, added: int) -> None:
        if not self.escape_formulas:
            return
        self._record_bytes += added
        if self._record_bytes > _FORMULA_ESCAPE_MAX_LINE_CHARS:
            raise DownloadTooLargeError(
                f"Downloaded CSV holds a record over {_FORMULA_ESCAPE_MAX_LINE_CHARS} characters; "
                "the spreadsheet-safe export cannot rewrite it."
            )

    def _charge_field(self, added: int) -> None:
        if self.escape_formulas:
            self._field_bytes += added

    def _finish_field(self) -> None:
        if not self.escape_formulas:
            return
        if self._field_bytes > _FORMULA_ESCAPE_MAX_FIELD_BYTES:
            raise DownloadTooLargeError(
                "Downloaded CSV has a field the csv reader cannot parse "
                f"(field larger than field limit ({_FORMULA_ESCAPE_MAX_FIELD_BYTES})); "
                "the spreadsheet-safe export cannot rewrite it."
            )
        self._field_bytes = 0

    def _finish_record(self, out: bytearray | None, is_cr: bool) -> None:
        if out is not None:
            out.extend(_CRLF)
        self._finish_field()
        self._record_bytes = 0
        self.row_count += 1
        self._has_data = False
        self._field_start = True
        self._pending_cr = is_cr

    def _resolve_pending_quote(self, byte: int, out: bytearray | None) -> bool:
        """Consume a byte following a trailing quote inside a quoted field."""
        self._pending_quote = False
        if byte == _QUOTE:
            if out is not None:
                out.append(_QUOTE)
            self._charge_record(1)
            self._charge_field(1)
            self._field_has_content = True
            return True
        self._in_quotes = False
        self._field_start = not self._field_has_content
        return False

    def _emit_trigger_checked_byte(self, byte: int, out: bytearray | None) -> None:
        if out is not None:
            if byte in _FORMULA_TRIGGER_BYTES:
                out.extend(_FORMULA_ESCAPE_PREFIX_BYTES)
            out.append(byte)
        self._charge_record(1)
        self._charge_field(1)
        self._field_has_content = True

    def _consume_quote_in_quotes(self, data: bytes, quote: int, out: bytearray | None) -> int:
        if quote + 1 == len(data):
            if out is not None:
                out.append(_QUOTE)
            self._charge_record(1)
            self._pending_quote = True
            return len(data)
        if data[quote + 1] == _QUOTE:
            if out is not None:
                out.extend(b'""')
            self._charge_record(2)
            self._charge_field(1)
            self._field_has_content = True
            return quote + 2
        if out is not None:
            out.append(_QUOTE)
        self._charge_record(1)
        self._in_quotes = False
        self._field_start = not self._field_has_content
        return quote + 1

    def _scan_in_quotes(self, data: bytes, i: int, out: bytearray | None) -> int:
        if self._check_trigger:
            self._check_trigger = False
            if data[i] != _QUOTE:
                self._emit_trigger_checked_byte(data[i], out)
                return i + 1
        quote = data.find(b'"', i)
        if quote < 0:
            seg = data[i:]
            if out is not None:
                out.extend(seg)
            self._charge_record(len(seg))
            self._charge_field(len(seg))
            self._field_has_content = True
            return len(data)
        if quote > i:
            if out is not None:
                out.extend(data[i:quote])
            self._charge_record(quote - i)
            self._charge_field(quote - i)
            self._field_has_content = True
        return self._consume_quote_in_quotes(data, quote, out)

    def _try_fast_crlf_line(self, data: bytes, i: int, out: bytearray) -> int | None:
        """Fast-path a complete CRLF-terminated line containing no quotes or bare CR."""
        match = _LINE_BREAK_RE.search(data, i)
        if match is None:
            return None
        cr = match.start()
        if data[cr] != _CR or cr + 1 >= len(data) or data[cr + 1] != _LF:
            return None
        line = data[i:cr]
        if b'"' in line:
            return None
        self._charge_record(len(line))
        if len(line) > _FORMULA_ESCAPE_MAX_FIELD_BYTES:
            for field in line.split(b","):
                self._field_bytes = len(field)
                self._finish_field()
        if line and _FAST_TRIGGER_RE.search(line):
            line = _FAST_ESCAPE_RE.sub(_FAST_ESCAPE_REPL, line)
        out.extend(line)
        self._finish_record(out, is_cr=False)
        return cr + 2

    def _scan_field_start(self, data: bytes, i: int, out: bytearray | None) -> int | None:
        byte = data[i]
        if byte == _QUOTE:
            self._in_quotes = True
            self._field_start = False
            self._field_has_content = False
            self._check_trigger = True
            self._has_data = True
            self._field_bytes = 0
            self._charge_record(1)
            if out is not None:
                out.append(_QUOTE)
            return i + 1
        if byte == _COMMA:
            if out is not None:
                out.append(_COMMA)
            self._has_data = True
            self._charge_record(1)
            self._finish_field()
            return i + 1
        if byte in (_CR, _LF):
            self._finish_record(out, is_cr=byte == _CR)
            return i + 1
        if out is not None and byte in _FORMULA_TRIGGER_BYTES:
            out.extend(_FORMULA_ESCAPE_PREFIX_BYTES)
        self._field_start = False
        self._has_data = True
        return None

    def _scan_out_of_quotes(self, data: bytes, i: int, out: bytearray | None) -> int:
        n = len(data)
        if self._field_start:
            if out is not None:
                advanced = self._try_fast_crlf_line(data, i, out)
                if advanced is not None:
                    return advanced
            started = self._scan_field_start(data, i, out)
            if started is not None:
                return started
        stop = _next_out_of_quote_byte(data, i)
        if stop > i:
            seg = data[i:stop]
            if out is not None:
                out.extend(seg)
            self._charge_record(stop - i)
            self._charge_field(stop - i)
        if stop == n:
            return n
        byte = data[stop]
        if byte == _COMMA:
            if out is not None:
                out.append(_COMMA)
            self._field_start = True
            self._charge_record(1)
            self._finish_field()
            return stop + 1
        self._finish_record(out, is_cr=byte == _CR)
        return stop + 1

    def _count_quotefree_raw(self, data: bytes) -> None:
        """Count logical records for a quote-free raw chunk in C."""
        self.row_count += data.count(b"\r") + data.count(b"\n") - data.count(b"\r\n")
        last = data[-1]
        self._pending_cr = last == _CR
        self._has_data = last not in (_CR, _LF)
        self._field_start = last in (_COMMA, _CR, _LF)

    def _process_bytes(self, data: bytes) -> bytes:
        out = bytearray() if self.escape_formulas else None
        i = 0
        n = len(data)
        while i < n:
            if self._pending_cr:
                self._pending_cr = False
                if data[i] == _LF:
                    i += 1
                    continue
            if self._pending_quote and self._resolve_pending_quote(data[i], out):
                i += 1
                continue
            i = self._scan_in_quotes(data, i, out) if self._in_quotes else self._scan_out_of_quotes(data, i, out)
        return bytes(out) if out is not None else b""

    def feed(self, raw: bytes) -> bytes:
        """Consume one raw chunk and return escaped bytes when escaping is enabled."""
        data = self._strip_bom(raw)
        if not data:
            return b""
        if (
            not self.escape_formulas
            and not self._in_quotes
            and not self._pending_quote
            and not self._pending_cr
            and b'"' not in data
        ):
            self._count_quotefree_raw(data)
            return b""
        return self._process_bytes(data)

    def finish(self) -> bytes:
        """Flush any partial non-BOM prefix and close an unterminated final record."""
        emitted = b""
        if self._bom_buf:
            leftover = bytes(self._bom_buf)
            self._bom_buf.clear()
            self._bom_pending = False
            emitted = self._process_bytes(leftover)
        if self._has_data:
            self._finish_field()
            self.row_count += 1
            self._has_data = False
        return emitted


def _escape_formulas_requested(escape_formulas: bool | None) -> bool:
    """This call's spreadsheet-safe decision: an explicit caller wins, else the snapshot."""
    if escape_formulas is not None:
        return escape_formulas
    config = current_server_config()
    return is_download_escape_formulas_enabled() if config is None else config.download_escape_formulas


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


async def _write_output_chunk(out: Any, chunk: bytes, direct: bool, body_chunks: bytearray) -> None:
    """Write one chunk directly, or coalesce it into a larger offloaded write."""
    if direct:
        await asyncio.to_thread(out.write, chunk)
        return
    body_chunks.extend(chunk)
    if len(body_chunks) >= _STREAM_WRITE_COALESCE_BYTES:
        await _flush_body_chunks(out, body_chunks)


async def _raise_for_streamed_status(response: httpx.Response) -> None:
    """``raise_for_status`` that leaves the failed response's body readable.

    A streaming response raises ``httpx.ResponseNotRead`` from ``.json()`` and
    ``.text`` until it has been read, and ``http_error_payload`` - which the
    download handlers build from the raised error - reads both. The bounded
    error document is read here and re-raised around a buffered copy of the
    response so the payload carries what upstream said without buffering an
    unbounded body.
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
    """Yield ``(raw_bytes, decoded_text)`` per chunk, then the final decoded tail."""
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
    exists. Each absorbed cancellation is cleared before waiting again; the
    boolean lets the caller re-raise only after its own cleanup is complete.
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
    """Create ``path`` exclusively with 0600 for binary writing, on the calling thread."""
    return open_private_binary(path)


async def _close_abandoned_handle(opening: "asyncio.Future[Any]") -> None:
    """Close a handle whose opening await was interrupted by cancellation."""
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
    """Open the CSV on the worker pool, never discarding the handle it returns."""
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


def _check_escaped_budget(
    output_bytes: int, added_len: int, max_total: int, account_bytes: Callable[[int], None] | None
) -> None:
    """Apply the download byte cap and aggregate budget to inline-escaped output bytes."""
    new_total = output_bytes + added_len
    if account_bytes is not None:
        account_bytes(new_total)
    if new_total > max_total:
        raise DownloadTooLargeError(
            f"Rewritten CSV exceeds the {max_total}-byte budget "
            f"(NEXTDNS_DOWNLOAD_MAX_BYTES); aborted after {new_total} bytes."
        )


async def _write_escaped_piece(
    out: Any,
    piece: bytes,
    output_bytes: int,
    max_total: int,
    account_bytes: Callable[[int], None] | None,
    body_chunks: bytearray,
) -> int:
    """Charge and buffer one escaped output piece, flushing when the coalesce buffer fills."""
    if not piece:
        return output_bytes
    _check_escaped_budget(output_bytes, len(piece), max_total, account_bytes)
    await _write_output_chunk(out, piece, direct=False, body_chunks=body_chunks)
    return output_bytes + len(piece)


async def _feed_processor(processor: _CsvStreamProcessor, raw: bytes) -> bytes:
    """Run CSV state/escaping off the event loop for large chunks."""
    if len(raw) >= _STREAM_WRITE_COALESCE_BYTES:
        return await asyncio.to_thread(processor.feed, raw)
    return processor.feed(raw)


async def write_stream_to_tempfile(
    response: httpx.Response,
    path: str,
    account_bytes: Callable[[int], None] | None = None,
    *,
    escape_formulas: bool | None = None,
) -> dict[str, Any]:
    """Write a streaming response body to ``path`` in a single pass.

    Reads the upstream body under the ``NEXTDNS_DOWNLOAD_MAX_BYTES`` cap,
    tracks exact CSV-aware logical ``row_count`` (including quoted embedded
    newlines and doubled quotes), and populates a bounded preview from raw
    leading lines. When ``escape_formulas`` is enabled (or configured via
    ``NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS``), formula-leading cells
    (``= + - @ TAB CR``) are prefixed inline with ``'`` and written directly
    to the single ``0600`` temp file with no ``.escaped`` staging copy.
    """
    await _raise_for_streamed_status(response)
    max_total = current_download_cap()
    escape_requested = _escape_formulas_requested(escape_formulas)
    preview_lines: list[str] = []
    preview_bytes = 0
    raw_bytes = 0
    output_bytes = 0
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    preview_carry = _preview.PreviewCarry()
    preview_capped = False
    processor = _CsvStreamProcessor(escape_formulas=escape_requested)

    def preview_needs_text() -> bool:
        return not (preview_capped or _preview.preview_full(preview_lines, preview_bytes))

    out = await _open_private_on_pool(path)
    body_chunks = bytearray()
    try:
        async for raw, text in _stream_pieces(response, decoder, preview_needs_text, max_total):
            wants_text = preview_needs_text()
            if raw:
                _check_chunk_budget(raw_bytes, len(raw), max_total, None if escape_requested else account_bytes)
                raw_bytes += len(raw)
                escaped = await _feed_processor(processor, raw)
                if escape_requested:
                    output_bytes = await _write_escaped_piece(
                        out, escaped, output_bytes, max_total, account_bytes, body_chunks
                    )
                else:
                    output_bytes += len(raw)
                    await _write_output_chunk(out, raw, direct=wants_text, body_chunks=body_chunks)
            if wants_text:
                preview_bytes, preview_capped = _account_preview(
                    preview_lines, preview_bytes, preview_carry, preview_capped, text
                )
        tail_escaped = processor.finish()
        if escape_requested:
            output_bytes = await _write_escaped_piece(
                out, tail_escaped, output_bytes, max_total, account_bytes, body_chunks
            )
        await _flush_body_chunks(out, body_chunks)
    finally:
        await _close_offloaded(out.close)
    _, preview_bytes, preview_capped = _preview.flush_tail(
        preview_lines, preview_bytes, preview_carry, open_line=False, preview_capped=preview_capped
    )
    row_count = processor.row_count
    text_preview = "".join(preview_lines)
    return {
        "content_type": response.headers.get("content-type"),
        "file_path": path,
        "size": output_bytes,
        "row_count": row_count,
        "preview": {
            "text": text_preview,
            "line_count": len(preview_lines),
            "bytes": preview_bytes,
            "truncated": preview_capped or len(preview_lines) < row_count or preview_bytes < raw_bytes,
        },
    }


async def _close_offloaded(close: Callable[[], None]) -> None:
    """Close on the worker pool; a cancellation cannot skip it."""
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
