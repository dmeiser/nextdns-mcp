"""The log download streams to disk under a cap without stalling the event loop.

This part pins the write path: the body is streamed to disk under a total-size cap,
disk writes do not stall the loop, cancellation during a write is honoured, and the
shared address-vetting fakes and fixtures it builds on are the same ones
``test_log_download_guard.py`` pins. The tool lifecycle lives in
``test_log_download_guard_download.py``.

SPDX-License-Identifier: MIT
"""

import asyncio
import csv
import io
import os
import random
import stat
import tempfile
import threading
from io import StringIO
from pathlib import Path
from typing import Any, Self, cast

import httpx
import pytest

from nextdns_mcp import clients as client_module
from nextdns_mcp.errors import ConfigurationError
from nextdns_mcp.resources import ServerResources
from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.logs import preview, retention, stream
from tests.unit._log_download_guard_support import (
    FakeClient as _FakeClient,
)
from tests.unit._log_download_guard_support import (
    FakeResponse as _FakeResponse,
)
from tests.unit._log_download_guard_support import (
    public_dns as _public_dns,  # ruff: ignore[unused-import]  # autouse fake DNS for this module
)
from tests.unit._serving import serving

# SEC-18: cells whose first character is a spreadsheet formula trigger
# (= + - @ TAB CR) are evaluated on import (CWE-1236). The safe export must
# neutralise every such cell without dropping the original text, while the
# default export stays byte-identical to upstream.
FORMULA_TRIGGER_ROW = (
    '"timestamp","domain","device","status"\n'
    '"2026-12-13T01:00:00Z","=cmd|\' /C calc\'!A0","attacker-laptop","default"\n'
    '"2026-12-13T01:00:01Z","-2+3+cmd|\' /C calc\'!A0","attacker-laptop","default"\n'
    '"2026-12-13T01:00:02Z","@SUM(1+1)","attacker-laptop","default"\n'
    '"2026-12-13T01:00:03Z","+1","attacker-laptop","default"\n'
    '"2026-12-13T01:00:04Z","\t=cmd|\' /C calc\'!A0","attacker-laptop","default"\n'
    # A CR inside a quoted field is the case that only round-trips if the writer
    # quotes it: unquoted, it ends the record and the rest starts with ``=``.
    '"2026-12-13T01:00:05Z","\r=cmd|\' /C calc\'!A0","attacker-laptop","default"\n'
    '"2026-12-13T01:00:06Z","example.com","attacker-laptop","default"\n'
)
FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")


def _csv_cells(path: str) -> list[str]:
    """Every cell of a written CSV, parsed the way a spreadsheet import parses it."""
    with open(path, newline="", encoding="utf-8") as handle:
        return [cell for row in csv.reader(handle) for cell in row]


def _csv_rows(path: str) -> list[list[str]]:
    """Rows of a written CSV, parsed the way a spreadsheet import parses it."""
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.reader(handle))


class TestStreamingToDisk:
    """The CSV goes to disk; only a bounded preview is held for the caller."""

    async def test_the_file_is_written_and_only_a_preview_returned(self, tmp_path):
        path = str(tmp_path / "download.csv")
        rows = [f"host{n}.com,blocked\n" for n in range(60)]
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=rows, content_type="text/csv"), path
        )
        assert payload["file_path"] == path
        assert payload["content_type"] == "text/csv"
        assert payload["row_count"] == 60
        assert payload["size"] == os.path.getsize(path)
        assert payload["preview"]["line_count"] == logs_module.DOWNLOAD_PREVIEW_MAX_LINES
        assert payload["preview"]["bytes"] <= logs_module.DOWNLOAD_PREVIEW_MAX_BYTES
        assert payload["preview"]["truncated"] is True

    async def test_after_the_preview_fills_later_chunks_are_not_decoded_and_writes_are_coalesced(
        self, tmp_path, monkeypatch
    ):
        """The preview window is the last use of the body text (PERF-9)."""
        decode_calls = 0
        real_incremental_decoder = stream.codecs.getincrementaldecoder

        def counting_incremental_decoder(encoding):
            decoder_type = real_incremental_decoder(encoding)

            class CountingDecoder:
                def __init__(self, errors):
                    self._decoder = decoder_type(errors)

                def decode(self, data: bytes, final: bool = False) -> str:
                    nonlocal decode_calls
                    decode_calls += 1
                    return self._decoder.decode(data, final=final)

            return CountingDecoder

        monkeypatch.setattr(stream.codecs, "getincrementaldecoder", counting_incremental_decoder)

        real_open_private = stream._open_private
        writes: list[bytes] = []

        class CountingFile:
            def __init__(self, wrapped):
                self._wrapped = wrapped

            def write(self, data: bytes) -> int:
                writes.append(bytes(data))
                return self._wrapped.write(data)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._wrapped, name)

        monkeypatch.setattr(stream, "_open_private", lambda path: CountingFile(real_open_private(path)))

        path = str(tmp_path / "download.csv")
        chunks = [f"row{i},host\n" for i in range(28)] + ["名前,値", "last"]
        payload = await logs_module.write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)

        expected_bytes = "".join(chunks).encode("utf-8")
        assert Path(path).read_bytes() == expected_bytes
        assert payload["row_count"] == 29
        assert payload["preview"]["line_count"] == logs_module.DOWNLOAD_PREVIEW_MAX_LINES
        assert payload["preview"]["text"] == "".join(chunks[: logs_module.DOWNLOAD_PREVIEW_MAX_LINES])
        assert decode_calls == logs_module.DOWNLOAD_PREVIEW_MAX_LINES
        assert len(writes) == logs_module.DOWNLOAD_PREVIEW_MAX_LINES + 1
        assert b"".join(writes) == expected_bytes

    async def test_post_preview_chunks_flush_when_the_coalesce_buffer_fills(self, tmp_path, monkeypatch):
        """A full buffer lands immediately; only the remainder waits for EOF."""
        monkeypatch.setattr(stream, "_STREAM_WRITE_COALESCE_BYTES", 8)
        real_open_private = stream._open_private
        writes: list[bytes] = []

        class CountingFile:
            def __init__(self, wrapped):
                self._wrapped = wrapped

            def write(self, data: bytes) -> int:
                writes.append(bytes(data))
                return self._wrapped.write(data)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._wrapped, name)

        monkeypatch.setattr(stream, "_open_private", lambda path: CountingFile(real_open_private(path)))

        path = str(tmp_path / "download.csv")
        chunks = [f"row{i}\n" for i in range(logs_module.DOWNLOAD_PREVIEW_MAX_LINES)] + [
            "a" * 5,
            "b" * 5,
            "c" * 3,
        ]
        payload = await logs_module.write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)

        expected_bytes = "".join(chunks).encode("utf-8")
        assert Path(path).read_bytes() == expected_bytes
        assert payload["row_count"] == logs_module.DOWNLOAD_PREVIEW_MAX_LINES + 1
        assert len(writes) == logs_module.DOWNLOAD_PREVIEW_MAX_LINES + 2
        assert writes[-2:] == [b"a" * 5 + b"b" * 5, b"c" * 3]
        assert b"".join(writes) == expected_bytes

    async def test_a_final_line_without_a_newline_is_counted(self, tmp_path):
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["a\n", "b"]), str(tmp_path / "d.csv")
        )
        assert payload["row_count"] == 2
        assert payload["preview"]["truncated"] is False

    async def test_a_chunk_that_breaks_the_cap_stops_mid_stream(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "40")
        path = str(tmp_path / "download.csv")
        with pytest.raises(logs_module.DownloadTooLargeError, match="aborted after 30 bytes"):
            await logs_module.write_stream_to_tempfile(
                _FakeResponse("https://x/file.csv", chunks=["x" * 30, "y" * 30]), path
            )

    async def test_an_error_status_surfaces_as_an_http_error(self, tmp_path):
        with pytest.raises(httpx.HTTPStatusError):
            await logs_module.write_stream_to_tempfile(
                _FakeResponse("https://x/file.csv", status_code=503), str(tmp_path / "d.csv")
            )

    async def test_an_empty_chunk_is_skipped_not_counted(self, tmp_path):
        """A zero-length chunk from the stream is not a row and not written.

        httpx can yield an empty piece between packets; counting it would make the
        reported row count disagree with the file on disk.
        """
        path = str(tmp_path / "d.csv")
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["a.com,blocked\n", "", "b.com,blocked\n"]), path
        )
        assert payload["row_count"] == 2
        assert payload["size"] == os.path.getsize(path)
        assert Path(path).read_text(encoding="utf-8") == "a.com,blocked\nb.com,blocked\n"

    async def test_the_preview_stops_at_the_line_cap(self, tmp_path, monkeypatch):
        """One chunk holding more rows than the preview allows still fills only the window.

        The cap is what keeps a download's payload small enough to be worth sending
        to a model; a single large chunk must not be able to blow past it.
        """
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_LINES", 2)
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["l1\nl2\nl3\nl4\nl5\n"]), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["line_count"] == 2
        assert payload["preview"]["text"] == "l1\nl2\n"
        assert payload["row_count"] == 5

    async def test_the_preview_stops_at_the_byte_cap(self, tmp_path, monkeypatch):
        """A line that would cross the byte cap is left out rather than truncated in half."""
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 8)
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["abcdefgh\n"]), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["text"] == ""
        assert payload["preview"]["bytes"] == 0
        assert payload["row_count"] == 1
        assert payload["size"] == 9

    async def test_a_valid_line_before_an_oversized_unterminated_record_stays_in_the_preview(self, tmp_path):
        """Whole lines preceding an oversized tail belong to the preview, and later rows are not spliced.

        Chunk 1 ends with an unterminated record just past the byte cap; the
        overflow check must not mark the already-complete header line as
        dropped, and once the cap is crossed preview accumulation stops
        permanently so neither the tail nor later rows are spliced in.
        """
        oversized = "x" * (logs_module.DOWNLOAD_PREVIEW_MAX_BYTES + 10)
        chunks = ["timestamp,domain\n" + oversized, "tail\nnext,line\n"]
        path = str(tmp_path / "d.csv")
        payload = await logs_module.write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)
        assert Path(path).read_text(encoding="utf-8") == "".join(chunks)
        assert payload["preview"]["text"] == "timestamp,domain\n"
        assert payload["preview"]["line_count"] == 1
        assert payload["preview"]["truncated"] is True
        assert payload["row_count"] == 3

    async def test_the_preview_is_a_window_on_a_file_larger_than_both_caps(self, tmp_path):
        """Truncation is flagged against the file's size, not the preview's."""
        rows = ["x" * 200 + "\n" for _ in range(200)]
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=rows), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["truncated"] is True
        assert payload["preview"]["bytes"] <= logs_module.DOWNLOAD_PREVIEW_MAX_BYTES
        assert payload["size"] > payload["preview"]["bytes"]

    async def test_an_unterminated_multibyte_record_drops_at_the_utf8_byte_cap(self, tmp_path, monkeypatch):
        """The carry cap counts UTF-8 bytes, not characters (PERF-8).

        Five 4-byte characters are 5 characters but 20 UTF-8 bytes: with a
        16-byte cap the record must be dropped as soon as its bytes cross 16,
        and preview accumulation stops permanently so later rows are not
        spliced after the dropped row.
        """
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        raw = ("😀" * 5).encode("utf-8")
        chunks = [raw[:2], raw[2:], "tail\nreal,row\n"]
        path = str(tmp_path / "d.csv")
        payload = await logs_module.write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)
        assert Path(path).read_bytes() == b"".join(c.encode("utf-8") if isinstance(c, str) else c for c in chunks)
        assert payload["preview"]["text"] == ""
        assert payload["preview"]["line_count"] == 0
        assert payload["preview"]["truncated"] is True
        assert payload["row_count"] == 2

    async def test_an_oversized_terminated_line_stops_preview_permanently_without_splicing(self, tmp_path, monkeypatch):
        """A terminated line exceeding remaining preview bytes stops preview accumulation permanently."""
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        chunks = ["hdr\n" + "x" * 20 + "\n", "short\n"]
        path = str(tmp_path / "d.csv")
        payload = await logs_module.write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)
        assert Path(path).read_text(encoding="utf-8") == "".join(chunks)
        assert payload["preview"]["text"] == "hdr\n"
        assert payload["preview"]["line_count"] == 1
        assert payload["preview"]["truncated"] is True
        assert payload["row_count"] == 3

    async def test_truncated_is_true_when_replacement_expansion_exceeds_raw_written_bytes(self, tmp_path, monkeypatch):
        """Invalid UTF-8 bytes expand 1->3 under errors='replace', so byte comparison alone can miss truncation."""
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 25)
        chunks = [b"\xff" * 7 + b"\n", b"abcdefgh\n"]
        path = str(tmp_path / "d.csv")
        payload = await logs_module.write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)
        assert payload["size"] == 17
        assert payload["preview"]["bytes"] == 22
        assert payload["row_count"] == 2
        assert payload["preview"]["line_count"] == 1
        assert payload["preview"]["truncated"] is True

    async def test_an_under_cap_multibyte_record_split_mid_codepoint_previews_whole(self, tmp_path, monkeypatch):
        """A codepoint split across raw chunks buffers no empty fragment and joins whole."""
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        raw = "a,😀,b".encode()
        split = raw.index("😀".encode()) + 2
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=[raw[:split], raw[split:]]), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["text"] == "a,😀,b"
        assert payload["preview"]["bytes"] == len(raw)
        assert payload["row_count"] == 1


class TestPreviewCarry:
    """Fragment-buffered unterminated tail: joined once per record, counted in UTF-8 bytes."""

    def test_fragments_accumulate_bytes_and_join_once(self):
        carry = preview.PreviewCarry()
        assert carry.join() == ""
        carry.add("host,")
        carry.add("😀")
        carry.add("")
        assert carry.nbytes == len("host,😀".encode())
        assert carry.join() == "host,😀"
        assert carry.nbytes == 0

    def test_previewable_joins_buffered_fragments_only_when_a_newline_arrives(self):
        carry = preview.PreviewCarry()
        assert preview.previewable(carry, "first,") == ""
        assert preview.previewable(carry, "second") == ""
        assert carry.nbytes == len("first,second")
        assert preview.previewable(carry, "\nthird") == "first,second\n"
        assert carry.join() == "third"

    def test_account_preview_drops_multibyte_overflow_while_char_count_is_under_cap(self, monkeypatch):
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        lines: list[str] = []
        carry = preview.PreviewCarry()
        preview_bytes, capped = stream._account_preview(lines, 0, carry, False, "😀" * 5)
        assert preview_bytes == 0
        assert capped is True
        assert carry.nbytes == 0
        preview_bytes, capped = stream._account_preview(lines, preview_bytes, carry, capped, "tail\nreal,row\n")
        assert preview_bytes == 0
        assert capped is True
        assert lines == []


# The holding sink below still needs the real ``_open_private`` to build the file
# behind it, so capture it before a test replaces the attribute.
_REAL_OPEN_PRIVATE = stream._open_private

# Both sides of the held write are bounded, so a frozen loop produces an
# assertion failure rather than a CI job that hangs until its timeout.
_WRITE_START_SECONDS = 5.0
_PROGRESS_SECONDS = 1.0
_RELEASE_SECONDS = 10.0


class _HoldingSink:
    """Stands in for ``os.fdopen``: the real file, with its first write held open.

    ``write`` blocks on a thread event, which reproduces a slow disk without a
    slow disk: a write issued on the event loop freezes that loop for as long as
    the watcher keeps the event clear, and a write issued elsewhere does not.
    """

    def __init__(self) -> None:
        self._file: Any = None
        self.write_started = threading.Event()
        self._released = threading.Event()

    def __call__(self, path: str) -> Self:
        self._file = _REAL_OPEN_PRIVATE(path)
        return self

    def write(self, raw: bytes) -> int:
        if not self.write_started.is_set():
            self.write_started.set()
            self._released.wait(_RELEASE_SECONDS)
        return self._file.write(raw)

    def release(self) -> None:
        self._released.set()

    def close(self) -> None:
        # Production closes the handle on the worker pool, so the sink is closed
        # through here rather than by leaving a ``with`` block.
        self._file.close()


class _LoopStallWatcher:
    """Whether an independent coroutine finished while a write was being held.

    It has to run in its own thread: a blocked event loop never runs anything
    scheduled on it, so a watcher written as a coroutine would be frozen along
    with the loop it is measuring, and the check would hang rather than fail.
    """

    def __init__(self, sink: _HoldingSink, progress: threading.Event) -> None:
        self._sink = sink
        self._progress = progress
        self.loop_stayed_free = False
        self.note = ""

    def run(self) -> None:
        if not self._sink.write_started.wait(_WRITE_START_SECONDS):
            self.note = "the download never reached a write"
            self._sink.release()
            return
        self.loop_stayed_free = self._progress.wait(_PROGRESS_SECONDS)
        if not self.loop_stayed_free:
            self.note = f"nothing else on the loop ran for {_PROGRESS_SECONDS}s while one write was pending"
        self._sink.release()


async def _second_request(progress: threading.Event) -> None:
    """Any other call this process would serve while the download is writing."""
    await asyncio.sleep(0)
    progress.set()


class TestDiskWritesDoNotStallTheLoop:
    """A download's disk writes must not hold the event loop (issue #648).

    One download is thousands of writes, so a write on the loop makes every
    other request in the process wait for it. The file's bytes are pinned by
    ``TestStreamingToDisk``; what is pinned here is that an unrelated coroutine
    still finishes while a write is in flight.
    """

    async def test_a_pending_write_leaves_the_loop_free(self, tmp_path, monkeypatch):
        path = str(tmp_path / "download.csv")
        chunks = ["a.com,blocked\n", "b.com,blocked\n", "c.com,blocked\n"]
        sink = _HoldingSink()
        monkeypatch.setattr(stream, "_open_private", sink)

        progress = threading.Event()
        watcher = _LoopStallWatcher(sink, progress)
        thread = threading.Thread(target=watcher.run, name="loop-stall-watcher", daemon=True)
        thread.start()
        try:
            download = asyncio.create_task(
                logs_module.write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)
            )
            other = asyncio.create_task(_second_request(progress))
            payload = await download
            await other
        finally:
            thread.join(_WRITE_START_SECONDS + _RELEASE_SECONDS)

        assert watcher.loop_stayed_free, watcher.note
        assert payload["row_count"] == 3
        assert Path(path).read_text(encoding="utf-8") == "".join(chunks)


# The buffer is smaller than the first chunk on purpose: a chunk larger than the
# buffer is written straight at the raw layer, and that is the only state in
# which the buffered writer still owns its lock across a blocking write - the
# state a cancellation catches it in, and the reason close() has to wait.
_SINK_BUFFER_BYTES = 8192
_SINK_CHUNK_BYTES = 4 * _SINK_BUFFER_BYTES


class _BlockingRawSink(io.RawIOBase):
    """A raw file over the real fd whose first write waits to be released.

    It sits under a real ``io.BufferedWriter``, so a write in progress holds the
    buffered writer's lock exactly as a real one does; nothing here fakes the
    lock, it only delays the syscall underneath it.
    """

    def __init__(self) -> None:
        super().__init__()
        self._fd: int | None = None
        self.chunks = [b"x" * _SINK_CHUNK_BYTES, b"y" * _SINK_CHUNK_BYTES]
        self.raw_write_started = threading.Event()
        self._released = threading.Event()

    def open_over(self, path: str) -> io.BufferedWriter:
        self._fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        return io.BufferedWriter(cast(Any, self), buffer_size=_SINK_BUFFER_BYTES)

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def write(self, view: Any) -> int:
        if not self.raw_write_started.is_set():
            self.raw_write_started.set()
            self._released.wait(_RELEASE_SECONDS)
        assert self._fd is not None
        return os.write(self._fd, view)

    def release(self) -> None:
        self._released.set()

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        super().close()


class _CancellationWatcher:
    """Asks for the cancellation off the loop, then records whether the loop survived it.

    Both halves happen in a thread because a blocked loop runs nothing
    scheduled on it: a watcher written as a coroutine would be frozen along with
    the loop it measures, and the check would hang rather than fail.
    """

    def __init__(
        self,
        sink: _BlockingRawSink,
        cancel_requested: threading.Event,
        loop_progress: threading.Event,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self._sink = sink
        self._cancel_requested = cancel_requested
        self._loop_progress = loop_progress
        self._loop = loop
        self._task: asyncio.Task[Any] | None = None
        self.loop_stayed_free = False
        self.note = ""

    def attach(self, task: asyncio.Task[Any]) -> None:
        self._task = task

    def run(self) -> None:
        if not self._sink.raw_write_started.wait(_WRITE_START_SECONDS):
            self.note = "the download never reached a write below the buffer"
            self._sink.release()
            return
        if self._task is not None:
            self._loop.call_soon_threadsafe(self._task.cancel)
        self._cancel_requested.set()
        self.loop_stayed_free = self._loop_progress.wait(_PROGRESS_SECONDS)
        if not self.loop_stayed_free:
            self.note = "the loop stayed frozen from the cancel until the in-flight write was released"
        self._sink.release()


async def _progress_after(cancel_requested: threading.Event, done: threading.Event) -> None:
    """The next request this server would serve, held back until the cancel is queued.

    Waiting for the queueing rather than starting at the top of the download is
    the point: a coroutine that finished before the cancellation was requested
    says nothing about the unwinding path, and that is where the stall is.
    """
    while not cancel_requested.is_set():
        await asyncio.sleep(0.01)
    done.set()


class TestCancellationDuringAWrite:
    """Cancelling a download while a write is in flight must not stall the loop either.

    Cancellation unwinds the file's close, and close needs the buffered writer's
    lock that the in-flight write is holding. A close taken on the loop waits
    for that lock there, which stops every other request for the rest of the
    write - the same failure mode the write offload removed, arriving by a
    different route. So the check has two halves: the loop keeps running, and
    the cancellation still reaches the caller and removes the partial CSV and
    its directory.
    """

    async def test_cancelling_during_a_raw_write_keeps_the_loop_running(self, tmp_path, monkeypatch):
        path = str(tmp_path / "download.csv")
        sink = _BlockingRawSink()
        monkeypatch.setattr(stream, "_open_private", sink.open_over)

        loop = asyncio.get_running_loop()
        cancel_requested = threading.Event()
        loop_progress = threading.Event()
        watcher = _CancellationWatcher(sink, cancel_requested, loop_progress, loop)
        download = asyncio.create_task(
            logs_module.write_stream_to_tempfile(_FakeResponse("https://x/f.csv", chunks=sink.chunks), path)
        )
        other = asyncio.create_task(_progress_after(cancel_requested, loop_progress))
        watcher.attach(download)
        thread = threading.Thread(target=watcher.run, name="cancellation-watcher", daemon=True)
        thread.start()
        try:
            with pytest.raises(asyncio.CancelledError):
                await download
            await other
        finally:
            thread.join(_WRITE_START_SECONDS + _RELEASE_SECONDS)

        assert watcher.loop_stayed_free, watcher.note

    async def test_a_cancelled_download_leaves_no_partial_file_and_no_directory(self, monkeypatch):
        """The caller's cleanup guard still runs when the download is cancelled mid-write."""
        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        sink = _BlockingRawSink()
        monkeypatch.setattr(stream, "_open_private", sink.open_over)
        monkeypatch.setattr(tempfile, "mkdtemp", watch_mkdtemp)
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        monkeypatch.setattr(
            client_module,
            "create_nextdns_client",
            lambda: _FakeClient(
                [_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", chunks=sink.chunks)]
            ),
        )
        # A download without an owning registry is refused before it streams,
        # so bind one on the serving server's resources.
        resources_cm = serving(
            ServerResources(
                api_client=client_module.ApiClientOwner(),
                downloads=logs_module.DownloadRegistry(),
            )
        )
        resources_cm.__enter__()

        loop = asyncio.get_running_loop()
        cancel_requested = threading.Event()
        loop_progress = threading.Event()
        watcher = _CancellationWatcher(sink, cancel_requested, loop_progress, loop)
        download = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        other = asyncio.create_task(_progress_after(cancel_requested, loop_progress))
        watcher.attach(download)
        thread = threading.Thread(target=watcher.run, name="cancellation-watcher", daemon=True)
        thread.start()
        try:
            await download
        except asyncio.CancelledError:
            pass
        finally:
            thread.join(_WRITE_START_SECONDS + _RELEASE_SECONDS)
            await other
            resources_cm.__exit__(None, None, None)

        assert watcher.loop_stayed_free, watcher.note
        assert created, "no temp directory was created, so the cleanup claim is unproven"
        assert not os.path.exists(created[0]), f"the cancelled download left {created[0]} behind"


@pytest.mark.asyncio
async def test_settle_task_raises_when_the_calling_task_is_missing(monkeypatch):
    """The uncancel guard must survive python -O: losing the calling task raises RuntimeError."""
    from types import SimpleNamespace

    from nextdns_mcp import utils as utils_module

    task = asyncio.create_task(asyncio.sleep(10))
    try:
        await asyncio.sleep(0)
        task.cancel()
        module_asyncio = SimpleNamespace(
            shield=asyncio.shield,
            CancelledError=asyncio.CancelledError,
            current_task=lambda: None,
        )
        # settle_task lives in utils now (stream re-exports it), so the guard's
        # asyncio channel is patched where the function reads it.
        monkeypatch.setattr(utils_module, "asyncio", module_asyncio)

        with pytest.raises(RuntimeError, match="settle_task lost the calling task"):
            await utils_module.settle_task(task)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class TestCsvStreamProcessor:
    """Single-pass RFC-4180 CSV row counting and inline formula escaping."""

    @staticmethod
    def _run_processor(chunks: list[bytes], *, escape_formulas: bool) -> tuple[bytes, int]:
        proc = stream._CsvStreamProcessor(escape_formulas=escape_formulas)
        out = bytearray()
        for chunk in chunks:
            if chunk:
                out.extend(proc.feed(chunk))
        out.extend(proc.finish())
        return bytes(out), proc.row_count

    @staticmethod
    def _oracle_escaped(raw: bytes) -> list[list[str]]:
        with StringIO(raw.decode("utf-8-sig", errors="surrogateescape"), newline="") as handle:
            return [[stream._escape_formula_cell(cell) for cell in row] for row in csv.reader(handle)]

    @staticmethod
    def _oracle_raw_rows(raw: bytes) -> int:
        with StringIO(raw.decode("utf-8", errors="surrogateescape"), newline="") as handle:
            return sum(1 for _ in csv.reader(handle))

    def test_record_breaks_match_csv_reader(self):
        for body in (
            b"",
            b"\n",
            b"\r\n",
            b"\r",
            b"a,b\nc,d\n",
            b"a,b\r\nc,d\r\n",
            b"a,1\rb,2\rc,3\r",
            b"a,b\nc,d",
            b'"x\ny",z\n"x\ry",z\r\n',
            b'"a""b"\n',
            b'"abc',
            b'"',
            b'""\n',
            b'a"b,c\nd"e,f\n',
            b'x,y"z\n',
            b",=a\n=b,\n",
            b'=a"b,c\n',
            b'x,"""a\nb"\n',
            b'"aa""b\nc",d\n',
            b'"a\nb"x,c\n',
            b'"\r\n',
            b"a\r\n\r\nb\r\n",
            b"a,b\r\n" + b"c" * 10 + b'",y\nzz\n',
        ):
            expected_raw_rows = self._oracle_raw_rows(body)
            expected_esc = self._oracle_escaped(body)
            for size in (1, 2, 3, 7, max(len(body), 1) + 1):
                chunks = [body[i : i + size] for i in range(0, len(body), size)]
                _, raw_rows = self._run_processor(chunks, escape_formulas=False)
                assert raw_rows == expected_raw_rows, (
                    f"raw size={size} body={body!r}: {raw_rows} != {expected_raw_rows}"
                )
                escaped, esc_rows = self._run_processor(chunks, escape_formulas=True)
                assert esc_rows == len(expected_esc), f"esc rows size={size} body={body!r}"
                with StringIO(escaped.decode("utf-8", errors="surrogateescape"), newline="") as handle:
                    got_esc = list(csv.reader(handle))
                assert got_esc == expected_esc, f"esc size={size} body={body!r}: {got_esc!r} != {expected_esc!r}"

    def test_bom_handling_across_chunk_splits(self):
        cases = [
            ([b"\xef", b"\xbb", b"\xbf=cmd,x\n"], b"'=cmd,x\r\n", 1),
            ([b"\xef", b"\xbb", b"x,y\r\n"], b"\xef\xbbx,y\r\n", 1),
            ([b"\xef\xbb\xbf", b'"=a"\n'], b'"\'=a"\r\n', 1),
            ([b"\xef", b"\xbb"], b"\xef\xbb", 1),
            ([b"\xef\xbb\xbf"], b"", 0),
        ]
        for chunks, expected_out, expected_rows in cases:
            out, rows = self._run_processor(chunks, escape_formulas=True)
            assert out == expected_out, f"{chunks!r}: {out!r} != {expected_out!r}"
            assert rows == expected_rows

    def test_formula_triggers_split_after_opening_quote(self):
        for trigger in FORMULA_TRIGGERS:
            body = f'ok,"{trigger}payload",tail\r\n'.encode()
            for split in (1, 2, 3, 4, 5, 6):
                chunks = [body[:split], body[split:]]
                out, rows = self._run_processor(chunks, escape_formulas=True)
                assert rows == 1
                with StringIO(out.decode("utf-8"), newline="") as handle:
                    parsed = list(csv.reader(handle))
                assert parsed == [["ok", f"'{trigger}payload", "tail"]]

    def test_unquoted_formula_triggers_and_empty_quoted_cells(self):
        body = b'=a,+b,-c,@d,\te,"","""=quoted",plain\r\n'
        expected = self._oracle_escaped(body)
        for size in (1, 2, 5, len(body)):
            out, rows = self._run_processor(
                [body[i : i + size] for i in range(0, len(body), size)],
                escape_formulas=True,
            )
            assert rows == 1
            with StringIO(out.decode("utf-8"), newline="") as handle:
                assert list(csv.reader(handle)) == expected

    def test_empty_quoted_prefix_before_unquoted_formula_trigger_is_escaped(self):
        """Empty quotes ``""`` before an unquoted trigger still parse as a formula cell."""
        cases = (
            b'""=cmd\r\n',
            b'a,""=+1\r\n',
            b'""+1\r\n',
            b'""-1\r\n',
            b'""@SUM(1)\r\n',
            b'""\t=cmd\r\n',
            b'""\r=cmd\r\n',
            b'""=cmd"x\r\n',
            b'""=cmd',
            b'""=a,b\r\n',
            b'""""=cmd\r\n',
            b'"""=cmd"\r\n',
            b'""""""=cmd\r\n',
            b'""\r\n=cmd\r\n',
        )
        for body in cases:
            expected_raw_rows = self._oracle_raw_rows(body)
            expected_esc = self._oracle_escaped(body)
            for size in (1, 2, 3, 5, len(body)):
                chunks = [body[i : i + size] for i in range(0, len(body), size)]
                _, raw_rows = self._run_processor(chunks, escape_formulas=False)
                assert raw_rows == expected_raw_rows, f"raw size={size} body={body!r}"
                out, rows = self._run_processor(chunks, escape_formulas=True)
                assert rows == len(expected_esc), f"esc rows size={size} body={body!r}"
                with StringIO(out.decode("utf-8"), newline="") as handle:
                    got = list(csv.reader(handle))
                assert got == expected_esc, f"esc size={size} body={body!r}: {got!r} != {expected_esc!r}"

    def test_empty_quoted_prefix_split_across_chunks_matches_csv_reader(self):
        split_cases = [
            [b'""', b"=cmd\n"],
            [b'""', b'""', b"=cmd\r\n"],
            [b'""', b'""'],
            [b'""', b"\r", b"\n=cmd\r\n"],
            [b'a,""', b"=+1\r\n"],
            [b'"', b'"=cmd\n'],
        ]
        for chunks in split_cases:
            body = b"".join(chunks)
            expected_esc = self._oracle_escaped(body)
            out, rows = self._run_processor(chunks, escape_formulas=True)
            assert rows == len(expected_esc), f"{chunks!r}"
            with StringIO(out.decode("utf-8"), newline="") as handle:
                got = list(csv.reader(handle))
            assert got == expected_esc, f"{chunks!r}: {got!r} != {expected_esc!r}"

    def test_lf_only_and_cr_only_multirow_inputs_match_csv_reader(self):
        lf_body = b"".join(f"row{i},val{i},=f{i}\n".encode() for i in range(200))
        cr_body = b"".join(f"row{i},val{i},=f{i}\r".encode() for i in range(200))
        for body in (lf_body, cr_body):
            expected_raw_rows = self._oracle_raw_rows(body)
            expected_esc = self._oracle_escaped(body)
            _, raw_rows = self._run_processor([body], escape_formulas=False)
            assert raw_rows == expected_raw_rows
            out, esc_rows = self._run_processor([body], escape_formulas=True)
            assert esc_rows == len(expected_esc)
            with StringIO(out.decode("utf-8"), newline="") as handle:
                got = list(csv.reader(handle))
            assert got == expected_esc
            assert all(cell[0] not in FORMULA_TRIGGERS for row in got for cell in row if cell)

    def test_fast_crlf_line_with_wide_multi_field_row_passes_field_limit(self):
        line = (b"a" * 80_000) + b"," + (b"b" * 80_000) + b"\r\n"
        out, rows = self._run_processor([line], escape_formulas=True)
        assert out == line
        assert rows == 1

    def test_fast_crlf_line_with_oversized_single_field_refuses(self):
        line = (b"a" * (stream._FORMULA_ESCAPE_MAX_FIELD_BYTES + 10)) + b"\r\n"
        with pytest.raises(stream.DownloadTooLargeError, match="csv reader"):
            self._run_processor([line], escape_formulas=True)

    def test_raw_quote_free_chunk_splits_crlf_and_trailing_cr(self):
        raw_out, rows = self._run_processor([b"a,b\r", b"\nc,d\r", b"e,f"], escape_formulas=False)
        assert raw_out == b""
        assert rows == 3

    def test_raw_quoted_mode_counts_embedded_crlf_as_one_row(self):
        body = b'hdr,msg\r\n1,"line1\r\nline2"\r\n2,"a\nb\rc"\r\n'
        for size in (1, 2, 7, len(body)):
            _, rows = self._run_processor(
                [body[i : i + size] for i in range(0, len(body), size)],
                escape_formulas=False,
            )
            assert rows == 3

    def test_raw_unterminated_quoted_field_at_chunk_boundary(self):
        body = b'"a""b\nc"\r\nnext\r\n'
        for size in (1, 2, 3, 4, 5, len(body)):
            _, rows = self._run_processor(
                [body[i : i + size] for i in range(0, len(body), size)],
                escape_formulas=False,
            )
            assert rows == 2

    def test_raw_quoted_trailing_quote_followed_by_non_quote(self):
        _, rows = self._run_processor([b'"abc"', b",def\n"], escape_formulas=False)
        assert rows == 1

    def test_raw_quoted_field_with_trigger_and_unquoted_bare_cr(self):
        _, rows = self._run_processor([b'"=x"\r"y"\n'], escape_formulas=False)
        assert rows == 2

    def test_raw_unquoted_mid_field_to_chunk_end(self):
        _, rows = self._run_processor([b"hdr\n", b"a", b'"b,c\n'], escape_formulas=False)
        assert rows == 2

    def test_raw_empty_field_and_cr_leading_line(self):
        _, rows = self._run_processor([b'"x"', b"\r\n,a\n"], escape_formulas=False)
        assert rows == 2

    def test_wellformed_random_csv_matches_oracle_at_every_chunk_size(self):
        rng = random.Random(20261215)
        plain = ["a", "bb", "cell", "", "=cmd", "+1", "-2", "@sum", "\tx"]
        tricky = ["x,y", 'a"b', "p\rq", "p\nq", "p\r\nq", "=cmd|calc", "\te", "\r=z", "+1", "-2", "@f"]
        for _ in range(200):
            rows = []
            for _ in range(rng.randint(1, 6)):
                fields = []
                for _ in range(rng.randint(1, 4)):
                    if rng.random() < 0.5:
                        fields.append(rng.choice(plain))
                    else:
                        inner = rng.choice(tricky)
                        fields.append('"' + inner.replace('"', '""') + '"')
                rows.append(",".join(fields))
            sep = rng.choice(["\n", "\r\n", "\r"])
            body = (sep.join(rows) + (sep if rng.random() < 0.5 else "")).encode("utf-8")
            expected_raw_rows = self._oracle_raw_rows(body)
            expected_esc = self._oracle_escaped(body)
            for size in (1, 2, 7, 64):
                chunks = [body[i : i + size] for i in range(0, len(body), size)]
                _, raw_rows = self._run_processor(chunks, escape_formulas=False)
                assert raw_rows == expected_raw_rows, f"raw size={size}: {body!r}"
                escaped, esc_rows = self._run_processor(chunks, escape_formulas=True)
                assert esc_rows == len(expected_esc), f"esc rows size={size}: {body!r}"
                with StringIO(escaped.decode("utf-8"), newline="") as handle:
                    assert list(csv.reader(handle)) == expected_esc, f"esc size={size}: {body!r}"


class TestSpreadsheetSafeExport:
    """The opt-in spreadsheet-safe export, and the raw default it must not disturb."""

    async def test_safe_export_neutralises_every_formula_trigger_cell(self, tmp_path):
        """``escape_formulas=True`` leaves no cell opening with a formula trigger."""
        path = str(tmp_path / "safe.csv")
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[FORMULA_TRIGGER_ROW]),
            path,
            escape_formulas=True,
        )
        rows = _csv_rows(payload["file_path"])
        offenders = [cell for row in rows for cell in row if cell and cell[0] in FORMULA_TRIGGERS]
        assert offenders == [], f"formula-trigger cells survived the safe export: {offenders}"
        # Neutralised, not dropped, and the record structure survives: a CR
        # inside a quoted field has to stay inside that field.
        assert all(len(row) == 4 for row in rows), rows
        assert rows[1][1] == "'=cmd|' /C calc'!A0"
        assert rows[2][1] == "'-2+3+cmd|' /C calc'!A0"
        assert rows[3][1] == "'@SUM(1+1)"
        assert rows[4][1] == "'+1"
        assert rows[5][1] == "'\t=cmd|' /C calc'!A0"
        assert rows[6][1] == "'\r=cmd|' /C calc'!A0"
        assert rows[7][1] == "example.com"
        assert payload["size"] == os.path.getsize(payload["file_path"])
        # The whole body fit the preview, so growing the cells must not make the
        # payload claim the preview was cut short.
        assert payload["preview"]["truncated"] is False

    async def test_raw_export_stays_byte_identical_by_default(self, tmp_path):
        """The default export is the upstream body, byte for byte."""
        path = str(tmp_path / "raw.csv")
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[FORMULA_TRIGGER_ROW]), path
        )
        assert Path(path).read_bytes() == FORMULA_TRIGGER_ROW.encode()
        assert payload["size"] == len(FORMULA_TRIGGER_ROW.encode())

    async def test_safe_export_refuses_a_record_whose_opening_quote_straddles_a_chunk(self, tmp_path):
        """The documented ceiling holds at the production read size, not only in the scanner.

        The quoted field's opening quote pair lands on the 64 KiB read boundary,
        so the first chunk ends one quote into the field. A scanner that guesses
        the pairing from chunk text closes the field there, reads the 26,000
        embedded newlines as record breaks, and rewrites a 1.12 M-character
        record it was built to refuse - after ``csv.reader`` materialised it.
        """
        field0 = "A" * 65533
        field1 = '"""' + "a\n" * 26_000 + '"'
        rest = ",".join("b" * 100_000 for _ in range(10))
        body = f"{field0},{field1},{rest}\n"
        assert len(body) > stream._FORMULA_ESCAPE_MAX_LINE_CHARS
        path = str(tmp_path / "safe.csv")
        with pytest.raises(logs_module.DownloadTooLargeError) as exc_info:
            await logs_module.write_stream_to_tempfile(
                _FakeResponse("https://x/f.csv", chunks=[body]), path, escape_formulas=True
            )
        assert "record over" in str(exc_info.value)
        assert not os.path.exists(path + ".escaped"), "a staged copy outlived the refusal"

    async def test_setting_selects_the_safe_export_for_an_ordinary_download(self, tmp_path, monkeypatch):
        """The opt-in is reachable from the environment, not only from a caller."""
        monkeypatch.setenv("NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS", "true")
        path = str(tmp_path / "safe.csv")
        await logs_module.write_stream_to_tempfile(_FakeResponse("https://x/f.csv", chunks=[FORMULA_TRIGGER_ROW]), path)
        cells = _csv_cells(path)
        assert [cell for cell in cells if cell and cell[0] in FORMULA_TRIGGERS] == []
        assert "'=cmd|' /C calc'!A0" in cells

    async def test_safe_export_keeps_the_bytes_the_stream_never_decoded(self, tmp_path):
        """An undecodable byte round-trips instead of failing a finished download."""
        path = str(tmp_path / "safe.csv")
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[b'"domain","device"\n"=\xffbroken","laptop"\n']),
            path,
            escape_formulas=True,
        )
        written = Path(payload["file_path"]).read_bytes()
        assert b"\xff" in written, "the safe pass dropped a byte it could not decode"
        assert b"'=" in written
        assert not os.path.exists(payload["file_path"] + ".escaped")

    async def test_safe_export_refuses_a_line_over_the_escape_ceiling(self, tmp_path):
        """One record over the ceiling fails the pass and leaves no staged copy."""
        body = '"' + "a" * (stream._FORMULA_ESCAPE_MAX_LINE_CHARS + 8) + '"\n'
        path = str(tmp_path / "huge-line.csv")
        with pytest.raises(stream.DownloadTooLargeError) as exc_info:
            await logs_module.write_stream_to_tempfile(
                _FakeResponse("https://x/f.csv", chunks=[body]), path, escape_formulas=True
            )
        assert "record over" in str(exc_info.value)
        assert not os.path.exists(path + ".escaped")

    async def test_safe_export_refuses_a_field_over_the_csv_reader_limit(self, tmp_path):
        """A field the csv reader cannot parse fails the pass, not the whole download silently."""
        body = '"' + "a" * 200_000 + '"\n'
        path = str(tmp_path / "huge-field.csv")
        with pytest.raises(stream.DownloadTooLargeError) as exc_info:
            await logs_module.write_stream_to_tempfile(
                _FakeResponse("https://x/f.csv", chunks=[body]), path, escape_formulas=True
            )
        assert "csv reader" in str(exc_info.value)
        assert not os.path.exists(path + ".escaped")

    async def test_safe_export_refuses_a_record_over_the_escape_ceiling(self, tmp_path):
        """Embedded breaks keep every line short; the record they form is still refused."""
        field = "x" * 50_000 + "\n" + "y" * 50_000  # under the csv reader's field limit
        body = ",".join(f'"{field}"' for _ in range(11)) + "\n"  # one record over the ceiling
        path = str(tmp_path / "huge-record.csv")
        with pytest.raises(stream.DownloadTooLargeError) as exc_info:
            await logs_module.write_stream_to_tempfile(
                _FakeResponse("https://x/f.csv", chunks=[body]), path, escape_formulas=True
            )
        assert "record over" in str(exc_info.value)
        assert not os.path.exists(path + ".escaped")

    async def test_safe_export_refuses_a_body_whose_escaped_copy_exceeds_the_cap(self, tmp_path, monkeypatch):
        """The raw body fits; the rewritten file does not, so the pass fails and cleans up."""
        monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "4")
        path = str(tmp_path / "budget.csv")
        with pytest.raises(stream.DownloadTooLargeError) as exc_info:
            await logs_module.write_stream_to_tempfile(
                _FakeResponse("https://x/f.csv", chunks=[b"=a\n"]), path, escape_formulas=True
            )
        assert "Rewritten CSV exceeds" in str(exc_info.value)
        assert not os.path.exists(path + ".escaped")

    async def test_safe_export_writes_one_0600_file_with_no_escaped_staging_copy(self, tmp_path):
        """Single-pass escaping writes directly to the single 0600 output file."""
        path = str(tmp_path / "single.csv")
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[b'hdr,val\r\n1,"line1\r\nline2"\r\n2,"=SUM(1)"\r\n']),
            path,
            escape_formulas=True,
        )
        assert os.listdir(tmp_path) == ["single.csv"]
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert payload["row_count"] == 3
        assert _csv_rows(path) == [["hdr", "val"], ["1", "line1\r\nline2"], ["2", "'=SUM(1)"]]

    async def test_safe_export_handles_empty_bom_only_stream(self, tmp_path):
        path = str(tmp_path / "bom-only.csv")
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[b"\xef\xbb\xbf"]),
            path,
            escape_formulas=True,
        )
        assert payload["size"] == 0
        assert payload["row_count"] == 0
        assert Path(path).read_bytes() == b""

    async def test_safe_export_refuses_inline_without_csv_reader(self, tmp_path):
        """Oversized records fail inline during streaming without loading the body."""
        body = '"' + "a" * (stream._FORMULA_ESCAPE_MAX_LINE_CHARS + 8) + '"\n'
        path = str(tmp_path / "early.csv")
        with pytest.raises(stream.DownloadTooLargeError, match="record over"):
            await logs_module.write_stream_to_tempfile(
                _FakeResponse("https://x/f.csv", chunks=[body]), path, escape_formulas=True
            )
        assert not os.path.exists(path + ".escaped")

    async def test_safe_export_accepts_a_cr_delimited_body_larger_than_the_chunk(self, tmp_path):
        """CR ends a record for csv, so the guard has to end a line there too."""
        rows = ['"2026-12-13T01:00:00Z","=cmd|calc","dev"' for _ in range(60_000)]
        body = "\r".join(rows) + "\r"  # over 2 MiB, CR-delimited throughout
        path = str(tmp_path / "cr.csv")
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[body]), path, escape_formulas=True
        )
        parsed = _csv_rows(payload["file_path"])
        assert len(parsed) == 60_000
        assert payload["row_count"] == 60_000
        assert parsed[0][1] == "'=cmd|calc"
        assert [cell for row in parsed for cell in row if cell and cell[0] in FORMULA_TRIGGERS] == []

    async def test_safe_export_drops_a_leading_bom_that_would_mask_a_trigger(self, tmp_path):
        """A BOM ahead of a trigger cell hides it from the escape and survives import.

        Spreadsheet software strips the BOM on open and evaluates the cell
        anyway, and the BOM also moves the first field's opening quote off the
        field start ``csv`` quoting depends on.
        """
        body = b"\xef\xbb\xbf=cmd|calc,x\n"
        path = str(tmp_path / "bom.csv")
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[body]), path, escape_formulas=True
        )
        written = Path(payload["file_path"]).read_bytes()
        assert not written.startswith(b"\xef\xbb\xbf"), written
        assert _csv_rows(payload["file_path"])[0][0] == "'=cmd|calc", written

    async def test_a_mid_field_quote_in_a_large_body_is_not_read_as_one_record(self, tmp_path):
        """A quote inside an unquoted field is data for ``csv``; the scan must agree.

        A body over the record ceiling made of short rows each carrying one
        quote used to be scanned as a single unterminated field and refused.
        """
        body = "".join(f'a"b,row{index}\n' for index in range(120_000))
        assert len(body) > stream._FORMULA_ESCAPE_MAX_LINE_CHARS
        path = str(tmp_path / "quotes.csv")
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[body]), path, escape_formulas=True
        )
        rows = _csv_rows(payload["file_path"])
        assert len(rows) == 120_000, f"{len(rows)} rows survived"
        assert rows[0][0] == 'a"b'

    async def test_an_unparsable_escape_flag_fails_before_any_byte_is_streamed(self, tmp_path, monkeypatch):
        """The mode is resolved with the cap, not after a body has landed on disk."""
        monkeypatch.setenv("NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS", "maybe")
        path = str(tmp_path / "flag.csv")
        with pytest.raises(ConfigurationError):
            await logs_module.write_stream_to_tempfile(_FakeResponse("https://x/f.csv", chunks=[b"a,b\n"]), path)
        assert not os.path.exists(path)

    async def test_the_single_output_file_is_charged_to_the_in_flight_byte_budget(self, tmp_path):
        """Single-pass escaping writes one file, so peak budget charge equals final size."""
        raw = FORMULA_TRIGGER_ROW.encode()
        charged: list[int] = []
        path = str(tmp_path / "safe.csv")
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[raw]),
            path,
            account_bytes=charged.append,
            escape_formulas=True,
        )
        final = payload["size"]
        assert max(charged) == final, charged
        assert charged[-1] == final, charged
        assert not os.path.exists(path + ".escaped")

    async def test_safe_export_without_account_bytes_succeeds(self, tmp_path):
        path = str(tmp_path / "safe-no-acct.csv")
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[b"=a,b\r\n"]),
            path,
            account_bytes=None,
            escape_formulas=True,
        )
        assert payload["size"] == 7
        assert payload["row_count"] == 1

    async def test_an_aggregate_refusal_during_the_rewrite_leaves_the_raw_file(self, tmp_path):
        """A budget refusal mid-rewrite publishes nothing and stages nothing."""
        raw = FORMULA_TRIGGER_ROW.encode()

        def account(total_bytes: int) -> None:
            if total_bytes > len(raw):
                raise retention.DownloadBudgetExceededError("the aggregate budget is full")

        path = str(tmp_path / "safe.csv")
        with pytest.raises(retention.DownloadBudgetExceededError):
            await logs_module.write_stream_to_tempfile(
                _FakeResponse("https://x/f.csv", chunks=[raw]),
                path,
                account_bytes=account,
                escape_formulas=True,
            )
        assert os.path.exists(path), "the raw download must survive a refusal in the safe pass"
        assert not os.path.exists(path + ".escaped")
