"""The Linux clipboard backend borrows the selection without discarding the user's data."""

from __future__ import annotations

from subprocess import CompletedProcess

import pytest

from aihawk import browser_text


@pytest.mark.parametrize("replace_during_paste", [False, True])
def test_x11_paste_restores_the_clipboard_unless_the_user_copied_again(
    monkeypatch: pytest.MonkeyPatch, replace_during_paste: bool,
) -> None:
    clipboard = {"image/png": b"\x89PNG dummy data"}

    def xclip(args: list[str], *, input: bytes | None = None, **_kwargs: object) -> CompletedProcess[bytes]:
        assert args[:3] == ["xclip", "-selection", "clipboard"]
        target = args[-1]
        if input is not None:
            clipboard.clear()
            clipboard[target] = input
        if target == "TARGETS":
            offered = "\n".join(["TARGETS", *clipboard]).encode()
            return CompletedProcess(args, 0, offered, b"")
        return CompletedProcess(args, 0, clipboard[target], b"")

    monkeypatch.setattr(browser_text.subprocess, "run", xclip)
    answer = "Résumé\nSecond line"
    with browser_text._x11_clipboard(answer) as ready:
        assert ready and clipboard == {"UTF8_STRING": answer.encode("utf-8")}
        if replace_during_paste:
            clipboard["UTF8_STRING"] = b"New copy"
    expected = {"UTF8_STRING": b"New copy"} if replace_during_paste else {"image/png": b"\x89PNG dummy data"}
    assert clipboard == expected


def test_x11_paste_leaves_rich_clipboard_formats_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    def xclip(args: list[str], **_kwargs: object) -> CompletedProcess[bytes]:
        assert args[-1] == "TARGETS"
        return CompletedProcess(args, 0, b"TARGETS\nUTF8_STRING\ntext/html\n", b"")

    monkeypatch.setattr(browser_text.subprocess, "run", xclip)
    with browser_text._x11_clipboard("answer") as ready:
        assert not ready
