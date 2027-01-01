"""Tests for rooms/room-gh-app-token.sh (homelab#4394): a room prints the handoff token the host
caches, and nothing else."""

import os
import subprocess
import time
from pathlib import Path

import pytest

ROOM_SCRIPT = Path(__file__).resolve().parent.parent / "room-gh-app-token.sh"


def room(tmp_path, *args, token="ghs_handoff\n", minutes=40):
    run_dir = tmp_path / "gh-app"
    run_dir.mkdir(exist_ok=True)
    if token is not None:
        (run_dir / "handoff-token").write_text(token)
    if minutes is not None:
        (run_dir / "handoff_expires_at").write_text(f"{int(time.time()) + minutes * 60}\n")
    env = {**os.environ, "ROOM_GH_APP_DIR": str(run_dir)}
    return subprocess.run([str(ROOM_SCRIPT), *args], env=env, capture_output=True, text=True, check=False)


def test_a_room_prints_the_cached_handoff_token(tmp_path):
    done = room(tmp_path, "handoff")
    assert done.returncode == 0 and done.stdout == "ghs_handoff\n" and done.stderr == ""


@pytest.mark.parametrize("token,minutes", [
    (None, 40),         # the host has cached none
    ("", 40),           # an empty file
    ("ghs_handoff\n", None),  # no expiry beside it
    ("ghs_handoff\n", 2),     # running out before agent-docs-pr.sh would be done
    ("ghs_handoff\n", -5),    # expired
])
def test_a_room_refuses_a_missing_or_expiring_handoff_token(tmp_path, token, minutes):
    done = room(tmp_path, "handoff", token=token, minutes=minutes)
    assert done.returncode == 1 and done.stdout == ""
    assert "gh-app-token refresh" in done.stderr


@pytest.mark.parametrize("verb", [[], ["refresh"], ["mint"], ["narrow"], ["status"]])
def test_a_room_has_no_other_verb(tmp_path, verb):
    done = room(tmp_path, *verb)
    assert done.returncode == 2 and done.stdout == ""
