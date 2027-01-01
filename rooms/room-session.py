#!/usr/bin/env python3
"""room-session: a working room's session as a podman pod (homelab#3998, chunk 7 of homelab#3249).

One container per session, played from session-pod.yaml with `podman kube play`; the harness
(Claude Code, or agy, homelab#4823) runs in tmux inside it. Every call goes through
`podman` from outside the container. The calls a daemon needs (start, stop key, alive, list,
stop) use only podman, so they also work through the libpod socket (CONTAINER_HOST) from chunk
8's daemon container. These are host steps, because they read the host:

  build                   the image, from this directory, at the versions the Containerfile pins
  settings                copies the host's /etc/claude-code/managed-settings.json to the directory
                          every claude session mounts read-only (ROOM_MANAGED_DIR)
  access                  the shared podman secret room-access (the Grafana token and the board's
                          session token from op, the kubeconfig, and silhouette's when
                          ~/.kube/silhouette.yaml is there), the daemon's secret
                          agent-matrix (@pilot's as_token from op), the agy rooms' secret room-agy
                          (the rooms' Google login, when op has it, homelab#4823), and the container label
                          on the rooms' Claude login and on gh-app-token's directory
  build-daemon            the lobby daemon's image (homelab#4021), at the agent-matrix commit the
                          channel's install.sh pins, with this CLI and session-pod.yaml in it
  install-daemon          the daemon's volume, pod YAML and Quadlet unit; (re)starts it when its
                          image and secret exist. Holds a new YAML or unit back while the image is
                          not built from this directory's sources and agent-matrix pin (homelab#4878).
                          It needs the Matrix names (MATRIX_VARS)
  daemon-status           whether the running daemon has this directory's room-session (homelab#4223) and
                          agent-matrix pin (homelab#4772), and this directory the checkout's
                          (~/src/factory, homelab#4753): current, or the steps owed; exit 1 unless current
  cleanup [--days N]      exited pods, volumes of rooms stopped over N days ago, old images

  start ROOM --repo O/R [--harness claude] [--memory 1536Mi] [--daemon-volume V]
                          play the pod, then read the screen and answer the start dialogs; with
                          the daemon's volume, the room's rooms/ROOM directory of it is mounted
                          read-only at /rooms/ROOM/agent-matrix (agent-matrix's channel). With
                          --harness agy it only waits for the tmux session: what agy asks at its
                          start is answered by hand, in the session
  check-repo O/R          whether a room could clone the repo (homelab#4048): exit 0 when it can, 4 when
                          it doesn't exist or the room's credentials can't see it, 1 when that
                          could not be checked. start runs it too, before it makes the pod
  key ROOM [KEY...]       send keys to the session (default Escape: the stop key)
  type ROOM TEXT          type a line and Enter (built-ins such as /compact)
  alive ROOM              exit 0 when the pod runs and its tmux session exists
  list [--json]           rooms by the pod label homelab.room, and stopped rooms' volumes
  screen ROOM             print the session's screen
  brief ROOM              the room's issue in a line or two and its open board items, as Markdown,
                          read inside the room (room-brief.py); without an issue,
                          the urgent board items in a homelab room and nothing in another
  pr-state ROOM O/R N     a pull request's state, head commit and checks as one JSON object (homelab#4805),
                          read inside the room; agent-matrix's README defines it (Watched pull
                          requests)
  session-items           the board's open `session` items that are not deferred and wait on no
                          other, newest first, as a JSON list (homelab#4872): id, created, ticket,
                          summary, prompt and closes_on. Read in a pod of its own (queue-pod.yaml)
  may-start               whether the daemon may start a session from that list now: exit 0 when it
                          may, 4 when the factory is paused or one of its usage gates is closed, 1
                          when that could not be read. Read in such a pod too
  stop ROOM               remove the pod, keep the volume: a later start resumes
  ask-lobby               answer a loose lobby message (homelab#4520) with a Claude session on Haiku that
                          can only read issues and the board, in a pod of its own that is gone when
                          the call ends (lobby-pod.yaml). JSON on stdin and stdout, as agent-matrix's
                          README gives it (The lobby's agent); why a call failed is in LOBBY_LOG
  send ROOM TEXT          test channel only: drop a message into its inbox
  replies ROOM            test channel only: print its outbox

homelab's docs/pilot/README.md (Working-room sessions) says what a room can reach and why. The names
this public copy leaves out come from CONFIG, a file of NAME=value lines that homelab's bootstrap
installs: README.md beside this file.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from string import Template

HERE = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get("ROOM_CONFIG", Path.home() / ".config/room-session/config.env"))


def read_config(path):
    """CONFIG's lines into the environment, where a variable that is set already wins."""
    if path.is_file():
        for line in path.read_text().splitlines():
            name, eq, value = line.partition("=")
            if eq and not name.startswith("#"):
                os.environ.setdefault(name.strip(), value.strip())


read_config(CONFIG)
IMAGE = os.environ.get("ROOM_IMAGE", "localhost/room-session:latest")
LABEL = "homelab.room"
IMAGE_LABEL = "homelab.room.image"
SECRET = "room-access"
ROOM_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$")

# The lobby daemon (homelab#4021, chunk 8 of homelab#3249): its image, its secret and its volume. The volume is
# labelled homelab.room so the disk housekeeping keeps it, with a value no room can have, so list
# and cleanup pass it by. The image's label value keeps it out of cleanup's old-image sweep
# (label=homelab.room.image=1) and, by the key, out of the housekeeping's prune.
DAEMON_IMAGE = os.environ.get("ROOM_DAEMON_IMAGE", "localhost/agent-matrix-daemon:latest")
DAEMON_SECRET = "agent-matrix"
DAEMON_VOLUME_NAME = "agent-matrix"
DAEMON_LABEL_VALUE = "_daemon"
DAEMON_UNIT = "agent-matrix"
# kube play names the pod's one container <pod>-<container> (daemon/daemon-pod.yaml).
DAEMON_CONTAINER = "agent-matrix-daemon"
# What build-daemon bakes into the image from this directory, hashed into SOURCE_LABEL (homelab#4223): a
# merged change to room-session reaches new rooms only after a rebuild and a restart.
DAEMON_SOURCES = ("room-session.py", "session-pod.yaml", "lobby-pod.yaml", "queue-pod.yaml",
                  "agent-matrix-channel/requirements.txt", "daemon/Containerfile")
SOURCE_LABEL = "homelab.room.image.source"
# The agent-matrix commit the daemon and the room image install (homelab#4772). Not one of DAEMON_SOURCES:
# the daemon's build reads the pin from the file and doesn't copy it.
PIN_FILE = "agent-matrix-channel/install.sh"
PIN_LABEL = f"{IMAGE_LABEL}.agent-matrix"
# What puts a new daemon image live. install-daemon is one of the steps because it holds a new pod
# YAML back until the image is built for it (homelab#4878).
DAEMON_STEPS = ("room-session build-daemon, room-session install-daemon, "
                f"then systemctl --user restart {DAEMON_UNIT}")
# The Matrix server, the daemon's own user and the one user it obeys. Not in this public repo, and
# without a default: install-daemon refuses to go on without them.
MATRIX_VARS = ("ROOM_MATRIX_HOMESERVER", "ROOM_MATRIX_USER", "ROOM_MATRIX_OPERATOR")
AS_TOKEN_REF = os.environ.get("ROOM_AS_TOKEN_REF", "op://pilot-infra/matrix-bot-pilot/password")
QUADLET_DIR = Path.home() / ".config/containers/systemd"
PODMAN_SOCKET = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "podman/podman.sock"
# GitHub's owner/name. It goes into a URL, so no name is only dots: a path would lose it.
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*/(?!\.{1,2}$)[A-Za-z0-9_.-]+")
HARNESSES = ("claude", "agy")
# The rooms' Google login for agy (homelab#4823), apart from core's and the factory runs' (homelab#3410): two
# 1Password documents, in a secret that only an agy room's pod names. Each is its key in the secret,
# its variable in the pod and its document.
AGY_SECRET = "room-agy"
AGY_LOGIN = (("oauth-token", "ROOM_AGY_OAUTH_TOKEN", "pilot-rooms-agy-oauth-token"),
             ("user-scope", "ROOM_AGY_USER_SCOPE", "pilot-rooms-agy-user-scope"))
AGY_VAULT = "pilot-infra"
# In seconds: how long agy's tmux session has to last for the start to count.
AGY_SETTLE = 5

# The host's sources for `access`.
GRAFANA_TOKEN_REF = os.environ.get("ROOM_GRAFANA_TOKEN_REF", "op://pilot-infra/Grafana MCP/token")
# The board's session tier (homelab#4035): the token alone, so a room never holds the service-account
# token that reads it (and more of the vault).
BOARD_TOKEN_REF = os.environ.get("ROOM_BOARD_TOKEN_REF",
                                  "op://pilot-infra/Factory Board tokens/session-token")
OP_TOKEN_FILE = Path.home() / ".config/op/service-account-token"
KUBECONFIG = Path(os.environ.get("ROOM_KUBECONFIG", Path.home() / ".kube/config"))
# The read-only one for silhouette (homelab#4613). pilot may have none yet, and rooms start without it.
SILHOUETTE_KUBECONFIG = Path(os.environ.get("ROOM_SILHOUETTE_KUBECONFIG",
                                            Path.home() / ".kube/silhouette.yaml"))
MANAGED_SETTINGS = Path("/etc/claude-code/managed-settings.json")
# The copy of it that claude sessions mount, as a directory so that a new copy reaches them: a
# container may not read /etc's own file under SELinux, and relabelling that one is not ours to do.
MANAGED_DIR = Path(os.environ.get("ROOM_MANAGED_DIR",
                                  Path.home() / ".local/share/room-session/managed"))
# The rooms' Claude login: a claude.ai login of its own, every claude room's config dir.
# A `claude setup-token` can't carry a channel ("channels feature is not currently available").
CLAUDE_DIR = Path(os.environ.get("ROOM_CLAUDE_DIR",
                                 Path.home() / ".local/share/room-session/claude"))
GH_APP_DIR = Path(os.environ.get("ROOM_GH_APP_DIR") or
                  Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "gh-app")
# The daemon's container runs this CLI through the libpod socket. The paths above are then the
# host's, given by the daemon's pod, and its own filesystem has none of them.
IN_CONTAINER = bool(os.environ.get("CONTAINER_HOST"))

# What the start screen shows, as homelab#3251's spike and homelab#3998's live test saw it
# (homelab's docs/pilot/notes/channel-spike-live-session.md). A dialog is (name, how to recognise it, the
# option to take). The highlighted option is the line with the pointer; it is moved down until it
# is the one to take, then Enter. The trust dialog's highlight starts on "No, exit": a bare Enter
# ends the session.
POINTER = re.compile(r"^\s*❯\s*(?:\d+\.\s*)?(.+?)\s*$", re.MULTILINE)
DIALOGS = (
    ("development-channels warning", re.compile(r"Loading development channels", re.IGNORECASE),
     re.compile(r"local development", re.IGNORECASE)),
    # Claude Code's wording changed (homelab#4184): "Trust this folder?" now, the question before.
    ("trust dialog", re.compile(r"Trust this folder\?|Is this a project you created or one you trust",
                                re.IGNORECASE),
     re.compile(r"^Yes, I trust this folder", re.IGNORECASE)),
)
MAX_MOVES = 8
# check-repo (homelab#4048): git's own words for a 404, and for what leaves the question open. git's
# text is matched, never shown: the message goes to the lobby.
REPO_MISSING = re.compile(r"^fatal: repository '[^']*' not found", re.MULTILINE)
REPO_LOGIN_REFUSED = re.compile(r"Authentication failed")
# No hosts.yml token, or one the container can't read (homelab#4276): git asks, and prompts are off.
REPO_NO_LOGIN = re.compile(r"could not read (Username|Password)")
REPO_NO_ANSWER = re.compile(r"Could not resolve host|Failed to connect|Could(n't| not) connect"
                            r"|timed out|returned error: 5\d\d")
REPO_CHECK_TIMEOUT = 20
# pr-state (homelab#4805). In seconds: what all its reads may take together, and how much longer podman may
# take than the read it runs. Together they stay under the 60 s after which the daemon kills the call.
PR_LIMIT = 45
PR_GRACE = 5
PR_NUMBER_RE = re.compile(r"[1-9][0-9]{0,8}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
# How a check run that passed ends, and a commit status. Any other end is a failed check.
CHECK_PASSED = {"success", "neutral", "skipped"}
# What gh says of a failed read, matched and never shown, as with git's text above.
GH_FAILURES = (
    ("not found, or the rooms' login can't see it", re.compile(r"HTTP 404")),
    ("GitHub refused the rooms' login", re.compile(r"HTTP 401|gh auth login")),
    ("GitHub refused the read: its rate limit, or a permission the login lacks",
     re.compile(r"HTTP (403|429)")),
    ("GitHub can't be reached", re.compile(r"HTTP 5\d\d|error connecting", re.IGNORECASE)),
)
READY = re.compile(r"\? for shortcuts|bypass permissions|accept edits|auto mode", re.IGNORECASE)

# The lobby's agent (homelab#4520): a pod per question, under a label that is not a room's. In seconds:
# what a call may take before it gives up, and what each step of removing its pod may take then.
# Together they stay under the 180 s after which the daemon kills the call. A pod whose call was
# killed ends by itself after LOBBY_POD_SECONDS, and the next call or cleanup removes it.
LOBBY_LABEL = "homelab.lobby"
LOBBY_LIMIT = 140
LOBBY_REMOVE = 15
LOBBY_POD_SECONDS = 180
# One line a call, without a word of the question or the answer. In the daemon's container it is on
# the daemon's volume (daemon/daemon-pod.yaml).
LOBBY_LOG = Path(os.environ.get("ROOM_LOBBY_LOG") or
                 Path.home() / ".local/state/room-session/ask-lobby.log")
LOBBY_LOG_MAX = 256 * 1024
# lobby-entry.sh's own exit codes.
LOBBY_ENTRY_EXITS = {70: "the reader didn't come up", 71: "the session got no prompt",
                     72: "the managed settings are not mounted (room-session settings)"}
# The last line of an answer that proposes a command, as lobby-entry.sh's prompt asks for it, in
# whatever Markdown the model put around it.
LOBBY_COMMAND = re.compile(r"(?:^|\n)[*_`\s]*COMMAND:[*_` \t]*([^\n]*?)[*_`\s]*\Z")
# What a failed session says, matched and never logged, as with git's text above.
LOBBY_FAILURES = (
    ("the rooms' Claude login doesn't work",
     re.compile(r"/login|log ?in|authenticat|OAuth|\b401\b", re.IGNORECASE)),
    ("the Claude account is at its limit", re.compile(r"limit|\b429\b", re.IGNORECASE)),
    ("Claude is overloaded or can't be reached",
     re.compile(r"overloaded|connection|timed out|\b5\d\d\b", re.IGNORECASE)),
)

# session-items and may-start (homelab#4872): a pod per call, under a label that is not a room's. In
# seconds: what a call may take, and removing its pod after that. Together they stay under the 60 s
# after which the daemon kills a call. A pod whose call was killed ends by itself after
# QUEUE_POD_SECONDS, and the next call or cleanup removes it.
QUEUE_LABEL = "homelab.queue"
QUEUE_LIMIT = 40
QUEUE_REMOVE = 10
QUEUE_POD_SECONDS = 60


class Fail(Exception):
    code = 1


class RepoNotFound(Fail):
    code = 4  # agent-matrix's daemon tells it from a check that failed (exit 1)


class Held(Fail):
    code = 4  # may-start's no, apart from a state it could not read (exit 1)


def podman(*args, input=None, check=True, timeout=None):
    try:
        res = subprocess.run(["podman", *args], input=input, capture_output=True, text=True,
                             check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Fail(f"podman {args[0]}: not done after {timeout:.0f}s") from None
    if check and res.returncode != 0:
        raise Fail(f"podman {args[0]} {args[1] if len(args) > 1 else ''}: "
                   f"{res.stderr.strip() or res.stdout.strip()}")
    return res


def room_name(room):
    if not ROOM_RE.match(room):
        raise Fail(f"room {room!r}: lowercase letters, digits and dashes, 1 to 40")
    return room


def pod(room):
    return f"room-{room}"


def container(room):
    # kube play names a pod's container <pod>-<container>.
    return f"room-{room}-session"


def tmux(room, *args, check=True):
    return podman("exec", container(room), "tmux", *args, check=check)


def screen_of(room):
    return tmux(room, "capture-pane", "-p", "-t", "room").stdout


# --- host steps ---------------------------------------------------------------------------------

def cmd_build(args):
    channel = Path(args.channel).resolve()
    for f in ("install.sh", "configure"):
        if not (channel / f).is_file():
            raise Fail(f"channel {channel}: no {f} (README.md)")
    # As CI builds it (.github/workflows/rooms-images.yml): every version is the Containerfile's.
    argv = ["podman", "build", "--pull=missing", "-t", IMAGE, "--label", f"{IMAGE_LABEL}=1",
            "--build-context", f"channel={channel}", "-f", str(HERE / "Containerfile"), str(HERE)]
    print(f"room-session: building {IMAGE}", file=sys.stderr)
    if subprocess.run(argv, check=False).returncode != 0:
        raise Fail("podman build failed")


def cmd_settings(args):
    """The host's managed settings, where rooms can mount them. They are in no image: this code and
    its images are public, and the settings describe the homelab."""
    if not MANAGED_SETTINGS.is_file():
        raise Fail(f"no {MANAGED_SETTINGS}: homelab's ucore/pilot-bootstrap.sh installs it")
    MANAGED_DIR.mkdir(parents=True, exist_ok=True)
    target = MANAGED_DIR / MANAGED_SETTINGS.name
    # Renamed into place: a session that starts meanwhile reads the old file or the new one.
    partial = target.with_suffix(".tmp")
    partial.write_bytes(MANAGED_SETTINGS.read_bytes())
    partial.chmod(0o644)
    partial.replace(target)
    subprocess.run(["chcon", "-R", "-t", "container_file_t", str(MANAGED_DIR)], check=True)
    print(f"room-session: {target} written", file=sys.stderr)


def op_env():
    env = dict(os.environ)
    if not env.get("OP_SERVICE_ACCOUNT_TOKEN") and OP_TOKEN_FILE.is_file():
        env["OP_SERVICE_ACCOUNT_TOKEN"] = OP_TOKEN_FILE.read_text().strip()
    return env


def op_read(ref):
    res = subprocess.run(["op", "read", ref], capture_output=True, text=True, env=op_env(),
                         check=False)
    value = res.stdout.strip()
    if res.returncode != 0 or not value:
        raise Fail(f"cannot read {ref} from 1Password")
    return value


def op_document(name):
    """The exact bytes of a 1Password document, or None when it can't be read or is empty."""
    with tempfile.TemporaryDirectory(prefix="room-access-") as tmp:
        out = Path(tmp, "document")
        res = subprocess.run(["op", "document", "get", name, "--vault", AGY_VAULT,
                              "--out-file", str(out)],
                             capture_output=True, env=op_env(), check=False)
        return (out.read_bytes() or None) if res.returncode == 0 and out.is_file() else None


def secret_yaml(values, name=SECRET):
    """A secret as a Kubernetes Secret, which kube play stores as a podman secret."""
    data = {k: base64.b64encode(v.encode()).decode() for k, v in values.items()}
    return json.dumps({"apiVersion": "v1", "kind": "Secret",
                       "metadata": {"name": name, "labels": {LABEL: "access"}}, "data": data})


def cmd_access(args):
    # Everything is read before anything is written, so a failed read changes nothing.
    values = {
        # A line break in a token makes an invalid header: kept without any whitespace.
        "grafana-token": "".join(op_read(GRAFANA_TOKEN_REF).split()),
        "kubeconfig": KUBECONFIG.read_text(),
        # The board's session tier (homelab#4035): room-entry hands it to the board's launcher.
        "board-token": "".join(op_read(BOARD_TOKEN_REF).split()),
    }
    if SILHOUETTE_KUBECONFIG.is_file():
        values["silhouette-kubeconfig"] = SILHOUETTE_KUBECONFIG.read_text()
    else:
        print(f"room-session: no {SILHOUETTE_KUBECONFIG}: rooms start without it "
              "(scripts/agent-kubeconfig.sh silhouette-core on the workstation)", file=sys.stderr)
    # The daemon's own secret, which no room gets.
    daemon_values = {"as-token": "".join(op_read(AS_TOKEN_REF).split())}
    # The agy rooms' own (homelab#4823). Without it every other room starts as before, so it is only said,
    # and a login an earlier run stored stays.
    agy_login = {key: op_document(document) for key, _, document in AGY_LOGIN}
    missing = [document for key, _, document in AGY_LOGIN if agy_login[key] is None]
    if missing:
        print(f"room-session: cannot read the rooms' agy login from 1Password, vault {AGY_VAULT}; "
              f"missing: {', '.join(missing)} (homelab's docs/pilot/README.md, An agy room). Claude rooms "
              "start without it", file=sys.stderr)
    podman("secret", "rm", SECRET, check=False)
    podman("kube", "play", "-", input=secret_yaml(values))
    podman("secret", "rm", DAEMON_SECRET, check=False)
    podman("kube", "play", "-", input=secret_yaml(daemon_values, name=DAEMON_SECRET))
    if not missing:
        # In base64 once more: the pod hands them over as variables, which can't hold every byte.
        podman("secret", "rm", AGY_SECRET, check=False)
        podman("kube", "play", "-", input=secret_yaml(
            {key: base64.b64encode(v).decode() for key, v in agy_login.items()}, name=AGY_SECRET))
    # The shared container label, which host processes still read and write; files made in the
    # directories later inherit it. gh-app-token's is tmpfs, made again at boot:
    # gh-app-token labels it itself as well (homelab#4276).
    if not GH_APP_DIR.is_dir():
        raise Fail(f"{GH_APP_DIR} is missing: run gh-app-token refresh")
    CLAUDE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    for d in (GH_APP_DIR, CLAUDE_DIR):
        subprocess.run(["chcon", "-R", "-t", "container_file_t", str(d)], check=True)
    written = [SECRET, DAEMON_SECRET, *([] if missing else [AGY_SECRET])]
    print(f"room-session: secrets {', '.join(written)} written, {GH_APP_DIR} and "
          f"{CLAUDE_DIR} labelled",
          file=sys.stderr)
    if not (CLAUDE_DIR / ".credentials.json").is_file():
        print(f"room-session: {CLAUDE_DIR} has no login yet: run CLAUDE_CONFIG_DIR={CLAUDE_DIR} "
              "claude once on pilot and /login", file=sys.stderr)


def stamp_age_days(vol):
    """Days since the room last stopped or started, from the stamp room-entry writes."""
    mount = podman("volume", "inspect", "--format", "{{.Mountpoint}}", vol).stdout.strip()
    stamp = Path(mount, ".last-active")
    ref = stamp if stamp.exists() else Path(mount)
    return (time.time() - ref.stat().st_mtime) / 86400


def cmd_cleanup(args):
    running = {p["Labels"].get(LABEL) for p in pods() if p["Status"] == "Running"}
    for p in pods():
        if p["Status"] != "Running":
            print(f"room-session: removing exited pod {p['Name']}")
            if not args.dry_run:
                podman("pod", "rm", "-f", p["Name"], check=False)
    # A lobby question's pod outlives its call only when the call was killed.
    for p in lobby_pods():
        if p["Status"] != "Running":
            print(f"room-session: removing left-over lobby pod {p['Name']}")
            if not args.dry_run:
                podman("pod", "rm", "-f", p["Name"], check=False)
    for p in queue_pods():
        if p["Status"] != "Running":
            print(f"room-session: removing left-over queue pod {p['Name']}")
            if not args.dry_run:
                podman("pod", "rm", "-f", p["Name"], check=False)
    for vol in volumes():
        room = vol["Labels"][LABEL]
        age = stamp_age_days(vol["Name"])
        if room not in running and age > args.days:
            print(f"room-session: removing volume {vol['Name']} ({age:.0f} days since last active)")
            if not args.dry_run and podman("volume", "rm", vol["Name"], check=False).returncode == 0:
                shutil.rmtree(transcripts(room), ignore_errors=True)
    images = json.loads(podman("images", "--filter", f"label={IMAGE_LABEL}=1",
                               "--format", "json").stdout or "[]")
    for img in images:
        if not any(n == IMAGE for n in img.get("Names") or []):
            print(f"room-session: removing old image {img['Id'][:12]}")
            if not args.dry_run:
                podman("rmi", img["Id"], check=False)  # refused while a room still uses it


def agent_matrix_ref(rooms=None):
    """The agent-matrix commit the channel's install.sh pins, in this directory or another rooms/:
    the daemon runs the same protocol."""
    path = (rooms or HERE) / PIN_FILE
    m = re.search(r"^REF=([0-9a-f]{40})$", path.read_text(), re.MULTILINE)
    if not m:
        raise Fail(f"no REF= line in {path}")
    return m.group(1)


def daemon_source_hash():
    """A hash of the files build-daemon bakes in, as this directory has them."""
    h = hashlib.sha256()
    for name in DAEMON_SOURCES:
        path = HERE / name
        if not path.is_file():
            raise Fail(f"no {name} beside {HERE}: daemon-status is a host step")
        h.update(name.encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()[:12]


def cmd_build_daemon(args):
    ref = args.ref or agent_matrix_ref()
    source = daemon_source_hash()
    argv = ["podman", "build", "--pull=missing", "-t", DAEMON_IMAGE,
            "--label", f"{IMAGE_LABEL}=daemon", "--label", f"{PIN_LABEL}={ref}",
            "--label", f"{SOURCE_LABEL}={source}",
            "--build-arg", f"AGENT_MATRIX_REF={ref}",
            "-f", str(HERE / "daemon/Containerfile"), str(HERE)]
    print(f"room-session: building {DAEMON_IMAGE} at agent-matrix {ref}", file=sys.stderr)
    if subprocess.run(argv, check=False).returncode != 0:
        raise Fail("podman build failed")
    # A running container keeps the image it started from, and the daemon renders each room's pod
    # from its own copy of session-pod.yaml, so a rebuild reaches rooms only after a restart.
    print("room-session: built; the running daemon keeps its old image until `room-session "
          f"install-daemon`, then `systemctl --user restart {DAEMON_UNIT}`", file=sys.stderr)


def behind_checkout(checkout):
    """Whether the checkout's rooms/ has other DAEMON_SOURCES than this directory (homelab#4753), which on
    pilot is the copy pilot-bootstrap.sh installed: a pull alone doesn't reach it."""
    if not checkout.is_dir():
        return False
    return any(not (checkout / name).is_file()
               or (checkout / name).read_bytes() != (HERE / name).read_bytes()
               for name in DAEMON_SOURCES)


def behind_checkout_pin(checkout):
    """Whether the checkout's rooms/ pins another agent-matrix than this directory (homelab#4772)."""
    if not checkout.is_dir():
        return False
    return not (checkout / PIN_FILE).is_file() or agent_matrix_ref(checkout) != agent_matrix_ref()


def cmd_daemon_status(args):
    """Whether the running daemon was built from this directory's sources (homelab#4223) and at its
    agent-matrix pin (homelab#4772), and both are the checkout's. A container carries its image's labels,
    so this reads the image the daemon started from, not the tag."""
    want, want_ref = daemon_source_hash(), agent_matrix_ref()
    owed = DAEMON_STEPS
    # The room image installs agent-matrix at the same pin, so another pin owes its build too.
    owed_pin = f"room-session build, {owed}"
    checkout = Path.home() / "src/factory/rooms"
    # First: a build from this directory would only bake the old sources or pin in again.
    other_pin = behind_checkout_pin(checkout)
    if other_pin or behind_checkout(checkout):
        what = "another agent-matrix pin" if other_pin else "other sources"
        print(f"behind: {HERE} has {what} than the checkout {checkout} "
              f"(homelab's ucore/pilot-bootstrap.sh, then {owed_pin if other_pin else owed})")
        return 1
    # "|" is in no label here, and a missing one may print as "<no value>", with a space.
    res = podman("inspect", "--type", "container", "--format",
                 f'{{{{.State.Running}}}}|{{{{index .Config.Labels "{SOURCE_LABEL}"}}}}'
                 f'|{{{{index .Config.Labels "{PIN_LABEL}"}}}}',
                 DAEMON_CONTAINER, check=False)
    if res.returncode != 0 or not res.stdout.startswith("true|"):
        print(f"not running (systemctl --user status {DAEMON_UNIT})")
        return 1
    _, have, have_ref = res.stdout.strip().split("|")
    if have_ref != want_ref:
        owed = owed_pin
    if have in ("", "<no value>"):
        print(f"unlabelled: built before homelab#4223, so it may run an older room-session ({owed})")
        return 1
    stale = [f"runs {what} {has[:12]}, this tree has {wants[:12]}" for what, has, wants in (
        ("sources", have, want), ("agent-matrix", have_ref or "unknown", want_ref)) if has != wants]
    if stale:
        print(f"stale: {'; '.join(stale)} ({owed})")
        return 1
    print("current")
    return 0


def render_daemon_pod():
    missing = [name for name in MATRIX_VARS if not os.environ.get(name)]
    if missing:
        raise Fail(f"{', '.join(missing)} not set, in the environment or in {CONFIG}: "
                   "homelab's ucore/pilot-bootstrap.sh installs that file")
    homeserver, user, operator = (os.environ[name] for name in MATRIX_VARS)
    git = git_identity()
    tpl = Template((HERE / "daemon/daemon-pod.yaml").read_text())
    return tpl.substitute(image=DAEMON_IMAGE, secret=DAEMON_SECRET, volume=DAEMON_VOLUME_NAME,
                          podman_socket=str(PODMAN_SOCKET), claude_dir=str(CLAUDE_DIR),
                          managed_dir=str(MANAGED_DIR), homeserver=homeserver, matrix_user=user,
                          matrix_operator=operator,
                          gh_app_dir=str(GH_APP_DIR), git_name=git["name"],
                          git_email=git["email"])


def daemon_image_matches():
    """Whether the daemon's image, by its labels, was built from this directory's sources and at its
    agent-matrix pin. An image without the labels was not."""
    have = podman("image", "inspect", "--format",
                  f'{{{{index .Config.Labels "{SOURCE_LABEL}"}}}}'
                  f'|{{{{index .Config.Labels "{PIN_LABEL}"}}}}', DAEMON_IMAGE).stdout.strip()
    return have == f"{daemon_source_hash()}|{agent_matrix_ref()}"


def cmd_install_daemon(args):
    pod_yaml = render_daemon_pod()  # first: without its config nothing is made or changed
    if podman("volume", "exists", DAEMON_VOLUME_NAME, check=False).returncode != 0:
        podman("volume", "create", "--label", f"{LABEL}={DAEMON_LABEL_VALUE}", DAEMON_VOLUME_NAME)
    QUADLET_DIR.mkdir(parents=True, exist_ok=True)
    files = {QUADLET_DIR / f"{DAEMON_UNIT}.yaml": pod_yaml,
             QUADLET_DIR / f"{DAEMON_UNIT}.kube": (HERE / "daemon/agent-matrix.kube").read_text()}
    has_image = podman("image", "exists", DAEMON_IMAGE, check=False).returncode == 0
    changed = False
    if has_image and not daemon_image_matches():
        # The new pod YAML may give the daemon an argument that this image exits on (homelab#4878). What is
        # installed stays, and a daemon that is down still starts on it.
        print(f"room-session: {DAEMON_IMAGE} has other sources or another agent-matrix pin than "
              f"{HERE}, so {DAEMON_UNIT}'s pod YAML and unit stay as they are; owed: {DAEMON_STEPS}",
              file=sys.stderr)
        if not all(path.is_file() for path in files):
            return 0
    else:
        for path, text in files.items():
            if not path.is_file() or path.read_text() != text:
                path.write_text(text)
                changed = True
    systemctl = ["systemctl", "--user"]
    subprocess.run([*systemctl, "daemon-reload"], check=True)
    missing = [what for what, ok in (
        (f"image {DAEMON_IMAGE} (room-session build-daemon)", has_image),
        (f"secret {DAEMON_SECRET} (room-session access)",
         podman("secret", "exists", DAEMON_SECRET, check=False).returncode == 0),
    ) if not ok]
    if missing:
        print(f"room-session: {DAEMON_UNIT} installed, not started; missing: {', '.join(missing)}",
              file=sys.stderr)
        return 0
    # A restart stops no room, but an open question or plan falls back to the terminal: only
    # when the unit changed, or the daemon isn't running.
    active = subprocess.run([*systemctl, "is-active", "--quiet", f"{DAEMON_UNIT}.service"],
                            check=False).returncode == 0
    if active and not changed:
        print(f"room-session: {DAEMON_UNIT} is running and unchanged", file=sys.stderr)
        return 0
    subprocess.run([*systemctl, "restart", f"{DAEMON_UNIT}.service"], check=True)
    print(f"room-session: {DAEMON_UNIT} (re)started", file=sys.stderr)
    return 0


# --- the session's calls ------------------------------------------------------------------------

def is_room(labels):
    """A room's label value is a room's name; the daemon's volume carries one no room can have."""
    return bool(ROOM_RE.match((labels or {}).get(LABEL) or ""))


def pods():
    out = podman("pod", "ps", "--filter", f"label={LABEL}", "--format", "json").stdout
    return [p for p in json.loads(out or "[]") if is_room(p.get("Labels"))]


def volumes():
    out = podman("volume", "ls", "--filter", f"label={LABEL}", "--format", "json").stdout
    return [v for v in json.loads(out or "[]") if is_room(v.get("Labels"))]


def transcripts(room):
    """The room's transcripts in the shared config dir: Claude Code files them by the path of the
    working directory, / made -."""
    return CLAUDE_DIR / "projects" / f"-rooms-{room}-work"


def git_identity():
    """The host's git identity, or the one the daemon's pod passes on (ROOM_GIT_NAME, _EMAIL)."""
    git = {}
    for key in ("name", "email"):
        value = os.environ.get(f"ROOM_GIT_{key.upper()}")
        if value is None:
            res = subprocess.run(["git", "config", "--global", f"user.{key}"],
                                 capture_output=True, text=True, check=False)
            value = res.stdout.strip()
        git[key] = value
    return git


def harness_login(harness):
    """The pod's fields for its harness's login and Claude Code's managed settings, indented as the
    YAML's lists are. A room has its own harness's only: the rooms' Claude directory also holds every claude room's transcripts."""
    if harness == "agy":
        env = "".join(f"\n        - name: {variable}\n          valueFrom:\n            secretKeyRef:"
                      f"\n              name: {AGY_SECRET}\n              key: {key}"
                      for key, variable, _ in AGY_LOGIN)
        return {"login_env": env, "login_mount": "", "login_volume": ""}
    return {"login_env": "\n        - name: CLAUDE_CONFIG_DIR\n          value: /claude",
            "login_mount": ("\n        - name: claude\n          mountPath: /claude"
                            "\n        - name: managed\n          mountPath: /etc/claude-code"
                            "\n          readOnly: true"),
            "login_volume": (f"\n    - name: claude\n      hostPath:\n        path: {CLAUDE_DIR}"
                             "\n        type: Directory"
                             f"\n    - name: managed\n      hostPath:\n        path: {MANAGED_DIR}"
                             "\n        type: Directory")}


def render_pod(room, repo, harness, memory, image=IMAGE, daemon_volume=None, issue=None):
    git = git_identity()
    # The daemon's mount, indented as the YAML's lists are; nothing without the daemon.
    mount = volume = ""
    if daemon_volume:
        mount = (f"\n        - name: agent-matrix\n          mountPath: /rooms/{room}/agent-matrix"
                 f"\n          subPath: rooms/{room}\n          readOnly: true")
        volume = (f"\n    - name: agent-matrix\n      persistentVolumeClaim:"
                  f"\n        claimName: {daemon_volume}")
    tpl = Template((HERE / "session-pod.yaml").read_text())
    return tpl.substitute(room=room, repo=repo, repo_label=repo.replace("/", "."),
                          issue="" if issue is None else str(issue),
                          harness=harness, memory=memory, image=image,
                          git_name=git["name"], git_email=git["email"],
                          gh_app_dir=str(GH_APP_DIR), **harness_login(harness),
                          daemon_mount=mount, daemon_volume=volume)


def check_repo(repo):
    """Ask GitHub for the repo as room-entry's clone will: the room image's git and credential
    helper, with the App token the room mounts. A container of its own, because the daemon's
    container has no GitHub login, and none is added for this."""
    if not REPO_RE.fullmatch(repo):
        raise Fail(f"repo {repo!r}: owner/name")
    if podman("image", "exists", IMAGE, check=False).returncode != 0:
        raise Fail(f"no image {IMAGE}: run room-session build")
    argv = ["podman", "run", "--rm", "--pull=never", "--network", "pasta",
            "--log-driver", "none", "--timeout", str(REPO_CHECK_TIMEOUT),
            "--env", "GIT_TERMINAL_PROMPT=0",
            "--volume", f"{GH_APP_DIR}/hosts.yml:/root/.config/gh/hosts.yml:ro",
            "--entrypoint", "git", IMAGE,
            "ls-remote", "--quiet", f"https://github.com/{repo}.git", "HEAD"]
    try:
        # podman ends the container at REPO_CHECK_TIMEOUT; this is for a podman that hangs.
        res = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             check=False, timeout=REPO_CHECK_TIMEOUT + 20)
    except subprocess.TimeoutExpired:
        raise Fail(f"could not check repo {repo}: podman gave no answer") from None
    if res.returncode == 0:
        return
    if REPO_MISSING.search(res.stderr):
        raise RepoNotFound(f"repo {repo} not found")
    if REPO_LOGIN_REFUSED.search(res.stderr):
        why = "GitHub refused the rooms' login"
    elif REPO_NO_LOGIN.search(res.stderr):
        why = "the rooms have no usable GitHub login (on pilot, run `gh-app-token refresh`)"
    elif REPO_NO_ANSWER.search(res.stderr):
        why = "GitHub can't be reached"
    else:
        why = f"git ls-remote gave no answer (exit {res.returncode})"
    raise Fail(f"could not check repo {repo}: {why}")


def cmd_check_repo(args):
    check_repo(args.repo)
    print(f"room-session: repo {args.repo} found")


def check_running(room):
    """Without tmux yet, the entry is still cloning the checkout, unless the container ended."""
    state = podman("inspect", "--format", "{{.State.Running}}", container(room),
                   check=False).stdout.strip()
    if state != "true":
        log = podman("logs", "--tail", "30", container(room), check=False).stdout
        raise Fail(f"room {room}: the session ended during its start; its log:\n{log}")


def wait_for_session(room, timeout):
    """Until the harness has run in tmux for AGY_SETTLE seconds. An agy room's start goes no
    further: what agy asks first isn't known here, so a person answers it."""
    def up():
        return tmux(room, "has-session", "-t", "room", check=False).returncode == 0

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if up():
            time.sleep(AGY_SETTLE)
            if up():
                return
        check_running(room)
        time.sleep(2)
    raise Fail(f"room {room}: no tmux session after {timeout}s")


def answer_dialogs(room, timeout):
    """Read the screen until the prompt is ready, taking the right option in each start dialog."""
    deadline = time.monotonic() + timeout
    answered, moves = [], 0
    screen = ""
    while time.monotonic() < deadline:
        res = tmux(room, "capture-pane", "-p", "-t", "room", check=False)
        if res.returncode != 0:
            check_running(room)
            time.sleep(2)
            continue
        screen = res.stdout
        dialog = next((d for d in DIALOGS if d[1].search(screen)), None)
        if dialog is None:
            if READY.search(screen):
                return answered
            time.sleep(1)
            continue
        name, _, want = dialog
        pointed = [m.group(1) for m in POINTER.finditer(screen)]
        if pointed and want.search(pointed[-1]):
            tmux(room, "send-keys", "-t", "room", "Enter")
            answered.append(name)
            moves = 0
        elif moves < MAX_MOVES:
            tmux(room, "send-keys", "-t", "room", "Down")
            moves += 1
        else:
            raise Fail(f"room {room}: no option to take in the {name}; the screen:\n{screen}")
        time.sleep(1)
    raise Fail(f"room {room}: the prompt was not ready after {timeout}s; the screen:\n{screen}")


def cmd_start(args):
    room = room_name(args.room)
    if not REPO_RE.fullmatch(args.repo):
        raise Fail(f"repo {args.repo!r}: owner/name")
    if args.harness not in HARNESSES:
        raise Fail(f"harness {args.harness!r}: one of {', '.join(HARNESSES)}")
    if args.issue is not None and args.issue < 1:
        raise Fail(f"issue {args.issue}: a positive number")
    agy = args.harness == "agy"
    if agy and args.issue is not None:
        raise Fail("--issue is for a claude room: nothing tells agy the issue")
    if any(p["Name"] == pod(room) and p["Status"] == "Running" for p in pods()):
        raise Fail(f"room {room} is already running")
    if podman("image", "exists", IMAGE, check=False).returncode != 0:
        raise Fail(f"no image {IMAGE}: run room-session build")
    if podman("secret", "exists", SECRET, check=False).returncode != 0:
        raise Fail(f"no secret {SECRET}: run room-session access")
    if agy:
        if podman("secret", "exists", AGY_SECRET, check=False).returncode != 0:
            raise Fail(f"no secret {AGY_SECRET}, the rooms' agy login: run room-session access, "
                       "which names what is missing")
    elif not IN_CONTAINER and not (CLAUDE_DIR / ".credentials.json").is_file():
        raise Fail(f"no Claude login in {CLAUDE_DIR}: see room-session access")
    if not agy and not IN_CONTAINER and not (MANAGED_DIR / MANAGED_SETTINGS.name).is_file():
        raise Fail(f"no managed settings in {MANAGED_DIR}: run room-session settings")
    if args.daemon_volume and podman("volume", "exists", args.daemon_volume,
                                     check=False).returncode != 0:
        raise Fail(f"no volume {args.daemon_volume}: run room-session install-daemon")
    try:
        check_repo(args.repo)
    except RepoNotFound:
        raise
    except Fail as e:
        # A room that has its checkout needs no clone, so an outage doesn't stop its resume.
        print(f"room-session: {e}; starting {room} anyway", file=sys.stderr)
    vol = pod(room)
    if podman("volume", "exists", vol, check=False).returncode != 0:
        podman("volume", "create", "--label", f"{LABEL}={room}", vol)
    # pasta, as `podman run` has it: kube play's default bridge (podman-default-kube-network) has
    # no IPv6, and the cluster's API is at an IPv6 address (seen in homelab#3998's live test).
    podman("kube", "play", "--replace", "--network", "pasta", "-",
           input=render_pod(room, args.repo, args.harness, args.memory,
                            daemon_volume=args.daemon_volume, issue=args.issue))
    if agy:
        wait_for_session(room, args.timeout)
        print(f"room-session: {room} runs agy; go on in its session: "
              f"podman exec -it {container(room)} tmux attach -t room")
        return
    answered = answer_dialogs(room, args.timeout)
    print(f"room-session: {room} is ready" +
          (f" (answered: {', '.join(answered)})" if answered else ""))


def cmd_key(args):
    tmux(room_name(args.room), "send-keys", "-t", "room", *(args.keys or ["Escape"]))


def cmd_type(args):
    room = room_name(args.room)
    tmux(room, "send-keys", "-t", "room", "-l", args.text)
    time.sleep(0.3)
    tmux(room, "send-keys", "-t", "room", "Enter")


def cmd_alive(args):
    room = room_name(args.room)
    up = any(p["Name"] == pod(room) and p["Status"] == "Running" for p in pods())
    if not up or tmux(room, "has-session", "-t", "room", check=False).returncode != 0:
        print(f"{room}: not alive")
        return 1
    print(f"{room}: alive")
    return 0


def cmd_list(args):
    rows = {}
    for p in pods():
        labels = p.get("Labels") or {}
        rows[labels.get(LABEL)] = {
            "room": labels.get(LABEL), "state": p["Status"].lower(),
            "harness": labels.get(f"{LABEL}.harness"),
            "repo": (labels.get(f"{LABEL}.repo") or "").replace(".", "/", 1),
            "created": p.get("Created")}
    for vol in volumes():
        room = vol["Labels"][LABEL]
        rows.setdefault(room, {"room": room, "state": "stopped", "harness": None, "repo": None,
                               "created": vol.get("CreatedAt")})
    if args.json:
        print(json.dumps(sorted(rows.values(), key=lambda r: r["room"]), indent=2))
    else:
        for r in sorted(rows.values(), key=lambda r: r["room"]):
            print(f"{r['room']:<24} {r['state']:<9} {r['harness'] or '-':<7} {r['repo'] or '-'}")


def cmd_screen(args):
    print(screen_of(room_name(args.room)), end="")


def cmd_brief(args):
    print(podman("exec", container(room_name(args.room)), "room-brief").stdout, end="")


def room_gh(room, path, deadline, *flags):
    """GitHub's answer to one read of its API, asked inside the room with the room's own login."""
    left = int(deadline - time.monotonic())
    if left < 1:
        raise Fail(f"no answer from GitHub within {PR_LIMIT}s")
    # podman exec gets the pod's environment, not the HOME that room-entry exported. `timeout` ends
    # gh itself: ending podman, as its own timeout does, would leave gh running in the room.
    res = podman("exec", "--env", f"HOME=/rooms/{room}/home", container(room),
                 "timeout", str(left), "gh", "api", *flags, path,
                 check=False, timeout=left + PR_GRACE)
    if res.returncode == 124:
        raise Fail(f"no answer from GitHub within {PR_LIMIT}s")
    if res.returncode != 0:
        raise Fail(next((why for why, seen in GH_FAILURES if seen.search(res.stderr)),
                        f"gh gave no answer in the room (exit {res.returncode})"))
    return json.loads(res.stdout)


def pr_checks(runs, check_runs, statuses):
    """What the checks on one commit come to, from GitHub's workflow runs, check runs and commit
    statuses for it."""
    # A job that hasn't been created yet has no check run: only its workflow run shows it.
    if any(run["status"] != "completed" for run in runs):
        return "pending"
    ends = [c["conclusion"] if c["status"] == "completed" else "pending" for c in check_runs]
    ends += [s["state"] for s in statuses]
    if not ends or "pending" in ends:
        return "pending"
    return "passed" if CHECK_PASSED.issuperset(ends) else "failed"


def pr_state(room, repo, number):
    """A pull request's state, head and checks: fixed words and a SHA, no text someone wrote."""
    # They come from a session and go into a URL's path.
    if not REPO_RE.fullmatch(repo):
        raise Fail(f"repo {repo!r}: owner/name")
    if not PR_NUMBER_RE.fullmatch(number):
        raise Fail(f"pull request {number!r}: a positive number")
    deadline = time.monotonic() + PR_LIMIT

    def every(path, key):
        pages = room_gh(room, f"repos/{repo}/{path}", deadline, "--paginate", "--slurp")
        return [entry for page in pages for entry in page[key]]

    try:
        pull = room_gh(room, f"repos/{repo}/pulls/{number}", deadline)
        state, head = "merged" if pull["merged"] else pull["state"], pull["head"]["sha"]
        if state not in ("open", "merged", "closed") or not SHA_RE.fullmatch(head):
            raise ValueError
        # The workflow runs first: once they have all completed, every job of theirs has its check
        # run. Read after the check runs, a run that ended in between would hide its last jobs.
        runs = every(f"actions/runs?head_sha={head}&per_page=100", "workflow_runs")
        checks = pr_checks(runs, every(f"commits/{head}/check-runs?per_page=100", "check_runs"),
                           every(f"commits/{head}/status?per_page=100", "statuses"))
    except (ValueError, KeyError, TypeError):
        # Without the error's own text, which may quote what it choked on.
        raise Fail("GitHub's answer isn't in the form pr-state reads") from None
    return {"state": state, "head": head, "checks": checks}


def cmd_pr_state(args):
    print(json.dumps(pr_state(room_name(args.room), args.repo, args.number)))


def cmd_stop(args):
    room = room_name(args.room)
    # room-entry ends the harness on SIGTERM; the volume stays for a resume.
    podman("pod", "rm", "-f", "-t", "20", pod(room))
    print(f"room-session: {room} stopped; its volume {pod(room)} stays for a resume")


# --- the lobby's agent (homelab#4520) ------------------------------------------------------------------

def lobby_pods(timeout=None):
    out = podman("pod", "ps", "--filter", f"label={LOBBY_LABEL}", "--format", "json",
                 timeout=timeout).stdout
    return json.loads(out or "[]")


def render_lobby_pod(name):
    tpl = Template((HERE / "lobby-pod.yaml").read_text())
    return tpl.substitute(name=name, image=IMAGE, secret=SECRET, seconds=LOBBY_POD_SECONDS,
                          claude_dir=str(CLAUDE_DIR), managed_dir=str(MANAGED_DIR),
                          gh_app_dir=str(GH_APP_DIR))


def lobby_prompt(text):
    """The session's prompt, from the daemon's JSON object on stdin."""
    try:
        asked = json.loads(text)
    except ValueError:
        raise Fail("stdin holds no JSON") from None
    if not isinstance(asked, dict):
        asked = {}
    message, rooms = asked.get("message"), asked.get("rooms")
    if not isinstance(message, str) or not message.strip() or not isinstance(rooms, str):
        raise Fail("stdin holds no question: a JSON object with message and rooms, both text")
    prompt = f"The rooms now:\n\n{rooms}\n\nThe operator's message:\n\n{message}"
    # Claude Code puts a file named as @path in a prompt into it, without any tool: a zero-width
    # space after the @ leaves it text.
    return prompt.replace("@", "@\u200b")


def lobby_answer(code, out):
    """The daemon's JSON object, from the exit code and output of lobby-entry's session."""
    if code in LOBBY_ENTRY_EXITS:
        raise Fail(LOBBY_ENTRY_EXITS[code])
    try:
        result = json.loads(out)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise Fail(f"the session gave no result (exit {code})")
    text = result.get("result")
    if code != 0 or result.get("is_error") or not isinstance(text, str):
        why = next((why for why, seen in LOBBY_FAILURES if seen.search(str(text))),
                   "no known reason")
        raise Fail(f"the session failed (exit {code}): {why}")
    answer, command = text.replace("@\u200b", "@").strip(), ""
    proposed = LOBBY_COMMAND.search(answer)
    if proposed:
        answer, command = answer[:proposed.start()].strip(), proposed.group(1)
    if command.lower() == "none":
        command = ""
    if not answer and not command:
        raise Fail("the session's answer is empty")
    return {"answer": answer, **({"command": command} if command else {})}


def ask_lobby(text, deadline):
    """Answer one question in a pod of its own, which is gone when this returns or raises."""
    def left():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise Fail(f"no answer within {LOBBY_LIMIT}s")
        return seconds

    prompt = lobby_prompt(text)
    if podman("image", "exists", IMAGE, check=False, timeout=left()).returncode != 0:
        raise Fail(f"no image {IMAGE}: run room-session build")
    if podman("secret", "exists", SECRET, check=False, timeout=left()).returncode != 0:
        raise Fail(f"no secret {SECRET}: run room-session access")
    # The daemon asks one question at a time, so a pod that is here belongs to a killed call.
    for p in lobby_pods(timeout=left()):
        podman("pod", "rm", "-f", "-t", "0", p["Name"], check=False, timeout=left())
    name = f"lobby-{secrets.token_hex(4)}"
    try:
        # pasta, as for a room (cmd_start).
        podman("kube", "play", "--network", "pasta", "-", input=render_lobby_pod(name),
               timeout=left())
        # The prompt as one line of JSON: the entry reads a line and doesn't wait for the end.
        res = podman("exec", "-i", f"{name}-agent", "/usr/local/bin/lobby-entry", "agent",
                     input=json.dumps(prompt) + "\n", check=False, timeout=left())
    finally:
        remove_lobby_pod(name)
    return lobby_answer(res.returncode, res.stdout)


def remove_lobby_pod(name):
    """Best effort, so that it never hides why the call failed: a pod that stays ends by itself."""
    try:
        podman("pod", "rm", "-f", "-t", "0", name, check=False, timeout=LOBBY_REMOVE)
    except Fail as e:
        lobby_log(f"{name} not removed: {e}")


def lobby_log(text):
    """A line in LOBBY_LOG. A log that can't be written fails no call."""
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {' '.join(text.split())[:500]}\n"
    try:
        LOBBY_LOG.parent.mkdir(parents=True, exist_ok=True)
        if LOBBY_LOG.exists() and LOBBY_LOG.stat().st_size > LOBBY_LOG_MAX:
            LOBBY_LOG.replace(f"{LOBBY_LOG}.1")
        with LOBBY_LOG.open("a") as log:
            log.write(line)
    except OSError as e:
        print(f"room-session: {LOBBY_LOG} not written: {type(e).__name__}", file=sys.stderr)


def cmd_ask_lobby(args):
    started = time.monotonic()
    try:
        answer = ask_lobby(sys.stdin.read(), started + LOBBY_LIMIT)
    except Exception as e:
        # A Fail's text is this file's or podman's own. Another error's may quote what it choked on.
        why = str(e) if isinstance(e, Fail) else type(e).__name__
        lobby_log(f"failed after {time.monotonic() - started:.0f}s: {why}")
        raise
    lobby_log(f"answered after {time.monotonic() - started:.0f}s"
              f"{', with a command' if 'command' in answer else ''}")
    print(json.dumps(answer))


# --- the queue of session items (homelab#4872) ---------------------------------------------------------


def queue_pods(timeout=None):
    out = podman("pod", "ps", "--filter", f"label={QUEUE_LABEL}", "--format", "json",
                 timeout=timeout).stdout
    return json.loads(out or "[]")


def render_queue_pod(name):
    tpl = Template((HERE / "queue-pod.yaml").read_text())
    return tpl.substitute(name=name, image=IMAGE, secret=SECRET, seconds=QUEUE_POD_SECONDS)


def queue_read(verb):
    """What `room-brief VERB` prints, run in a pod of its own that has the board's and Grafana's
    tokens. The pod is gone when this returns or raises."""
    deadline = time.monotonic() + QUEUE_LIMIT

    def left():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise Fail(f"no answer within {QUEUE_LIMIT}s")
        return seconds

    if podman("image", "exists", IMAGE, check=False, timeout=left()).returncode != 0:
        raise Fail(f"no image {IMAGE}: run room-session build")
    if podman("secret", "exists", SECRET, check=False, timeout=left()).returncode != 0:
        raise Fail(f"no secret {SECRET}: run room-session access")
    # Only the ended ones: a running pod may be another call's.
    for p in queue_pods(timeout=left()):
        if p["Status"] != "Running":
            podman("pod", "rm", "-f", "-t", "0", p["Name"], check=False, timeout=left())
    name = f"queue-{secrets.token_hex(4)}"
    try:
        # pasta, as for a room (cmd_start).
        podman("kube", "play", "--network", "pasta", "-", input=render_queue_pod(name),
               timeout=left())
        res = podman("exec", f"{name}-read", "room-brief", verb, check=False, timeout=left())
    finally:
        try:
            podman("pod", "rm", "-f", "-t", "0", name, check=False, timeout=QUEUE_REMOVE)
        except Fail:
            pass  # it ends by itself, and must not hide why the call failed
    if res.returncode != 0:
        # room-brief's own words only.
        said = re.search(r"^room-brief: (.+)$", res.stderr, re.MULTILINE)
        why = said.group(1) if said else f"room-brief {verb} gave no answer (exit {res.returncode})"
        raise (Held if said and res.returncode == Held.code else Fail)(why)
    return res.stdout


def cmd_session_items(args):
    print(queue_read("session-items"), end="")


def cmd_may_start(args):
    queue_read("may-start")


def cmd_send(args):
    room = room_name(args.room)
    name = f"m{time.time_ns()}"
    podman("exec", "-i", container(room), "sh", "-c",
           f"cd /rooms/{room}/channel/inbox && cat > {name}.tmp && mv {name}.tmp {name}.msg",
           input=args.text)
    print(name)


def cmd_replies(args):
    room = room_name(args.room)
    res = podman("exec", container(room), "cat", f"/rooms/{room}/channel/outbox.jsonl", check=False)
    print(res.stdout, end="")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="room-session", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("build")
    p.add_argument("--channel", default=str(HERE / "agent-matrix-channel"))
    p.set_defaults(fn=cmd_build)
    sub.add_parser("settings").set_defaults(fn=cmd_settings)
    sub.add_parser("access").set_defaults(fn=cmd_access)
    p = sub.add_parser("build-daemon")
    p.add_argument("--ref", help="the agent-matrix commit (default: the channel's pinned REF)")
    p.set_defaults(fn=cmd_build_daemon)
    sub.add_parser("install-daemon").set_defaults(fn=cmd_install_daemon)
    sub.add_parser("daemon-status").set_defaults(fn=cmd_daemon_status)
    p = sub.add_parser("cleanup")
    p.add_argument("--days", type=float, default=30)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_cleanup)
    p = sub.add_parser("start")
    p.add_argument("room")
    p.add_argument("--repo", required=True)
    p.add_argument("--harness", default="claude")
    # The issue the room is for: room-entry tells the session (homelab#4021).
    p.add_argument("--issue", type=int)
    p.add_argument("--memory", default="1536Mi")
    p.add_argument("--timeout", type=float, default=120)
    p.add_argument("--daemon-volume", default=os.environ.get("ROOM_DAEMON_VOLUME"))
    p.set_defaults(fn=cmd_start)
    p = sub.add_parser("check-repo")
    p.add_argument("repo")
    p.set_defaults(fn=cmd_check_repo)
    p = sub.add_parser("pr-state")
    p.add_argument("room")
    p.add_argument("repo")
    p.add_argument("number")  # text, so that a bad one is refused in one line, not with the usage
    p.set_defaults(fn=cmd_pr_state)
    sub.add_parser("ask-lobby").set_defaults(fn=cmd_ask_lobby)
    sub.add_parser("session-items").set_defaults(fn=cmd_session_items)
    sub.add_parser("may-start").set_defaults(fn=cmd_may_start)
    p = sub.add_parser("key")
    p.add_argument("room")
    p.add_argument("keys", nargs="*")
    p.set_defaults(fn=cmd_key)
    for name, fn in (("type", cmd_type), ("send", cmd_send)):
        p = sub.add_parser(name)
        p.add_argument("room")
        p.add_argument("text")
        p.set_defaults(fn=fn)
    for name, fn in (("alive", cmd_alive), ("screen", cmd_screen), ("stop", cmd_stop),
                     ("brief", cmd_brief), ("replies", cmd_replies)):
        p = sub.add_parser(name)
        p.add_argument("room")
        p.set_defaults(fn=fn)
    p = sub.add_parser("list")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_list)
    args = ap.parse_args(argv)
    try:
        return args.fn(args) or 0
    except Fail as e:
        print(f"room-session: {e}", file=sys.stderr)
        return e.code
    except subprocess.CalledProcessError as e:
        print(f"room-session: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
