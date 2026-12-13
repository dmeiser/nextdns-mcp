"""Guards the shared private-file open's mode contract (issue #804 review).

SPDX-License-Identifier: MIT

Text modes ``"w"``/``"a"`` and binary modes ``"wb"``/``"ab"`` are supported: the
flag chosen at ``os.open`` level must match the mode handed to ``os.fdopen``.
Any other mode would silently truncate through the ``else`` branch (or fail
after the file had been created), so it is refused before the path is touched.
"""

import os

import pytest

from nextdns_mcp.private_fs import open_private_file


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
