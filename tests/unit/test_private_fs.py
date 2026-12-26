"""Guards the shared private-file open's mode and descriptor-lifetime contract (issue #804 review).

SPDX-License-Identifier: MIT

Text modes ``"w"``/``"a"`` and binary modes ``"wb"``/``"ab"`` are supported: the
flag chosen at ``os.open`` level must match the mode handed to ``open()``.
Any other mode would silently truncate (or fail after the file had been
created), so it is refused before the path is touched.
"""

import errno
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import pytest

from nextdns_mcp import private_fs
from nextdns_mcp.private_fs import open_private_binary, open_private_file, open_private_reader


@pytest.mark.parametrize("mode", ["r", "r+", "a+", "x", "rb", "w+", ""])
def test_unsupported_modes_are_refused_before_touching_the_file(tmp_path, mode: str):
    with pytest.raises(ValueError, match="supports only"):
        open_private_file(tmp_path / "artifact.jsonl", mode)  # type: ignore[call-overload]
    assert not (tmp_path / "artifact.jsonl").exists()


def test_an_unsupported_mode_does_not_truncate_an_existing_file(tmp_path):
    path = tmp_path / "artifact.jsonl"
    path.write_text("keep me\n", encoding="utf-8")
    with pytest.raises(ValueError, match="supports only"):
        open_private_file(path, "r+")  # type: ignore[call-overload]
    assert path.read_text(encoding="utf-8") == "keep me\n"


def test_a_failed_mode_change_does_not_truncate_an_existing_file(tmp_path, monkeypatch):
    """Truncation happens only after 0600 is established, not in the open flags."""

    def boom(fd: int, mode: int) -> None:
        raise PermissionError("not ours")

    monkeypatch.setattr(os, "fchmod", boom)
    path = tmp_path / "artifact.jsonl"
    path.write_text("keep me\n", encoding="utf-8")
    with pytest.raises(PermissionError):
        open_private_file(path, "w")
    assert path.read_text(encoding="utf-8") == "keep me\n"


def test_both_supported_modes_are_still_private(tmp_path):
    path = tmp_path / "artifact.jsonl"
    with open_private_file(path, "w") as fh:
        fh.write("one\n")
    with open_private_file(path, "a") as fh:
        fh.write("two\n")
    assert path.read_text(encoding="utf-8") == "one\ntwo\n"
    assert os.stat(path).st_mode & 0o777 == 0o600


def test_binary_modes_are_still_private(tmp_path):
    path = tmp_path / "artifact.bin"
    with open_private_file(path, "wb") as fh:
        fh.write(b"one\n")
    with open_private_file(path, "ab") as fh:
        fh.write(b"two\n")
    assert path.read_bytes() == b"one\ntwo\n"
    assert os.stat(path).st_mode & 0o777 == 0o600


def _track_opened_fds(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    opened: list[int] = []
    real_open = os.open

    def tracking_open(*args: Any, **kwargs: Any) -> int:
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    monkeypatch.setattr(os, "open", tracking_open)
    return opened


def _assert_all_closed(fds: list[int]) -> None:
    assert fds, "the opener never reached os.open"
    for fd in fds:
        with pytest.raises(OSError) as exc:
            os.fstat(fd)
        assert exc.value.errno == errno.EBADF


@pytest.mark.parametrize(("mode", "step"), [("w", "fchmod"), ("a", "fchmod"), ("w", "ftruncate")])
def test_a_base_exception_during_write_setup_closes_the_descriptor(
    tmp_path, monkeypatch: pytest.MonkeyPatch, mode: Literal["w", "a"], step: str
):
    opened = _track_opened_fds(monkeypatch)

    def interrupt(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(os, step, interrupt)
    with pytest.raises(KeyboardInterrupt):
        open_private_file(tmp_path / "artifact.jsonl", mode)
    _assert_all_closed(opened)


def test_a_base_exception_during_read_validation_closes_the_descriptor(tmp_path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "calls.jsonl"
    path.write_text('{"tool": "ok"}\n', encoding="utf-8")
    opened = _track_opened_fds(monkeypatch)

    def interrupt(fd: int) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(stat, "S_ISREG", interrupt)
    with pytest.raises(KeyboardInterrupt):
        open_private_reader(path)
    _assert_all_closed(opened)


def _track_closed_fds(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    closed: list[int] = []
    real_close = os.close

    def tracking_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "close", tracking_close)
    return closed


@pytest.mark.parametrize(
    ("opener", "open_flags"),
    [
        (lambda path: open_private_file(path, "w"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC),
        (lambda path: open_private_file(path, "a"), os.O_WRONLY | os.O_CREAT | os.O_APPEND),
        (open_private_reader, os.O_RDONLY),
        (open_private_binary, os.O_WRONLY | os.O_CREAT | os.O_EXCL),
    ],
    ids=["text-write", "text-append", "reader", "binary"],
)
def test_post_transfer_stream_failure_closes_the_descriptor_exactly_once(
    tmp_path, monkeypatch: pytest.MonkeyPatch, opener: Callable[[Path], object], open_flags: int
):
    path = tmp_path / "artifact.jsonl"
    if opener is open_private_reader:
        path.write_text('{"tool": "ok"}\n', encoding="utf-8")
    opened = _track_opened_fds(monkeypatch)
    closed = _track_closed_fds(monkeypatch)

    def failing_stream_open(target: Path, mode: str = "r", **kwargs: Any) -> object:
        # Match io.open: once the opener hands over the descriptor, a stream
        # construction failure closes it before propagating the error.
        fd = kwargs["opener"](target, open_flags)
        os.close(fd)
        raise MemoryError("stream construction failed")

    monkeypatch.setattr(private_fs, "open", failing_stream_open, raising=False)
    with pytest.raises(MemoryError, match="stream construction failed"):
        opener(path)
    _assert_all_closed(opened)
    assert closed.count(opened[0]) == 1


@pytest.mark.parametrize("opener", [open_private_file, open_private_reader], ids=["text-write", "reader"])
def test_real_stream_construction_failure_preserves_the_error_and_does_not_reclose(
    tmp_path, monkeypatch: pytest.MonkeyPatch, opener: Callable[[Path], object]
):
    path = tmp_path / "artifact.jsonl"
    path.write_text('{"tool": "ok"}\n', encoding="utf-8")
    opened = _track_opened_fds(monkeypatch)
    closed = _track_closed_fds(monkeypatch)
    real_open = open

    def unknown_codec_open(target: Path, mode: str = "r", **kwargs: Any) -> object:
        kwargs["encoding"] = "no-such-codec"
        return real_open(target, mode, **kwargs)

    monkeypatch.setattr(private_fs, "open", unknown_codec_open, raising=False)
    with pytest.raises(LookupError):
        opener(path)
    _assert_all_closed(opened)
    assert opened[0] not in closed


@pytest.mark.parametrize(
    "opener",
    [
        lambda path: open_private_file(path, "w"),
        lambda path: open_private_file(path, "a"),
        open_private_reader,
        open_private_binary,
    ],
    ids=["text-write", "text-append", "reader", "binary"],
)
def test_raw_descriptor_and_non_path_inputs_are_rejected_without_taking_ownership(
    tmp_path, opener: Callable[[Path], object]
):
    path = tmp_path / "artifact.jsonl"
    path.write_text("keep\n", encoding="utf-8")
    caller_fd = os.open(path, os.O_RDONLY)
    try:
        with pytest.raises(TypeError):
            opener(caller_fd)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            opener(None)  # type: ignore[arg-type]
        assert os.fstat(caller_fd).st_size == len("keep\n")
    finally:
        os.close(caller_fd)
    assert path.read_text(encoding="utf-8") == "keep\n"


def test_open_private_reader_reads_utf8_and_refuses_links_and_fifos(tmp_path):
    path = tmp_path / "calls.jsonl"
    path.write_text('{"tool": "ok"}\n', encoding="utf-8")
    with open_private_reader(path) as fh:
        assert fh.read() == '{"tool": "ok"}\n'

    link = tmp_path / "link.jsonl"
    link.symlink_to(path)
    with pytest.raises(OSError):
        open_private_reader(link)

    fifo = tmp_path / "calls.fifo"
    os.mkfifo(fifo)
    with pytest.raises(OSError):
        open_private_reader(fifo)


def test_open_private_binary_is_exclusive_and_0600(tmp_path, monkeypatch: pytest.MonkeyPatch):
    old_umask = os.umask(0o022)
    try:
        path = tmp_path / "download.csv"
        with open_private_binary(path) as fh:
            fh.write(b"host,reason\na.com,blocked\n")
    finally:
        os.umask(old_umask)
    assert path.read_bytes() == b"host,reason\na.com,blocked\n"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    with pytest.raises(FileExistsError):
        open_private_binary(path)
    assert path.read_bytes() == b"host,reason\na.com,blocked\n"

    dangling = tmp_path / "dangling.csv"
    dangling.symlink_to(tmp_path / "missing.csv")
    with pytest.raises(OSError):
        open_private_binary(dangling)
    assert not (tmp_path / "missing.csv").exists()

    fifo = tmp_path / "download.fifo"
    os.mkfifo(fifo)
    with pytest.raises(OSError):
        open_private_binary(fifo)


def test_open_private_binary_refuses_a_non_regular_file_before_chmod(tmp_path, monkeypatch: pytest.MonkeyPatch):
    opened = _track_opened_fds(monkeypatch)
    monkeypatch.setattr(stat, "S_ISREG", lambda mode: False)
    with pytest.raises(OSError) as exc:
        open_private_binary(tmp_path / "download.csv")
    assert exc.value.errno == errno.EINVAL
    _assert_all_closed(opened)
