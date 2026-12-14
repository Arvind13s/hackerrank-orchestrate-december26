"""Pytest configuration ensuring flat imports from code/ without `from code.x`."""
from __future__ import annotations

import os
import sys
from pathlib import Path

# Tests must never read the participant's real .env or spend money on a provider.
os.environ["LLM_DISABLE_ENV_FILE"] = "1"

CODE_ROOT = Path(__file__).resolve().parents[1]
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))
