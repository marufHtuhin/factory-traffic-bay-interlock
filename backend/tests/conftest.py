"""Test configuration: tiny timings and an isolated database.

Environment variables are set here, at import time, BEFORE any app module
is imported — ``app.config`` reads them at module import, so ordering
matters. Tests therefore run the real engine with 0.05–0.3s phase
durations instead of the production 20s / 5s / 2s.
"""

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("GREEN_SECONDS", "0.3")
os.environ.setdefault("YELLOW_SECONDS", "0.1")
os.environ.setdefault("ALL_RED_SECONDS", "0.1")
os.environ.setdefault("MANUAL_OVERRIDE_TTL_SECONDS", "5")
os.environ.setdefault("COMMAND_TIMEOUT_SECONDS", "0.3")
os.environ.setdefault("STARVATION_WAIT_SECONDS", "60")
os.environ.setdefault("STARVATION_BONUS", "50")

_tmp = tempfile.TemporaryDirectory()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp.name}/test_interlock.db")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
