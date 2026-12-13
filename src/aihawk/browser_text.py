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
    kernel32.GlobalSize.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalSize.restype = ctypes.c_size_t
    kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)

    unicode_text = 13  # CF_UNICODETEXT
    memory_formats = {1, 4, 5, 6, 7, 8, 11, 12, unicode_text, 15, 16, 17}  # HGLOBAL, excluding native GDI handles
    # EmptyClipboard needs a real owner for SetClipboardData. A message-only window stays offscreen.
    owner = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, wintypes.HWND(-3), None, None, None)
    if not owner:
        yield False
        return

    def snapshot() -> dict[int, bytes] | None:
        saved = {}
        kind = 0
        while kind := user32.EnumClipboardFormats(kind):
            # Registered formats such as HTML and RTF normally also store bytes in an HGLOBAL.
            if kind not in memory_formats and kind < 0xC000:
                return None
            handle = user32.GetClipboardData(kind)
            size = kernel32.GlobalSize(handle) if handle else 0
            if not size or not (pointer := kernel32.GlobalLock(handle)):
                return None
            try:
                saved[kind] = ctypes.string_at(pointer, size)
            finally:
                kernel32.GlobalUnlock(handle)
        return saved

    def write(contents: dict[int, bytes]) -> bool:
        handles = {}
        try:
            for kind, data in contents.items():
                handle = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
                if not handle:
                    return False
                handles[kind] = handle
                if not (pointer := kernel32.GlobalLock(handle)):
                    return False
                ctypes.memmove(pointer, data, len(data))
                kernel32.GlobalUnlock(handle)
            if not user32.EmptyClipboard():
                return False
            for kind in contents:
                if not user32.SetClipboardData(kind, handles[kind]):
                    return False
                del handles[kind]  # Windows now owns the handle.
            return True
        finally:
            for handle in handles.values():
                kernel32.GlobalFree(handle)

    borrowed = False
    before: dict[int, bytes] = {}
    sequence = None
    try:
        if user32.OpenClipboard(owner):
            try:
                saved = snapshot()
                if saved is not None:
                    before = saved
                    borrowed = write({unicode_text: text.encode("utf-16-le") + b"\0\0"})
                    if not borrowed:
                        write(before)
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
            user32.DestroyWindow(owner)
