"""PyInstaller entry point (single-file builds)."""

import sys

from nternal.cli import main

if __name__ == "__main__":
    sys.exit(main())
