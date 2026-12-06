"""Runtime configuration, read from the environment with safe defaults.

All timing values are in seconds. The defaults are the specification values
(YELLOW 5s, ALL_RED 2s); tests override them with small values through the
same variables so the engine can be exercised quickly.
"""

from __future__ import annotations

import os


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


GREEN_SECONDS = _float("GREEN_SECONDS", 20.0)
YELLOW_SECONDS = _float("YELLOW_SECONDS", 5.0)
ALL_RED_SECONDS = _float("ALL_RED_SECONDS", 2.0)
MANUAL_OVERRIDE_TTL_SECONDS = _float("MANUAL_OVERRIDE_TTL_SECONDS", 120.0)
COMMAND_TIMEOUT_SECONDS = _float("COMMAND_TIMEOUT_SECONDS", 2.0)
STARVATION_WAIT_SECONDS = _float("STARVATION_WAIT_SECONDS", 60.0)
STARVATION_BONUS = _float("STARVATION_BONUS", 50.0)
DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./factory_interlock.db")
FRONTEND_ORIGIN = os.environ.get("FRONTEND_ORIGIN", "http://localhost:5173")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = _int("PORT", 8000)


def _str_list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


# Extra CORS origins (comma-separated), e.g. a VS Code dev-tunnel URL such as
# https://ktnpf28r-4173.asse.devtunnels.ms — needed when the console is opened
# through a tunnel instead of localhost, because the browser then sends the
# tunnel origin and preflights from any other origin are rejected with 400.
CORS_ORIGINS = _str_list("CORS_ORIGINS")
