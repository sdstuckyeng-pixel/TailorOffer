"""Paste application text through the Windows clipboard and restore its previous contents."""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes


@contextmanager
def temporary_clipboard(text: str) -> Iterator[bool]:
    """Lend the clipboard to one paste. Leave unsupported formats and later user copies alone."""
    if sys.platform != "win32":
        yield False
        return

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
