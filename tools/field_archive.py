"""Compatibility entry point for the installable V1 field validator."""
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from radioinspector.field_archive import *  # noqa: F401,F403
from radioinspector.field_archive import main

if __name__ == "__main__":
    raise SystemExit(main())
