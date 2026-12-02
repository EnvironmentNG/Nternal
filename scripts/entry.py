"""PyInstaller entry point (single-file builds)."""

import os
import sys

# A --windowed Windows build has no console, so sys.stdout/sys.stderr are None.
# Printing and logging would then fail; give them a harmless sink instead.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

from nternal.cli import main

if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:  # windowed builds have no console to show this
        if os.name == "nt":
            try:
                import ctypes

                ctypes.windll.user32.MessageBoxW(
                    None,
                    f"Nternal could not start.\n\n{exc}",
                    "Nternal",
                    0x10,  # MB_ICONERROR
                )
            except Exception:
                pass
        raise
    sys.exit(code)
