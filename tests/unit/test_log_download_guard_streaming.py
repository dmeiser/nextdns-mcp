"""The log download streams to disk under a cap without stalling the event loop.

This part pins the write path: the body is streamed to disk under a total-size cap,
disk writes do not stall the loop, cancellation during a write is honoured, and the
shared address-vetting fakes and fixtures it builds on are the same ones
``test_log_download_guard.py`` pins. The tool lifecycle lives in
``test_log_download_guard_download.py``.

SPDX-License-Identifier: MIT
"""

import asyncio
import io
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Self, cast

import httpx
import pytest

from nextdns_mcp import client as client_module
from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.logs import preview, stream
from tests.unit._log_download_guard_support import (
    FakeClient as _FakeClient,
)
from tests.unit._log_download_guard_support import (
    FakeResponse as _FakeResponse,
)
from tests.unit._log_download_guard_support import (
    public_dns as _public_dns,  # noqa: F401  # autouse fake DNS for this module
)


class TestStreamingToDisk:
    """The CSV goes to disk; only a bounded preview is held for the caller."""

    async def test_the_file_is_written_and_only_a_preview_returned(self, tmp_path):
        path = str(tmp_path / "download.csv")
        rows = [f"host{n}.com,blocked\n" for n in range(60)]
        payload = await logs_module._write_stream_to_tempfile(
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
        payload = await logs_module._write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)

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
        payload = await logs_module._write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)

        expected_bytes = "".join(chunks).encode("utf-8")
        assert Path(path).read_bytes() == expected_bytes
        assert payload["row_count"] == logs_module.DOWNLOAD_PREVIEW_MAX_LINES + 1
        assert len(writes) == logs_module.DOWNLOAD_PREVIEW_MAX_LINES + 2
        assert writes[-2:] == [b"a" * 5 + b"b" * 5, b"c" * 3]
        assert b"".join(writes) == expected_bytes

    async def test_a_final_line_without_a_newline_is_counted(self, tmp_path):
        payload = await logs_module._write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["a\n", "b"]), str(tmp_path / "d.csv")
        )
        assert payload["row_count"] == 2
        assert payload["preview"]["truncated"] is False

    async def test_a_chunk_that_breaks_the_cap_stops_mid_stream(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "40")
        path = str(tmp_path / "download.csv")
        with pytest.raises(logs_module.DownloadTooLargeError, match="aborted after 30 bytes"):
            await logs_module._write_stream_to_tempfile(
                _FakeResponse("https://x/file.csv", chunks=["x" * 30, "y" * 30]), path
            )

    async def test_an_error_status_surfaces_as_an_http_error(self, tmp_path):
        with pytest.raises(httpx.HTTPStatusError):
            await logs_module._write_stream_to_tempfile(
                _FakeResponse("https://x/file.csv", status_code=503), str(tmp_path / "d.csv")
            )

    async def test_an_empty_chunk_is_skipped_not_counted(self, tmp_path):
        """A zero-length chunk from the stream is not a row and not written.

        httpx can yield an empty piece between packets; counting it would make the
        reported row count disagree with the file on disk.
        """
        path = str(tmp_path / "d.csv")
        payload = await logs_module._write_stream_to_tempfile(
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
        payload = await logs_module._write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["l1\nl2\nl3\nl4\nl5\n"]), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["line_count"] == 2
        assert payload["preview"]["text"] == "l1\nl2\n"
        assert payload["row_count"] == 5

    async def test_the_preview_stops_at_the_byte_cap(self, tmp_path, monkeypatch):
        """A line that would cross the byte cap is left out rather than truncated in half."""
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 8)
        payload = await logs_module._write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["abcdefgh\n"]), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["text"] == ""
        assert payload["preview"]["bytes"] == 0
        assert payload["row_count"] == 1
        assert payload["size"] == 9

    async def test_a_valid_line_before_an_oversized_unterminated_record_stays_in_the_preview(self, tmp_path):
        """Whole lines preceding an oversized tail belong to the preview, and the tail stays dropped.

        Chunk 1 ends with an unterminated record just past the byte cap; the
        overflow check must not mark the already-complete header line as
        dropped, or chunk 2's continuation of the oversized record resurfaces
        as a new record.
        """
        oversized = "x" * (logs_module.DOWNLOAD_PREVIEW_MAX_BYTES + 10)
        chunks = ["timestamp,domain\n" + oversized, "tail\nnext,line\n"]
        path = str(tmp_path / "d.csv")
        payload = await logs_module._write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)
        assert Path(path).read_text(encoding="utf-8") == "".join(chunks)
        assert payload["preview"]["text"] == "timestamp,domain\nnext,line\n"
        assert payload["preview"]["line_count"] == 2
        assert payload["row_count"] == 3

    async def test_the_preview_is_a_window_on_a_file_larger_than_both_caps(self, tmp_path):
        """Truncation is flagged against the file's size, not the preview's."""
        rows = ["x" * 200 + "\n" for _ in range(200)]
        payload = await logs_module._write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=rows), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["truncated"] is True
        assert payload["preview"]["bytes"] <= logs_module.DOWNLOAD_PREVIEW_MAX_BYTES
        assert payload["size"] > payload["preview"]["bytes"]

    async def test_an_unterminated_multibyte_record_drops_at_the_utf8_byte_cap(self, tmp_path, monkeypatch):
        """The carry cap counts UTF-8 bytes, not characters (PERF-8).

        Five 4-byte characters are 5 characters but 20 UTF-8 bytes: with a
        16-byte cap the record must be dropped as soon as its bytes cross 16,
        and its later tail must not resurface as a new record.
        """
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        raw = ("😀" * 5).encode("utf-8")
        chunks = [raw[:2], raw[2:], "tail\nreal,row\n"]
        path = str(tmp_path / "d.csv")
        payload = await logs_module._write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)
        assert Path(path).read_bytes() == b"".join(c.encode("utf-8") if isinstance(c, str) else c for c in chunks)
        assert payload["preview"]["text"] == "real,row\n"
        assert payload["row_count"] == 2

    async def test_an_under_cap_multibyte_record_split_mid_codepoint_previews_whole(self, tmp_path, monkeypatch):
        """A codepoint split across raw chunks buffers no empty fragment and joins whole."""
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        raw = "a,😀,b".encode()
        split = raw.index("😀".encode()) + 2
        payload = await logs_module._write_stream_to_tempfile(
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
        assert preview._previewable(carry, "first,") == ""
        assert preview._previewable(carry, "second") == ""
        assert carry.nbytes == len("first,second")
        assert preview._previewable(carry, "\nthird") == "first,second\n"
        assert carry.join() == "third"

    def test_account_preview_drops_multibyte_overflow_while_char_count_is_under_cap(self, monkeypatch):
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        lines: list[str] = []
        carry = preview.PreviewCarry()
        preview_bytes, dropping = stream._account_preview(lines, 0, carry, False, "😀" * 5)
        assert preview_bytes == 0
        assert dropping is True
        assert carry.nbytes == 0
        preview_bytes, dropping = stream._account_preview(lines, preview_bytes, carry, dropping, "tail\nreal,row\n")
        assert preview_bytes == len("real,row\n")
        assert dropping is False
        assert lines == ["real,row\n"]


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
                logs_module._write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)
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
            logs_module._write_stream_to_tempfile(_FakeResponse("https://x/f.csv", chunks=sink.chunks), path)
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
        owner_cm = client_module.api_client_owned(client_module.ApiClientOwner())
        owner_cm.__enter__()
        # A download without an owner is refused before it streams, so publish one.
        registry_cm = logs_module.downloads_owned()
        registry_cm.__enter__()

        loop = asyncio.get_running_loop()
        cancel_requested = threading.Event()
        loop_progress = threading.Event()
        watcher = _CancellationWatcher(sink, cancel_requested, loop_progress, loop)
        download = asyncio.create_task(logs_module._download_logs_to_tempfile("abc123"))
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
            registry_cm.__exit__(None, None, None)
            owner_cm.__exit__(None, None, None)

        assert watcher.loop_stayed_free, watcher.note
        assert created, "no temp directory was created, so the cleanup claim is unproven"
        assert not os.path.exists(created[0]), f"the cancelled download left {created[0]} behind"


@pytest.mark.asyncio
async def test_settle_task_raises_when_the_calling_task_is_missing(monkeypatch):
    """The uncancel guard must survive python -O: losing the calling task raises RuntimeError."""
    from types import SimpleNamespace

    task = asyncio.create_task(asyncio.sleep(10))
    try:
        await asyncio.sleep(0)
        task.cancel()
        module_asyncio = SimpleNamespace(
            shield=asyncio.shield,
            CancelledError=asyncio.CancelledError,
            current_task=lambda: None,
        )
        monkeypatch.setattr(stream, "asyncio", module_asyncio)

        with pytest.raises(RuntimeError, match="settle_task lost the calling task"):
            await stream.settle_task(task)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
