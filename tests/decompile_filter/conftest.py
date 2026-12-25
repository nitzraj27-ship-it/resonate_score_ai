"""Make `src/` importable for tests in this folder without touching any
repo-root pytest/package configuration (other contract tasks own that).
"""

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
