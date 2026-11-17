"""Locate mutable state independently of the source checkout."""

import os
from pathlib import Path


def state_home() -> Path:
    configured = os.environ.get("AGENT_HOME")
    return Path(configured).expanduser() if configured else Path(__file__).resolve().parents[1] / "local-state"
