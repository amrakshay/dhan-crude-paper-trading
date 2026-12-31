"""Small jobs that differ between Windows and Mac: staying awake, and a window that cannot freeze the app."""
from __future__ import annotations

import os
import subprocess
import sys

AWAKE, KEEP = 0x00000001, 0x80000000              # Windows: ES_SYSTEM_REQUIRED, ES_CONTINUOUS
QUICK_EDIT, EXTENDED = 0x0040, 0x0080             # Windows console input modes


def steady_window():
    """Windows pauses a program while text is selected in its black window, so one stray click there would
    stop the alerts. Switch that off, and never fail on a letter the window cannot show."""
    for out in (sys.stdout, sys.stderr):
        if hasattr(out, "reconfigure"):
            out.reconfigure(errors="replace")
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32")
    k.GetStdHandle.restype = wintypes.HANDLE
    k.GetStdHandle.argtypes = [wintypes.DWORD]
    k.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    window, mode = k.GetStdHandle(0xFFFFFFF6), wintypes.DWORD()          # -10, the input side
    if k.GetConsoleMode(window, ctypes.byref(mode)):
        k.SetConsoleMode(window, (mode.value & ~QUICK_EDIT) | EXTENDED)


class Awake:
    """Keeps the computer from sleeping by itself. Closing the lid can still put it to sleep.

    Call it from one thread that keeps running: Windows forgets the request when that thread ends.
    """

    def __init__(self):
        self.on, self._mac = False, None

    def set(self, on: bool) -> bool:
        """True when this call changed something."""
        if on == self.on:
            return False
        self.on = on
        try:
            if sys.platform == "win32":
                import ctypes
                ctypes.WinDLL("kernel32").SetThreadExecutionState(ctypes.c_uint(KEEP | (AWAKE if on else 0)))
            elif sys.platform == "darwin":
                if on:
                    self._mac = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
                elif self._mac:
                    self._mac.terminate()
                    self._mac.wait(5)
        except (OSError, AttributeError, subprocess.SubprocessError):
            pass                                  # a nicety; the alerts do not depend on it
        return True
