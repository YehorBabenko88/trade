"""Research commands are source tools, separate from the installed Math SDK.

Make their explicit tests independent of which other tests were collected
first. Do not add python/ here: SDK tests must still exercise the wheel.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
os.environ.setdefault("AUDIT_PACE", "0")          # a busy machine must not stop the tests
