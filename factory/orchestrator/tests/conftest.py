"""Validate runs a bare `pytest` from the repo root, which does not put the root on
sys.path; the package is `factory.orchestrator`, imported from there."""

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[3])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
