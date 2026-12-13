"""A browser window of the app brought in front of the others, found by the profile folder it runs with.

The browser server has no tool for this, and each window of a batch runs its own browser with its own profile folder
(csvrun.slot_profile), which its process is started with: the processes started with that folder are found, then their
window on the screen, which Windows is asked to show in front. Windows only lets the program in front move another window
there: a press of Alt first is the usual way past that rule. Nothing happens on another system.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def _same(path: str) -> str:
    return path.replace("/", "\\").rstrip("\\").lower()


def browser_pids(profile: Path) -> set[int]:
    """The processes started with this profile folder: the folder's full path, not a longer one beginning the same way
    (browser-profile is not browser-profile-slot1)."""
    import psutil

    wanted = re.compile(re.escape(_same(str(profile))) + r"(?![\w-])")
    found: set[int] = set()
    for process in psutil.process_iter(["pid", "cmdline"]):
        try:
            line = _same(" ".join(process.info.get("cmdline") or []))
        except Exception:  # noqa: BLE001, S112  A process gone or closed to us: not one of ours.
            continue
        if wanted.search(line):
            found.add(process.info["pid"])
    return found


def to_front(profile: Path) -> bool:
    """The visible window of the browser running with this profile folder, shown in front; whether one was found."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    pids = browser_pids(profile)
    if not pids:
        return False
    user32 = ctypes.windll.user32
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd: int, _: int) -> bool:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) > 0:
            found.append(hwnd)
        return True

    user32.EnumWindows(each, 0)
    if not found:
        return False
    hwnd = found[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE: a minimised window is opened again
    user32.keybd_event(0x12, 0, 0, 0)  # Alt down and up: Windows then lets this program change the window in front
    user32.keybd_event(0x12, 0, 2, 0)
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    return True
