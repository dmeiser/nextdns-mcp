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
import logging
import os
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

from ...client import _log_safe_error
from ...config import get_download_max_bytes
from ...errors import BODY_SLICE_BYTES
from ...state import current_server_config
from ...transport import buffered_response, iter_decoded_body_capped, read_body_capped
from . import preview as _preview

logger = logging.getLogger(__name__)


def _current_download_cap() -> int:
    """The cap for this call: the serving server's snapshot if one exists."""
    config = current_server_config()
    return get_download_max_bytes() if config is None else config.download_max_bytes


class DownloadTooLargeError(Exception):
    """Raised when a download exceeds the total-size cap mid-stream."""


_ERROR_BODY_READ_BYTES = BODY_SLICE_BYTES

_STREAM_WRITE_COALESCE_BYTES = 64 * 1024


def _decode_piece(decoder: codecs.IncrementalDecoder, raw: bytes, needs_text: Callable[[], bool]) -> str:
    """Decode a raw chunk only while its text can still enter the preview."""
    return decoder.decode(raw) if needs_text() else ""


def _account_preview(
    preview_lines: list[str],
    preview_bytes: int,
    preview_carry: _preview.PreviewCarry,
    dropping_record: bool,
    text: str,
) -> tuple[int, bool]:
    """Fold one decoded piece into the preview window and its record state."""
    piece = _preview._previewable(preview_carry, text)
    # Resolve the piece first: its whole lines precede preview_carry in stream
    # order, so an overflowing carry must not mark them as a dropped record.
    piece, dropping_record = _preview._skip_dropped_record_tail(piece, dropping_record)
    if preview_carry.nbytes > _preview.DOWNLOAD_PREVIEW_MAX_BYTES:
        # Skip later chunk tails too, or they would reappear in the preview as
        # new records.
        preview_carry.clear()
        dropping_record = True
    return _preview._append_preview(preview_lines, preview_bytes, piece), dropping_record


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
                    _log_safe_error(read_error),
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
        except asyncio.CancelledError:
            absorbed = True
            _record_absorbed_cancellation(absorbed_sink)
            current = asyncio.current_task()
            if current is None:
                raise RuntimeError("settle_task lost the calling task while waiting out a worker")
            current.uncancel()
    return (None if task.cancelled() else task.result(), absorbed)


def _open_private(path: str) -> Any:
    """Open ``path`` for writing with 0o600, on the calling thread.

    ``os.open``, not ``open()``: 0o600 is the requested mode only at ``open()``
    time, and builtin ``open()`` takes the system default, so a customer CSV
    would land group- and world-readable. It is a separate function only so the
    caller can hand it to a worker thread: opening the file is a filesystem
    call, and the loop must not wait for it.
    """
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb")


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


async def _write_stream_to_tempfile(
    response: httpx.Response, path: str, account_bytes: Callable[[int], None] | None = None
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
    """
    await _raise_for_streamed_status(response)
    max_total = _current_download_cap()
    preview_lines: list[str] = []
    preview_bytes = 0
    row_count = 0
    written_bytes = 0
    # Recomputed per chunk so only an unterminated final record adds a row at
    # EOF.
    open_line = False
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    preview_carry = _preview.PreviewCarry()
    dropping_record = False

    def preview_needs_text() -> bool:
        return not _preview._preview_full(preview_lines, preview_bytes)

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
                preview_bytes, dropping_record = _account_preview(
                    preview_lines, preview_bytes, preview_carry, dropping_record, text
                )
        await _flush_body_chunks(out, body_chunks)
    finally:
        # Close on the worker pool too: after cancellation a write may still
        # hold the buffered writer's lock, and waiting for it on the event loop
        # would stall the loop.
        await _close_offloaded(out.close)
    extra_rows, preview_bytes = _preview._flush_tail(
        preview_lines, preview_bytes, preview_carry, open_line, dropping_record
    )
    row_count += extra_rows
    size = written_bytes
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
            "truncated": preview_bytes < size,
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
        raise asyncio.CancelledError()
