"""Borrow the desktop clipboard for one form paste."""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from ctypes import wintypes


def clipboard_setup_issue() -> str:
    if not sys.platform.startswith("linux"):
        return ""
    # The bundled Firefox uses X11, including through XWayland on Ubuntu's Wayland desktop.
    if not os.environ.get("DISPLAY"):
        return "Pasting needs an X11 display. Start AIHawk from a terminal in your desktop session."
    if shutil.which("xclip") is None:
        return "Pasting needs xclip. On Ubuntu, install it with sudo apt install xclip."
    return ""


@contextmanager
def temporary_clipboard(text: str) -> Iterator[bool]:
    """Lend the clipboard to one paste. Leave unsupported formats and later user copies alone."""
    if sys.platform == "win32":
        with _windows_clipboard(text) as borrowed:
            yield borrowed
    elif sys.platform.startswith("linux"):
        with _x11_clipboard(text) as borrowed:
            yield borrowed
    else:
        yield False


_X11_METADATA = {b"TARGETS", b"TIMESTAMP", b"MULTIPLE", b"SAVE_TARGETS"}
_X11_TEXT = {b"UTF8_STRING", b"TEXT", b"STRING", b"COMPOUND_TEXT", b"text/plain", b"text/plain;charset=utf-8"}


@contextmanager
def _x11_clipboard(text: str) -> Iterator[bool]:
    command = ["xclip", "-selection", "clipboard"]
    paste = text.encode("utf-8")
    target = "UTF8_STRING"

    def read(kind: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([*command, "-out", "-target", kind], capture_output=True, timeout=1, check=False)

    def write(kind: str, data: bytes) -> None:
        # The background owner serves paste requests until something else takes the selection. Give it no output pipes.
        subprocess.run([*command, "-in", "-silent", "-target", kind], input=data, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=1, check=True)

    def targets(result: subprocess.CompletedProcess[bytes]) -> set[bytes]:
        return set(result.stdout.splitlines()) - _X11_METADATA

    def snapshot() -> tuple[str, bytes] | None:
        formats = read("TARGETS")
        kinds = targets(formats)
        if formats.returncode:
            return (target, b"") if b"target TARGETS not available" in formats.stderr else None
        if not kinds:
            return target, b""
        if len(kinds) > 1 and not kinds <= _X11_TEXT:
            # xclip can restore one payload. Leave rich selections with several distinct formats in place.
            return None
        preferred = (b"UTF8_STRING", b"text/plain;charset=utf-8", b"text/plain", b"STRING")
        kind = next(iter(kinds)) if len(kinds) == 1 else next((kind for kind in preferred if kind in kinds), b"")
        if not kind:
            return None
        original_kind = kind.decode("ascii")
        previous = read(original_kind)
        return None if previous.returncode else (original_kind, previous.stdout)

    before = None
    try:
        if before := snapshot():
            write(target, paste)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        before = None
    if before is None:
        yield False
        return

    try:
        ready = False
        with suppress(OSError, subprocess.SubprocessError):
            # xclip forks before taking requests. Verify that Firefox will get the answer before pressing paste.
            current = read(target)
            ready = current.returncode == 0 and current.stdout == paste
        yield ready
    finally:
        with suppress(OSError, subprocess.SubprocessError):
            # If another app copied something during the paste, leave that selection in place.
            formats = read("TARGETS")
            if formats.returncode == 0 and targets(formats) == {target.encode("ascii")}:
                current = read(target)
                if current.returncode == 0 and current.stdout == paste:
                    write(*before)


@contextmanager
def _windows_clipboard(text: str) -> Iterator[bool]:
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32  # type: ignore[attr-defined]
    ole32, gdi32 = ctypes.WinDLL("ole32"), ctypes.WinDLL("gdi32")
    user32.CreateWindowExW.argtypes = (
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    )
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = (wintypes.HWND,)
    user32.OpenClipboard.argtypes = (wintypes.HWND,)
    user32.GetClipboardOwner.restype = wintypes.HWND
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
    user32.SetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
    ole32.OleDuplicateData.argtypes = (wintypes.HANDLE, wintypes.WORD, wintypes.UINT)
    ole32.OleDuplicateData.restype = wintypes.HANDLE
    gdi32.DeleteObject.argtypes = (wintypes.HANDLE,)

    unicode_text = 13  # CF_UNICODETEXT
    memory_formats = {1, 4, 5, 6, 7, 8, 11, 12, unicode_text, 15, 16, 17}
    gdi_formats = {2, 9}  # CF_BITMAP and CF_PALETTE
    moveable = 0x0002  # GMEM_MOVEABLE
    # EmptyClipboard needs a real owner for SetClipboardData. A message-only window stays offscreen.
    owner = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, wintypes.HWND(-3), None, None, None)
    if not owner:
        yield False
        return

    def release(handles: dict[int, int]) -> None:
        for kind, handle in handles.items():
            if kind in gdi_formats:
                gdi32.DeleteObject(handle)
            else:
                kernel32.GlobalFree(handle)

    def snapshot() -> dict[int, int] | None:
        saved: dict[int, int] = {}
        kind = 0
        while kind := user32.EnumClipboardFormats(kind):
            # Registered formats such as HTML and RTF normally also store bytes in an HGLOBAL.
            if kind not in memory_formats and kind not in gdi_formats and kind < 0xC000:
                release(saved)
                return None
            handle = user32.GetClipboardData(kind)
            copy = ole32.OleDuplicateData(handle, kind, moveable) if handle else None
            if not copy:
                release(saved)
                return None
            saved[kind] = copy
        return saved

    def write(handles: dict[int, int]) -> bool:
        if not user32.EmptyClipboard():
            return False
        for kind, handle in list(handles.items()):
            if not user32.SetClipboardData(kind, handle):
                return False
            del handles[kind]  # Windows now owns the handle.
        return True

    def text_handle() -> int | None:
        data = text.encode("utf-16-le") + b"\0\0"
        handle = kernel32.GlobalAlloc(moveable, len(data))
        if not handle:
            return None
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            return None
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(handle)
        return handle

    borrowed = False
    before: dict[int, int] = {}
    sequence = None
    try:
        if user32.OpenClipboard(owner):
            try:
                saved = snapshot()
                if saved is not None:
                    before = saved
                    if handle := text_handle():
                        replacement = {unicode_text: handle}
                        try:
                            borrowed = write(replacement)
                            if not borrowed and user32.GetClipboardOwner() == owner:
                                write(before)
                        finally:
                            release(replacement)
            finally:
                user32.CloseClipboard()
            if borrowed:
                sequence = user32.GetClipboardSequenceNumber()
        yield borrowed
    finally:
        try:
            if borrowed and user32.OpenClipboard(owner):
                try:
                    if user32.GetClipboardOwner() == owner and user32.GetClipboardSequenceNumber() == sequence:
                        write(before)
                finally:
                    user32.CloseClipboard()
        finally:
            release(before)
            user32.DestroyWindow(owner)
