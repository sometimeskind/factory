"""Tests for rooms/daemon/daemon-report.sh (homelab#4777): what it pushes for the lobby daemon.

The alert reads one number, so these check that number: 1 only when the user unit is active and
the daemon's container runs, 0 for anything else, a podman that fails included. systemctl, podman
and curl are fakes, first on PATH; the fake curl keeps what it was given.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "daemon/daemon-report.sh"

# Each fake answers only the call the script should make; any other call fails.
SYSTEMCTL = """#!/bin/sh
[ "$*" = "--user is-active --quiet agent-matrix.service" ] || exit 64
exit "$FAKE_UNIT_RC"
"""
PODMAN = """#!/bin/sh
[ "$1 $2" = "container inspect" ] || exit 64
for last; do :; done
[ "$last" = agent-matrix-daemon ] || exit 64
[ -z "$FAKE_RUNNING" ] || echo "$FAKE_RUNNING"
exit "$FAKE_PODMAN_RC"
"""
CURL = """#!/bin/sh
cat > "$FAKE_OUT/body"
printf '%s\\n' "$@" > "$FAKE_OUT/args"
exit "$FAKE_CURL_RC"
"""


def report(tmp_path, unit_rc=0, running="true", podman_rc=0, curl_rc=0):
    """Run the reporter; returns the process, the pushed value and curl's arguments."""
    fakes = tmp_path / "bin"
    fakes.mkdir()
    for name, text in (("systemctl", SYSTEMCTL), ("podman", PODMAN), ("curl", CURL)):
        path = fakes / name
        path.write_text(text)
        path.chmod(0o755)
    res = subprocess.run(
        ["sh", str(SCRIPT)],
        env={
            **os.environ,
            "PATH": f"{fakes}:{os.environ['PATH']}",
            "ROOMS_PUSHGATEWAY": "https://push.example",
            "FAKE_OUT": str(tmp_path),
            "FAKE_UNIT_RC": str(unit_rc),
            "FAKE_RUNNING": running,
            "FAKE_PODMAN_RC": str(podman_rc),
            "FAKE_CURL_RC": str(curl_rc),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    body = (tmp_path / "body").read_text()
    values = re.findall(r"^rooms_daemon_up (\S+)$", body, re.MULTILINE)
    assert len(values) == 1, body
    assert body.endswith("\n")  # the Pushgateway refuses a body whose last line has no newline
    return res, values[0], (tmp_path / "args").read_text().splitlines()


def test_up_when_the_unit_and_the_container_run(tmp_path):
    res, value, args = report(tmp_path)
    assert value == "1"
    assert res.returncode == 0
    assert res.stderr == ""
    assert args[-1] == "https://push.example/metrics/job/rooms-daemon"


@pytest.mark.parametrize(
    ("state", "names"),
    [
        pytest.param({"unit_rc": 3}, "agent-matrix.service", id="unit-stopped"),
        pytest.param({"running": "false"}, "agent-matrix-daemon", id="container-stopped"),
        pytest.param(
            {"running": "", "podman_rc": 125}, "agent-matrix-daemon", id="container-missing"
        ),
        pytest.param({"running": ""}, "agent-matrix-daemon", id="podman-says-nothing"),
        pytest.param(
            {"unit_rc": 3, "running": "", "podman_rc": 125}, "agent-matrix.service", id="both"
        ),
    ],
)
def test_down_is_pushed_and_named(tmp_path, state, names):
    res, value, _ = report(tmp_path, **state)
    assert value == "0"
    # The state was reported, so the timer's own unit does not fail.
    assert res.returncode == 0
    assert names in res.stderr


def test_a_failed_push_fails_the_run(tmp_path):
    res, _, args = report(tmp_path, curl_rc=22)
    assert res.returncode == 1
    assert "push failed" in res.stderr
    # Without --fail, curl exits 0 on a push the gateway refused.
    assert any(re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*|--fail", a) for a in args)

