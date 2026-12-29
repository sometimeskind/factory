"""One factory run as a pod on silhouette (homelab#4672): start it, read where it is, keep its
cap, renew its GitHub token, collect what it left and remove it. `runner.py` calls this, through
`pods.py`, for a stage whose `runs_on` is `silhouette` (homelab#4677). A run of any other stage is a
unit of pilot's.

What runs in the pod, and what each `exec` verb and exit status means, is
`images/factory-run/README.md`, the contract this goes by. The namespace, the account and the
proxies are `deploy/silhouette/README.md`'s.

**What the caller keeps.** Nothing is written here, and the account may not list Secrets, so a run
that is forgotten leaves its Secrets behind. The caller has a record of the run before `start`,
and drops it once `remove` has returned. Every name comes from the run ID, so `remove` needs
nothing else.

| Step | Call |
|---|---|
| Start | `start`. When it raises, all it made is removed. `NotRemoved` says that this failed too: call `remove` again |
| Each tick | `read`, then `keep_cap`. When that answers True the dispatcher has stopped the run: keep that, and pass it to every later `read` |
| The GitHub token is about to end | `renew`, which replaces the one Secret that holds it |
| The run has ended | `collect` (and `out`), then `remove` |
| It ended with nothing to collect (`setup-failed`, `failed`, `gone`) | `remove` |

**The run's Secrets**, all mounted as one directory:

| Secret | Holds | Made by |
|---|---|---|
| `login-<run>` | The Claude login | `factory-run login`, root's, which gets this account's API token on stdin. The login is never read here |
| `github-<run>` | `github-token` alone: an update replaces all of a Secret, so a renewal can lose nothing else | This |
| `credentials-<run>` | The caller's other files (`CREDENTIALS`) | This |

The run's board token is none of them and is refused: it stays with the dispatcher.

**The API is reached with `kubectl`**, as the dispatcher's account. Each request but an `exec` is a
`--raw` one, so it is the one request it says and no other: `kubectl replace` would read the Secret
first, which the account may not. No credential is ever an argument or part of an error.

**What the pod says is not trusted.** Whether its container runs, and how it ended, is the API's
word. What it left is checked here for its names and sizes, as pilot's wrapper does, and its result
is still to be checked by the runner (`result_check.py`), as any run's.
"""

import contextlib
import hashlib
import io
import json
import re
import subprocess
import tarfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from .config import RUN_IMAGE
from .runner import (
    COLLECT_MAX_BYTES,
    COLLECT_REFUSED_EXIT,
    COLLECTED,
    EGRESS_COLLECTED,
    GRAFANA_GATE,
    KIT_MAX_BYTES,
    RUN_ID,
    CollectRefused,
    NotRemoved,
    RunnerError,
    Sudo,
    sudo_wrapper,
)
from .secret import Secret

NAMESPACE = "factory-runs"
# core's kubeconfig of the account factory-runs/factory-dispatcher (homelab#4665).
KUBECONFIG = "~/.kube/silhouette-dispatcher.yaml"
CONTAINER = "run"
LAUNCHER = "/usr/local/libexec/factory/factory-run-pod"
CREDENTIALS_DIR = "/run/credentials/factory-run"
WRITABLE = {"tmp": "/tmp", "home": "/var/home/factory"}
UID = 1000
# Each stage's egress proxy, by its Service's fixed address.
PROXIES = {
    "approver": "10.96.0.80:3128",
    "assess": "10.96.0.81:3128",
    "deploy-check": "10.96.0.82:3128",
    "digest": "10.96.0.83:3128",
    "health": "10.96.0.84:3128",
    "incident": "10.96.0.85:3128",
    "plan": "10.96.0.86:3128",
    "postmortem": "10.96.0.90:3128",
    "retro": "10.96.0.87:3128",
    "review": "10.96.0.88:3128",
    "work": "10.96.0.89:3128",
}

# The credential files a caller may give. Not `claude-token`, which `factory-run login` makes.
GITHUB_TOKEN = "github-token"
CREDENTIALS = frozenset({GITHUB_TOKEN, "github-read-token", "gateway-token", "kubeconfig"})

# From the cap to the pod's own deadline. The cap counts from the container's start (`keep_cap`), so
# the kit and the setup are inside it, which a unit's cap leaves out. The deadline counts from the
# pod's start: beyond the cap come the image's pull before it, and after it the tick that stops the
# run and the one that collects it. Past the deadline the results are gone.
BEYOND_CAP = timedelta(minutes=30)
CAP_MAX_MINUTES = 1440
# How long a start waits for the container, the image's first pull included.
READY_SECONDS = 180
POLL_SECONDS = 1.0
# An exec can be cut off: it is asked this often in all.
ATTEMPTS = 3
REQUEST_SECONDS = 40
EXEC_SECONDS = 60
# Bounds on what is read. The files' are the wrapper's and the launcher's (FILE_MAX, EGRESS_MAX,
# OUT_MAX).
OBJECT_MAX_BYTES = 1024 * 1024
STATE_MAX_BYTES = 4096
ERROR_MAX_BYTES = 64 * 1024
OUT_MAX_BYTES = 16 * 1024 * 1024
FILE_MAX_BYTES = 256 * 1024
EGRESS_MAX_BYTES = 512 * 1024
FILE_LIMITS = {name: EGRESS_MAX_BYTES if name in EGRESS_COLLECTED else FILE_MAX_BYTES for name in COLLECTED}
OUT_FILES = frozenset({"harness.out", "comment.md"})

# Where a run is (RunState.name). The launcher's own words first; a container that has not started
# is WAITING too.
WAITING, SETUP, RUNNING, ENDED = "waiting", "setup", "running", "ended"
# The container ended by itself, with nothing to collect: the harness never started, or the
# launcher failed or was killed.
SETUP_FAILED, FAILED = "setup-failed", "failed"
# There is no such pod, or it is being deleted.
GONE = "gone"
GOING = frozenset({WAITING, SETUP, RUNNING})
SETUP_FAILED_EXIT = 1
STOPPED_EXIT = 143


class ApiError(RunnerError):
    """The API refused a request, or did not answer it. `reason` is its word for why, or ""."""

    def __init__(self, said: str, reason: str) -> None:
        super().__init__(said)
        self.reason = reason


@dataclass(frozen=True)
class Done:
    """How a command ended: its status (negative when it was killed) and what it said."""

    code: int
    out: bytes = b""
    err: bytes = b""

    def why(self) -> str:
        lines = self.err.decode("utf-8", "replace").strip().splitlines()
        return lines[-1][:200] if lines else f"exit {self.code}"


# kubectl's arguments, its stdin, the seconds it may take and the bytes of stdout that are read.
Kubectl = Callable[[list[str], bytes, float, int], Done]


def run_kubectl(kubeconfig: Path, args: list[str], stdin: bytes, timeout: float, limit: int) -> Done:
    """Run kubectl and read at most `limit` bytes and one more of its stdout. One that says more,
    or takes longer than `timeout` seconds, is killed."""
    command = ["kubectl", f"--kubeconfig={kubeconfig}", *args]
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise RunnerError(f"kubectl can't be run: {exc.strerror}") from None
    said: list[bytes] = []

    def feed() -> None:
        # One that ended without reading it all broke the pipe: its status says why.
        with contextlib.suppress(OSError):
            process.stdin.write(stdin)
        with contextlib.suppress(OSError):
            process.stdin.close()

    def listen() -> None:
        said.append(process.stderr.read(ERROR_MAX_BYTES))

    threads = [threading.Thread(target=target, daemon=True) for target in (feed, listen)]
    timer = threading.Timer(timeout, process.kill)
    try:
        for thread in (*threads, timer):
            thread.start()
        out = process.stdout.read(limit + 1)
        if len(out) > limit:
            process.kill()
        process.wait()
        for thread in threads:
            thread.join()
    finally:
        timer.cancel()
        process.kill()
        process.wait()
        process.stdout.close()
        process.stderr.close()
    return Done(process.returncode, out, b"".join(said))


@dataclass(frozen=True)
class PodRun:
    """One run, ready to start."""

    run_id: str
    # The stage's cap, which `keep_cap` keeps.
    cap_minutes: int
    # The run image, by digest (config.RUN_IMAGE).
    image: str
    # `runner.kit`'s tar.
    kit: bytes = field(repr=False)
    # The run's credential files but the login, by name (CREDENTIALS).
    credentials: Mapping[str, Secret] = field(default_factory=dict)


@dataclass(frozen=True)
class RunState:
    """Where a run is."""

    name: str
    # The harness's for ENDED, the container's for SETUP_FAILED and FAILED.
    exit_status: int | None = None
    # The dispatcher stopped the run, and that is how it ended. Never the pod's word alone.
    stopped: bool = False
    # When the container started, by the API.
    started_at: datetime | None = None
    # Why, for the log. It may be the end of the container's own output.
    detail: str = ""


def stage_of(run_id: str) -> str:
    """The stage in a run ID. Raises for what is no run ID, or a stage with no proxy."""
    stage = run_id.rsplit("-", 2)[0]
    if not RUN_ID.fullmatch(run_id) or stage not in PROXIES:
        raise RunnerError(f"{run_id[:80]} is not the ID of a run that can be a pod")
    return stage


def pod_name(run_id: str) -> str:
    # A Kubernetes name has no upper case.
    return f"run-{run_id.lower()}"


def login_secret(run_id: str) -> str:
    """The name `factory-run login` gives it."""
    return f"login-{run_id.lower()}"


def github_secret(run_id: str) -> str:
    return f"github-{run_id.lower()}"


def credentials_secret(run_id: str) -> str:
    return f"credentials-{run_id.lower()}"


def secret_manifest(name: str, files: Mapping[str, Secret]) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": NAMESPACE},
        "type": "Opaque",
        "stringData": {file: value.reveal() for file, value in files.items()},
    }


def pod_manifest(run: PodRun, secrets: list[str]) -> dict[str, Any]:
    """The run's pod, as `images/factory-run/README.md` has it, with `secrets` as the one
    credentials directory."""
    stage = stage_of(run.run_id)
    environment = {"HTTPS_PROXY": f"http://{run.run_id}:x@{PROXIES[stage]}", "NO_PROXY": GRAFANA_GATE}
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name(run.run_id),
            "namespace": NAMESPACE,
            # What the Grafana gate and the egress policies know a run's pod by.
            "labels": {"factory.prins.id/run": run.run_id, "factory.prins.id/stage": stage},
        },
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": int((timedelta(minutes=run.cap_minutes) + BEYOND_CAP).total_seconds()),
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": UID,
                "runAsGroup": UID,
                "fsGroup": UID,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": CONTAINER,
                    "image": run.image,
                    # Not `command`: the image's entrypoint, tini, has to be PID 1.
                    "args": [LAUNCHER, "run", run.run_id],
                    "env": [{"name": name, "value": value} for name, value in environment.items()],
                    # Why a setup failed, for an account that can't read logs.
                    "terminationMessagePolicy": "FallbackToLogsOnError",
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "volumeMounts": [
                        *({"name": name, "mountPath": path} for name, path in WRITABLE.items()),
                        {"name": "credentials", "mountPath": CREDENTIALS_DIR, "readOnly": True},
                    ],
                }
            ],
            "volumes": [
                *({"name": name, "emptyDir": {}} for name in WRITABLE),
                {
                    "name": "credentials",
                    "projected": {"defaultMode": 0o440, "sources": [{"secret": {"name": name}} for name in secrets]},
                },
            ],
        },
    }


def _time(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else None


def _of_pod(pod: dict[str, Any] | None) -> RunState | None:
    """Where a run is by its pod as the API has it, or None when its container runs: the launcher
    says the rest. `stopped` is not filled in."""
    if pod is None or pod["metadata"].get("deletionTimestamp"):
        return RunState(GONE)
    status = pod.get("status") or {}
    containers = status.get("containerStatuses") or []
    state = next((each.get("state") or {} for each in containers if each.get("name") == CONTAINER), {})
    over = state.get("terminated")
    if over is None and status.get("phase") not in ("Failed", "Succeeded"):
        if "running" in state:
            return None
        return RunState(WAITING, detail=str((state.get("waiting") or {}).get("reason") or ""))
    over = over or {}
    # The pod's own reason (its deadline, an eviction) comes first: a launcher that kept the results
    # until then exits with the harness's status, which can be that of a failed setup.
    reason = status.get("reason")
    code = over.get("exitCode")
    message = str(over.get("message") or "").strip().splitlines()
    return RunState(
        SETUP_FAILED if code == SETUP_FAILED_EXIT and not reason else FAILED,
        exit_status=code,
        started_at=_time(over.get("startedAt")),
        detail=str(reason or (message[-1] if message else over.get("reason") or ""))[:200],
    )


def _started_at(pod: dict[str, Any]) -> datetime | None:
    for each in pod["status"]["containerStatuses"]:
        if each.get("name") == CONTAINER:
            return _time((each["state"]["running"] or {}).get("startedAt"))
    return None


def _of_launcher(out: bytes) -> tuple[str, int | None] | None:
    """The launcher's `state` answer as a name and an exit status, or None when it is not whole."""
    try:
        said = json.loads(out)
    except (ValueError, RecursionError):
        return None
    if not isinstance(said, dict):
        return None
    name, status = said.get("state"), said.get("exit_status")
    if name == ENDED:
        return (ENDED, status) if type(status) is int else None
    return (name, None) if name in (WAITING, SETUP, RUNNING) else None


def _files(data: bytes) -> dict[str, bytes] | None:
    """The files of a `collect` tar, or None when it was cut off. A name with something else than a
    regular file within its size is refused. Any other name is left out."""
    files: dict[str, bytes] = {}
    end = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for member in archive.getmembers():
                end = member.offset_data + -(-member.size // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE
                if member.name not in FILE_LIMITS:
                    continue
                if not member.isreg() or member.issparse() or member.name in files:
                    raise CollectRefused(f"{member.name} is not one regular file")
                if member.size > FILE_LIMITS[member.name]:
                    raise CollectRefused(f"{member.name} is over {FILE_LIMITS[member.name]} bytes")
                handle = archive.extractfile(member)
                files[member.name] = handle.read() if handle else b""
    except (tarfile.TarError, ValueError):
        return None
    # A tar ends with two blocks of zeros. One that was cut between two files reads as whole but
    # for that.
    rest = data[end:]
    return files if len(rest) >= 2 * tarfile.BLOCKSIZE and not rest.strip(b"\0") else None


class PodRunner:
    """Every call blocks, as `runner.sudo_wrapper` does: the tick calls them in a thread."""

    def __init__(
        self,
        *,
        kubectl: Kubectl | None = None,
        sudo: Sudo = sudo_wrapper,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._kubectl = kubectl or partial(run_kubectl, Path(KUBECONFIG).expanduser())
        self._sudo = sudo
        self._clock = clock
        self._sleep = sleep

    # --- The API ----------------------------------------------------------------------------------

    def _request(self, verb: str, resource: str, name: str, body: dict[str, Any] | None = None) -> bytes:
        """One request for one object. `verb` is the API's own."""
        path = f"/api/v1/namespaces/{NAMESPACE}/{resource}"
        if verb != "create":
            path += f"/{name}"
        command = {"get": "get", "create": "create", "update": "replace", "delete": "delete"}[verb]
        stdin = b"" if body is None else json.dumps(body).encode()
        args = [command, "--raw", path, *([] if body is None else ["-f", "-"]), "--request-timeout=30s"]
        done = self._kubectl(args, stdin, REQUEST_SECONDS, OBJECT_MAX_BYTES)
        if done.code != 0:
            found = re.search(rb"Error from server \((\w+)\)", done.err)
            reason = found[1].decode() if found else ""
            # What the API says of a Secret could hold some of it: its one word only.
            said = done.why() if resource != "secrets" else reason or f"exit {done.code}"
            raise ApiError(f"{verb} {resource} {name}: {said}", reason)
        return done.out

    def _pod(self, run_id: str) -> dict[str, Any] | None:
        try:
            pod = json.loads(self._request("get", "pods", pod_name(run_id)))
        except ApiError as exc:
            if exc.reason == "NotFound":
                return None
            raise
        except ValueError:
            raise RunnerError(f"get pods {pod_name(run_id)}: not an object") from None
        return pod

    def _exec(self, run_id: str, verb: str, *args: str, stdin: bytes = b"", limit: int = STATE_MAX_BYTES) -> Done:
        """One of the launcher's verbs in the run's container. kubectl ends with the verb's status."""
        command = ["exec", f"--namespace={NAMESPACE}", pod_name(run_id), f"--container={CONTAINER}"]
        if stdin:
            command.append("--stdin")
        return self._kubectl([*command, "--", LAUNCHER, verb, run_id, *args], stdin, EXEC_SECONDS, limit)

    def _bearer(self) -> bytes:
        """This account's own API token, from its kubeconfig: what `factory-run login` asks for."""
        args = ["config", "view", "--raw", "--minify", "--output=jsonpath={.users[0].user.token}"]
        done = self._kubectl(args, b"", REQUEST_SECONDS, OBJECT_MAX_BYTES)
        token = done.out.strip()
        if done.code != 0 or not token:
            raise RunnerError("the dispatcher's kubeconfig for silhouette has no token")
        return token

    # --- Start ------------------------------------------------------------------------------------

    def start(self, run: PodRun) -> None:
        """Create the run's Secrets and its pod and hand it the kit. Its setup may still fail, which
        `read` says. When this raises, nothing of the run is left, unless it raises NotRemoved."""
        stage_of(run.run_id)
        if not RUN_IMAGE.fullmatch(run.image):
            raise RunnerError("the run image is not named by its digest")
        if not 1 <= run.cap_minutes <= CAP_MAX_MINUTES:
            raise RunnerError(f"a cap is 1 to {CAP_MAX_MINUTES} minutes")
        if not 0 < len(run.kit) <= KIT_MAX_BYTES:
            raise RunnerError(f"a kit is 1 to {KIT_MAX_BYTES} bytes")
        unknown = sorted(run.credentials.keys() - CREDENTIALS)
        if unknown:
            raise RunnerError(f"not a credential the caller gives a run: {', '.join(unknown)}")
        # Before anything is made, since a failed start removes the run by its ID.
        if self._pod(run.run_id) is not None:
            raise RunnerError(f"{pod_name(run.run_id)} is there already: a run ID starts once")
        try:
            self._create(run)
            self._wait_running(run.run_id)
            self._put(run.run_id, run.kit)
        except Exception as exc:
            try:
                self.remove(run.run_id)
            except NotRemoved as left:
                raise NotRemoved(f"{exc}; {left}") from exc
            raise

    def _create(self, run: PodRun) -> None:
        secrets = [login_secret(run.run_id)]
        self._sudo(["login", run.run_id], self._bearer())
        github = {name: value for name, value in run.credentials.items() if name == GITHUB_TOKEN}
        others = {name: value for name, value in run.credentials.items() if name != GITHUB_TOKEN}
        for name, files in ((github_secret(run.run_id), github), (credentials_secret(run.run_id), others)):
            if files:
                self._request("create", "secrets", name, secret_manifest(name, files))
                secrets.append(name)
        self._request("create", "pods", pod_name(run.run_id), pod_manifest(run, secrets))

    def _wait_running(self, run_id: str) -> None:
        deadline = self._clock() + READY_SECONDS
        while True:
            state = _of_pod(self._pod(run_id))
            if state is None:
                return
            if state.name != WAITING:
                raise RunnerError(f"{pod_name(run_id)} is {state.name}: {state.detail or 'no reason given'}")
            if self._clock() >= deadline:
                raise RunnerError(f"{pod_name(run_id)} did not start in {READY_SECONDS} s: {state.detail or 'no reason given'}")
            self._sleep(POLL_SECONDS)

    def _put(self, run_id: str, kit: bytes) -> None:
        """Hand over the kit until the launcher has it. An answer can be lost with the kit there, and
        a second kit is refused, so the launcher's state is what counts."""
        digest = hashlib.sha256(kit).hexdigest()
        for _ in range(ATTEMPTS):
            done = self._exec(run_id, "put", str(len(kit)), digest, stdin=kit)
            # The launcher looks for it twice a second.
            self._sleep(POLL_SECONDS)
            state = self.read(run_id)
            if state.name in (SETUP, RUNNING, ENDED):
                return
            if state.name != WAITING:
                raise RunnerError(f"{pod_name(run_id)} is {state.name}: {state.detail or 'no reason given'}")
        raise RunnerError(f"{pod_name(run_id)} did not take its kit: {done.why()}")

    # --- While it runs ----------------------------------------------------------------------------

    def read(self, run_id: str, *, stopped: bool = False) -> RunState:
        """Where the run is. `stopped` is whether the dispatcher stopped it: the agent can make a run
        look stopped, so the pod's word for it is not passed on."""
        said = "no answer"
        for attempt in range(ATTEMPTS):
            if attempt:
                self._sleep(POLL_SECONDS)
            # Each time: a container that has ended meanwhile answers no exec.
            pod = self._pod(run_id)
            state = _of_pod(pod)
            if state is None:
                done = self._exec(run_id, "state")
                answer = _of_launcher(done.out) if done.code == 0 else None
                if answer is None:
                    said = done.why()
                    continue
                state = RunState(answer[0], exit_status=answer[1], started_at=_started_at(pod))
            by_us = stopped and state.exit_status == STOPPED_EXIT
            return RunState(state.name, state.exit_status, by_us, state.started_at, state.detail)
        raise RunnerError(f"{pod_name(run_id)} did not say where it is: {said}")

    def keep_cap(self, run_id: str, state: RunState, cap_minutes: int, now: datetime) -> bool:
        """Stop the run when its container has run for the cap, the setup included. Whether it did: the
        end then shows in `read` within half a minute or so, and the results can be collected. When it
        raises, the stop may have reached the run all the same."""
        if state.name not in GOING or state.started_at is None or now - state.started_at < timedelta(minutes=cap_minutes):
            return False
        self.stop(run_id)
        return True

    def stop(self, run_id: str) -> None:
        """Stop the harness and keep what it left. A run that is over stays as it is."""
        for attempt in range(ATTEMPTS):
            if attempt:
                self._sleep(POLL_SECONDS)
            done = self._exec(run_id, "stop")
            if done.code == 0 or self.read(run_id).name not in GOING:
                return
        raise RunnerError(f"{pod_name(run_id)} was not stopped: {done.why()}")

    def renew(self, run_id: str, token: Secret) -> None:
        """Replace the run's GitHub token. It is in the pod's mount a minute or two later. A run that
        started without one, or was removed, gets none: an update makes no Secret."""
        stage_of(run_id)
        name = github_secret(run_id)
        self._request("update", "secrets", name, secret_manifest(name, {GITHUB_TOKEN: token}))

    # --- Its end ----------------------------------------------------------------------------------

    def _ask(self, run_id: str, limit: int, *verb: str) -> bytes | None:
        """What `collect` or `out` answers, or None when it was cut off."""
        done = self._exec(run_id, *verb, limit=limit)
        if len(done.out) > limit:
            raise CollectRefused(f"{pod_name(run_id)} sent more than {limit} bytes")
        if done.code == COLLECT_REFUSED_EXIT:
            raise CollectRefused(f"{pod_name(run_id)}: {done.why()}")
        return done.out if done.code == 0 else None

    def collect(self, run_id: str) -> dict[str, bytes]:
        """What an ended run left, by the names and within the sizes of pilot's `factory-run
        collect`. Raises CollectRefused, the run's own outcome, for anything else under those names.
        May be repeated."""
        for attempt in range(ATTEMPTS):
            if attempt:
                self._sleep(POLL_SECONDS)
            data = self._ask(run_id, COLLECT_MAX_BYTES, "collect")
            files = None if data is None else _files(data)
            if files is not None:
                return files
        raise RunnerError(f"{pod_name(run_id)} was not collected: its answer was cut off")

    def out(self, run_id: str, name: str) -> bytes:
        """The end of one of an ended run's OUT_FILES, or nothing when it left none. Unlike a tar,
        these have no end to tell a cut answer by, but kubectl's status."""
        if name not in OUT_FILES:
            raise RunnerError("out hands back harness.out or comment.md")
        for attempt in range(ATTEMPTS):
            if attempt:
                self._sleep(POLL_SECONDS)
            data = self._ask(run_id, OUT_MAX_BYTES, "out", name)
            if data is not None:
                return data
        raise RunnerError(f"{pod_name(run_id)} did not hand back {name}: its answer was cut off")

    def remove(self, run_id: str) -> None:
        """Delete the run's pod and each Secret it can have, whether or not it is known to be there:
        `factory-run login` can report a failure and have made its Secret. What is not there is
        removed already. Raises NotRemoved once all were tried, when one is still there."""
        stage_of(run_id)
        left = []
        for resource, name in (
            ("pods", pod_name(run_id)),
            ("secrets", login_secret(run_id)),
            ("secrets", github_secret(run_id)),
            ("secrets", credentials_secret(run_id)),
        ):
            try:
                self._request("delete", resource, name)
            except RunnerError as exc:
                if not (isinstance(exc, ApiError) and exc.reason == "NotFound"):
                    left.append(str(exc))
        if left:
            raise NotRemoved(f"not removed: {'; '.join(left)}")
