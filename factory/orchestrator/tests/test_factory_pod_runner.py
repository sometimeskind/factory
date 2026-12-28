"""homelab#4672: one run as a pod on silhouette (orchestrator/pod_runner.py).

The API is a fake that answers only what the dispatcher's Role in deploy/silhouette/factory-runs/
grants. It is reached through a stand-in for kubectl, and once through the real one, over HTTP, so
the requests kubectl makes of its own are held to the Role too. The pod is a script of answers, and
in the last tests the launcher itself (images/factory-run/factory-run-pod.sh). No cluster is reached
and no container is started."""

import hashlib
import io
import json
import re
import subprocess
import tarfile
import threading
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml
from test_factory_run_image import RUN, SLOW, tar_of, wait_until
from test_factory_run_image import Pod as Launcher
from test_factory_run_image import kit as a_kit

from factory.orchestrator import pod_runner, runner
from factory.orchestrator.pod_runner import (
    ENDED,
    FAILED,
    GONE,
    RUNNING,
    SETUP,
    SETUP_FAILED,
    WAITING,
    Done,
    NotRemoved,
    PodRun,
    PodRunner,
    RunState,
)
from factory.orchestrator.runner import CollectRefused, RunnerError
from factory.orchestrator.secret import Secret

ROOT = Path(__file__).resolve().parents[3]
SILHOUETTE = ROOT / "deploy" / "silhouette"
NAME = RUN.lower()
POD, LOGIN, GITHUB, CREDENTIALS = f"run-{NAME}", f"login-{NAME}", f"github-{NAME}", f"credentials-{NAME}"
IMAGE = "ghcr.io/sometimeskind/factory-run:latest@sha256:" + "a" * 64
BEARER = "the-dispatcher-token"
CLAUDE = "the-claude-login"
STARTED = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
CAP = 30
KIT = a_kit()
GIVEN = {
    "github-token": Secret("github-1"),
    "github-read-token": Secret("read-1"),
    "gateway-token": Secret("gateway-1"),
    "kubeconfig": Secret("apiVersion: v1\nkind: Config\n"),
}


def documents(path):
    return [doc for doc in yaml.safe_load_all(path.read_text()) if doc]


def granted():
    """What the dispatcher's Role grants, as (resource, verb)."""
    (role,) = [doc for doc in documents(SILHOUETTE / "factory-runs" / "dispatcher.yaml") if doc["kind"] == "Role"]
    return {(resource, verb) for rule in role["rules"] for resource in rule["resources"] for verb in rule["verbs"]}


# --- The fakes --------------------------------------------------------------------------------


class Script:
    """The launcher in a pod, as a script of answers."""

    def __init__(self):
        self.kit = None
        self.now = {"state": "waiting"}
        # What the launcher says once the kit is there.
        self.then = {"state": "running"}
        self.files = {"result.json": "{}", "harness.tail": "the tail"}
        self.collected = None
        # Verbs whose next answers are cut off, after the verb did its work or before.
        self.lost = []
        self.cut = []
        self.verbs = []

    def exec(self, verb, run_id, *args, stdin=b""):
        assert run_id == RUN
        self.verbs.append(verb)
        if verb in self.cut:
            self.cut.remove(verb)
            return Done(137, b"", b"command terminated with exit code 137")
        done = getattr(self, verb)(*args, stdin=stdin)
        if verb in self.lost:
            self.lost.remove(verb)
            return Done(1, done.out[:-1500], b"error: the connection was lost")
        return done

    def put(self, size, digest, stdin):
        if self.kit is not None:
            return Done(2, b"", b"factory-run-pod: it has its kit")
        if (int(size), digest) != (len(stdin), hashlib.sha256(stdin).hexdigest()):
            return Done(2, b"", b"factory-run-pod: the kit did not arrive whole")
        self.kit, self.now = stdin, self.then
        return Done(0)

    def state(self, stdin):
        return Done(0, json.dumps(self.now).encode() + b"\n")

    def stop(self, stdin):
        if self.now["state"] != "ended":
            self.now = {"state": "ended", "exit_status": 143, "stopped": True}
        return Done(0)

    def collect(self, stdin):
        return self.collected or Done(0, tar_of(self.files))

    def out(self, name, stdin):
        return Done(0, self.files.get(name, "").encode())


# The API's verb for a method. A GET's depends on the path.
VERBS = {"POST": "create", "PUT": "update", "DELETE": "delete", "PATCH": "patch"}


class FakeApi:
    """silhouette's API for the pods and Secrets of factory-runs. It answers 403 to what the Role
    does not grant, and keeps it in `refused`."""

    PATH = re.compile(r"/api/v1/(?:namespaces/factory-runs/)?(pods|secrets)(?:/([a-z0-9.-]+))?(/[a-z]+)?(?:\?.*)?")

    def __init__(self):
        self.granted = granted()
        self.objects = {}
        self.asked = []
        self.refused = []
        # (verb, name) -> the reason it fails with, after it was done when `late` has it.
        self.failing = {}
        self.late = set()
        self.status = {"phase": "Running", "containerStatuses": [
            {"name": "run", "state": {"running": {"startedAt": "2026-12-28T12:00:00Z"}}}]}
        self.pod = Script()
        self.created = lambda pod: None

    def ask(self, resource, verb, name=None):
        """Whether the Role grants it."""
        self.asked.append((resource, verb, name))
        if (resource, verb) in self.granted:
            return True
        self.refused.append((resource, verb, name))
        return False

    def request(self, method, path, body=b""):
        """An HTTP status and an object."""
        found = self.PATH.fullmatch(path)
        if found is None:
            self.refused.append((method, path))
            return self.error(403, "Forbidden")
        resource, name, sub = found[1], found[2], found[3] or ""
        verb = VERBS.get(method) or ("get" if name else "list")
        if not self.ask(resource + sub, verb, name):
            return self.error(403, "Forbidden")
        if sub:
            return self.error(400, "BadRequest")
        if verb == "list":
            return 200, {"kind": "List", "items": []}
        sent = json.loads(body) if verb in ("create", "update") else None
        if verb == "create":
            name = sent["metadata"]["name"]
        reason = self.failing.get((verb, name))
        if reason and (verb, name) not in self.late:
            return self.error(500, reason)
        key = (resource, name)
        if verb == "create":
            if key in self.objects:
                return self.error(409, "AlreadyExists")
        elif key not in self.objects:
            return self.error(404, "NotFound")
        if verb == "delete":
            answer = self.objects.pop(key)
        elif verb == "get":
            answer = self.objects[key] | {"status": self.status}
        else:
            # An update replaces all of it.
            answer = self.objects[key] = sent
        if (verb, resource) == ("create", "pods"):
            self.created(sent)
        return self.error(500, reason) if reason else (200, answer)

    @staticmethod
    def error(code, reason):
        return code, {"kind": "Status", "apiVersion": "v1", "metadata": {}, "status": "Failure", "reason": reason, "code": code,
                      "message": f"it was {reason}, and the object holds github-1"}

    def kubectl(self, args, stdin, timeout, limit):
        """The stand-in for kubectl: `config view`, the `--raw` requests and `exec`."""
        assert not any(value.reveal() in " ".join(args) for value in [*GIVEN.values(), Secret(BEARER), Secret(CLAUDE)])
        if args[:2] == ["config", "view"]:
            return Done(0, BEARER.encode())
        if args[0] == "exec":
            assert args[1] == "--namespace=factory-runs" and args[3] == "--container=run"
            assert ("--stdin" in args) == bool(stdin)
            words = args[args.index("--") + 1:]
            assert words[0] == "/usr/local/libexec/factory/factory-run-pod"
            # kubectl reads the pod, then upgrades a GET (a websocket) or a POST (SPDY).
            if not all([self.ask("pods", "get", args[2]), self.ask("pods/exec", "get", args[2]), self.ask("pods/exec", "create", args[2])]):
                return Done(1, b"", b"Error from server (Forbidden): no")
            if ("pods", args[2]) not in self.objects:
                return Done(1, b"", b"Error from server (NotFound): no such pod")
            done = self.pod.exec(*words[1:], stdin=stdin)
            return Done(done.code, done.out[:limit + 1], done.err)
        assert args[1] == "--raw"
        method = {"get": "GET", "create": "POST", "replace": "PUT", "delete": "DELETE"}[args[0]]
        assert (args[3:5] == ["-f", "-"]) == (method in ("POST", "PUT"))
        code, answer = self.request(method, args[2], stdin)
        if code >= 400:
            return Done(1, b"", f"Error from server ({answer['reason']}): {answer['message']}".encode())
        return Done(0, json.dumps(answer).encode())

    def files(self, name):
        return self.objects[("secrets", name)]["stringData"]


class Sudo:
    """`factory-run login`: root's one create, with the token it was given."""

    def __init__(self, api, how="made"):
        self.api, self.how, self.calls = api, how, []

    def __call__(self, args, stdin):
        self.calls.append((args, stdin))
        assert args == ["login", RUN]
        if self.how != "refused":
            body = {"kind": "Secret", "metadata": {"name": LOGIN}, "stringData": {"claude-token": CLAUDE}}
            self.api.request("POST", "/api/v1/namespaces/factory-runs/secrets", json.dumps(body).encode())
        if self.how == "timed out":
            raise subprocess.TimeoutExpired(["sudo", *args], 60)
        if self.how != "made":
            raise RunnerError("factory-run login failed (1): the request to silhouette failed")
        return b""


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def api():
    """The fake API. No test may ask it for what the Role does not grant."""
    made = FakeApi()
    yield made
    assert made.refused == []


@pytest.fixture
def sudo(api):
    return Sudo(api)


@pytest.fixture
def pods(api, sudo):
    clock = Clock()
    return PodRunner(kubectl=api.kubectl, sudo=sudo, clock=clock, sleep=clock.sleep)


def a_run(**changes):
    return PodRun(**({"run_id": RUN, "cap_minutes": CAP, "image": IMAGE, "kit": KIT, "credentials": GIVEN} | changes))


# --- Start ------------------------------------------------------------------------------------


def test_a_start_makes_the_secrets_and_the_pod_and_hands_over_the_kit(api, sudo, pods):
    pods.start(a_run())
    # The login comes from the wrapper, which got this account's token and nothing else.
    assert sudo.calls == [(["login", RUN], BEARER.encode())]
    assert set(api.objects) == {("pods", POD), ("secrets", LOGIN), ("secrets", GITHUB), ("secrets", CREDENTIALS)}
    assert api.files(LOGIN) == {"claude-token": CLAUDE}
    assert api.files(GITHUB) == {"github-token": "github-1"}
    assert api.files(CREDENTIALS) == {
        "github-read-token": "read-1", "gateway-token": "gateway-1", "kubeconfig": "apiVersion: v1\nkind: Config\n"}
    # The Secrets are there before the pod that mounts them, and the kit comes last.
    assert [name for _, verb, name in api.asked if verb == "create"][:4] == [None, None, None, None]
    assert [resource for resource, verb, _ in api.asked if verb == "create"][:4] == ["secrets", "secrets", "secrets", "pods"]
    assert api.pod.kit == KIT
    assert pods.read(RUN) == RunState(RUNNING, started_at=STARTED)


def test_the_pod_follows_the_contract(api, pods):
    pods.start(a_run())
    pod = api.objects[("pods", POD)]
    assert pod["metadata"] == {
        "name": POD, "namespace": "factory-runs",
        "labels": {"factory.prins.id/run": RUN, "factory.prins.id/stage": "work"}}
    spec = pod["spec"]
    (container,) = spec["containers"]
    assert container["image"] == IMAGE
    # The image's entrypoint, tini, stays PID 1.
    assert container["args"] == ["/usr/local/libexec/factory/factory-run-pod", "run", RUN]
    assert "command" not in container and "shareProcessNamespace" not in spec
    assert spec["restartPolicy"] == "Never"
    assert spec["activeDeadlineSeconds"] > (CAP + 9) * 60, "the kit, the setup and the cap fit, with time to collect"
    assert container["terminationMessagePolicy"] == "FallbackToLogsOnError"
    assert container["env"] == [
        {"name": "HTTPS_PROXY", "value": f"http://{RUN}:x@10.96.0.89:3128"}, {"name": "NO_PROXY", "value": "10.96.0.64"}]
    assert spec["automountServiceAccountToken"] is False and "serviceAccountName" not in spec
    # The credentials are one read-only mount, whole, so that a renewal reaches it.
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    mounts = {mount["mountPath"]: mount for mount in container["volumeMounts"]}
    assert set(mounts) == {"/tmp", "/var/home/factory", "/run/credentials/factory-run"}
    assert not [mount for mount in mounts.values() if "subPath" in mount]
    credentials = mounts["/run/credentials/factory-run"]
    assert credentials["readOnly"] is True
    assert volumes[credentials["name"]]["projected"]["sources"] == [
        {"secret": {"name": name}} for name in (LOGIN, GITHUB, CREDENTIALS)]
    assert volumes[credentials["name"]]["projected"]["defaultMode"] == 0o440
    assert all(volumes[mounts[path]["name"]] == {"name": mounts[path]["name"], "emptyDir": {}} for path in ("/tmp", "/var/home/factory"))
    assert (spec["securityContext"]["runAsUser"], spec["securityContext"]["fsGroup"], spec["securityContext"]["runAsNonRoot"]) == (1000, 1000, True)
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}}


def test_no_credential_is_in_the_pod_s_spec_or_a_repr(api, pods):
    pods.start(a_run())
    seen = json.dumps(api.objects[("pods", POD)]) + repr(a_run())
    assert not [value for value in (*(given.reveal() for given in GIVEN.values()), CLAUDE, BEARER) if value in seen]


def test_the_proxies_are_the_services_addresses():
    kustomized = {}
    for directory in (SILHOUETTE / "factory-runs" / "stages").iterdir():
        text = (directory / "kustomization.yaml").read_text()
        (kustomized[directory.name],) = re.findall(r"10\.96\.0\.\d+", text)
    assert {stage: f"{address}:3128" for stage, address in kustomized.items()} == pod_runner.PROXIES
    (gate,) = documents(SILHOUETTE / "grafana-gate" / "service.yaml")
    assert gate["spec"]["clusterIP"] == pod_runner.GRAFANA_GATE


@pytest.mark.parametrize(
    ("given", "secrets"),
    [({}, [LOGIN]), ({"gateway-token": Secret("gateway-1")}, [LOGIN, CREDENTIALS]), ({"github-token": Secret("github-1")}, [LOGIN, GITHUB])],
)
def test_a_run_has_only_the_secrets_it_has_files_for(api, pods, given, secrets):
    pods.start(a_run(credentials=given))
    assert {name for resource, name in api.objects if resource == "secrets"} == set(secrets)
    (volume,) = [volume for volume in api.objects[("pods", POD)]["spec"]["volumes"] if volume["name"] == "credentials"]
    assert [source["secret"]["name"] for source in volume["projected"]["sources"]] == secrets


@pytest.mark.parametrize(
    "changes",
    [
        {"credentials": {"board-token": Secret("board-1")}},
        {"credentials": {"claude-token": Secret("claude-1")}},
        {"image": "ghcr.io/sometimeskind/factory-run:latest"},
        {"image": "example.com/other@sha256:" + "a" * 64},
        {"run_id": "work-1"},
        {"run_id": "postmortem-20261228T120000Z-abc123"},
        {"cap_minutes": 0},
        {"kit": b""},
        {"kit": b"x" * (runner.KIT_MAX_BYTES + 1)},
    ],
    ids=["board token", "login", "tag", "image", "run ID", "stage", "cap", "no kit", "kit size"],
)
def test_what_can_t_be_a_run_is_refused_before_anything_is_asked(api, sudo, pods, changes):
    with pytest.raises(RunnerError) as refused:
        pods.start(a_run(**changes))
    assert api.asked == [] and sudo.calls == []
    assert "-1" not in str(refused.value).replace("work-1", "")


def test_a_run_that_is_there_is_not_started_again_and_not_removed(api, pods):
    pods.start(a_run())
    before = dict(api.objects)
    with pytest.raises(RunnerError, match="starts once"):
        pods.start(a_run())
    assert api.objects == before


def test_a_start_waits_for_the_container(api, pods):
    running = api.status
    api.status = {"phase": "Pending", "containerStatuses": [{"name": "run", "state": {"waiting": {"reason": "ContainerCreating"}}}]}
    sleep = pods._sleep

    def pulled(seconds):
        sleep(seconds)
        if pods._clock() > 20:
            api.status = running

    pods._sleep = pulled
    pods.start(a_run())
    assert api.pod.kit == KIT


# --- The kit, when an exec is cut off ---------------------------------------------------------


@pytest.mark.parametrize("fault", ["cut", "lost"])
def test_a_kit_whose_exec_is_cut_off_is_sent_again_or_found(api, pods, fault):
    getattr(api.pod, fault).append("put")
    pods.start(a_run())
    assert api.pod.kit == KIT
    assert api.pod.verbs.count("put") == (2 if fault == "cut" else 1)


def test_a_state_that_is_cut_off_is_asked_again(api, pods):
    pods.start(a_run())
    api.pod.cut += ["state", "state"]
    assert pods.read(RUN).name == RUNNING
    api.pod.cut += ["state"] * pod_runner.ATTEMPTS
    with pytest.raises(RunnerError, match="did not say where it is"):
        pods.read(RUN)


# --- Reading ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "state"),
    [
        ({"state": "waiting"}, RunState(WAITING, started_at=STARTED)),
        ({"state": "setup"}, RunState(SETUP, started_at=STARTED)),
        ({"state": "running"}, RunState(RUNNING, started_at=STARTED)),
        ({"state": "ended", "exit_status": 0, "stopped": False}, RunState(ENDED, 0, started_at=STARTED)),
        ({"state": "ended", "exit_status": 3, "stopped": False}, RunState(ENDED, 3, started_at=STARTED)),
    ],
    ids=lambda value: str(value.get("exit_status", value["state"])) if isinstance(value, dict) else "",
)
def test_the_launcher_says_where_a_run_is(api, pods, said, state):
    pods.start(a_run())
    api.pod.now = said
    assert pods.read(RUN) == state


def terminated(code, message="", **status):
    over = {"exitCode": code, "startedAt": "2026-12-28T12:00:00Z", "message": message}
    return {"phase": "Failed", "containerStatuses": [{"name": "run", "state": {"terminated": over}}]} | status


@pytest.mark.parametrize(
    ("status", "name", "code", "detail"),
    [
        (terminated(1, "a line\nsetup failed at clone\n"), SETUP_FAILED, 1, "setup failed at clone"),
        (terminated(143), FAILED, 143, ""),
        (terminated(2), FAILED, 2, ""),
        (terminated(137), FAILED, 137, ""),
        # A run whose results were kept until the pod's deadline exits as its harness did.
        (terminated(1, reason="DeadlineExceeded"), FAILED, 1, "DeadlineExceeded"),
        ({"phase": "Failed", "reason": "Evicted"}, FAILED, None, "Evicted"),
    ],
    ids=["setup", "stopped", "launcher", "killed", "deadline", "evicted"],
)
def test_a_container_that_ended_by_itself_is_no_ended_run(api, pods, status, name, code, detail):
    pods.start(a_run())
    api.status = status
    api.pod.verbs.clear()
    state = pods.read(RUN)
    assert (state.name, state.exit_status, state.detail, state.stopped) == (name, code, detail, False)
    assert api.pod.verbs == [], "nothing answers an exec there"


def test_a_container_that_has_not_started_is_waiting(api, pods):
    pods.start(a_run())
    api.status = {"phase": "Pending", "containerStatuses": [{"name": "run", "state": {"waiting": {"reason": "ImagePullBackOff"}}}]}
    assert pods.read(RUN) == RunState(WAITING, detail="ImagePullBackOff")
    api.status = {"phase": "Pending"}
    assert pods.read(RUN) == RunState(WAITING)


def test_a_pod_that_is_not_there_or_on_its_way_out_is_gone(api, pods):
    assert pods.read(RUN) == RunState(GONE)
    pods.start(a_run())
    api.objects[("pods", POD)]["metadata"]["deletionTimestamp"] = "2026-12-28T12:10:00Z"
    assert pods.read(RUN) == RunState(GONE)


def test_a_run_is_stopped_only_when_the_dispatcher_stopped_it(api, pods):
    pods.start(a_run())
    # The agent can signal the launcher, which then says it was stopped.
    api.pod.now = {"state": "ended", "exit_status": 143, "stopped": True}
    assert pods.read(RUN) == RunState(ENDED, 143, stopped=False, started_at=STARTED)
    assert pods.read(RUN, stopped=True).stopped is True
    # A stop that came after the run's own end did not stop it.
    api.pod.now = {"state": "ended", "exit_status": 0, "stopped": False}
    assert pods.read(RUN, stopped=True).stopped is False
    api.status = terminated(143)
    assert (pods.read(RUN).stopped, pods.read(RUN, stopped=True).stopped) == (False, True)


@pytest.mark.parametrize("said", [b"", b"[]", b'{"state":"ended"}', b'{"state":"ended","exit_status":true}', b'{"state":"done"}', b"\xff"])
def test_an_answer_that_is_no_state_is_not_believed(api, pods, said):
    pods.start(a_run())
    api.pod.state = lambda stdin: Done(0, said)
    with pytest.raises(RunnerError, match="did not say where it is"):
        pods.read(RUN)


# --- The cap ----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["setup", "running"])
def test_the_cap_stops_the_run_and_keeps_its_results(api, pods, name):
    pods.start(a_run())
    api.pod.now = {"state": name}
    state = pods.read(RUN)
    assert pods.keep_cap(RUN, state, CAP, STARTED + timedelta(minutes=CAP, seconds=-1)) is False
    assert "stop" not in api.pod.verbs
    api.pod.cut.append("stop")
    assert pods.keep_cap(RUN, state, CAP, STARTED + timedelta(minutes=CAP)) is True
    assert api.pod.verbs.count("stop") == 2, "the one that was cut off is asked again"
    assert pods.read(RUN, stopped=True) == RunState(ENDED, 143, stopped=True, started_at=STARTED)
    assert set(pods.collect(RUN)) == {"result.json", "harness.tail"}


def test_the_cap_does_not_touch_a_run_that_is_over(api, pods):
    pods.start(a_run())
    api.pod.now = {"state": "ended", "exit_status": 0, "stopped": False}
    assert pods.keep_cap(RUN, pods.read(RUN), CAP, STARTED + timedelta(days=1)) is False
    api.status = terminated(1)
    assert pods.keep_cap(RUN, pods.read(RUN), CAP, STARTED + timedelta(days=1)) is False
    assert "stop" not in api.pod.verbs


def test_a_stop_that_never_arrives_is_an_error(api, pods):
    pods.start(a_run())
    api.pod.cut += ["stop"] * pod_runner.ATTEMPTS
    with pytest.raises(RunnerError, match="was not stopped"):
        pods.stop(RUN)


# --- The GitHub token -------------------------------------------------------------------------


def test_a_renewal_updates_the_github_token_s_secret_only(api, pods):
    pods.start(a_run())
    before = json.loads(json.dumps([[*key, value] for key, value in api.objects.items()]))
    api.asked.clear()
    pods.renew(RUN, Secret("github-2"))
    assert api.asked == [("secrets", "update", GITHUB)]
    assert api.files(GITHUB) == {"github-token": "github-2"}
    after = [[*key, value] for key, value in api.objects.items()]
    assert [entry for entry in after if entry[1] != GITHUB] == [entry for entry in before if entry[1] != GITHUB]


@pytest.mark.parametrize("removed", [True, False])
def test_a_renewal_makes_no_secret(api, pods, removed):
    pods.start(a_run(credentials=GIVEN if removed else {}))
    if removed:
        pods.remove(RUN)
    before = dict(api.objects)
    with pytest.raises(RunnerError, match="NotFound"):
        pods.renew(RUN, Secret("github-2"))
    assert api.objects == before


def test_an_error_about_a_secret_holds_none_of_it(api, pods):
    pods.start(a_run())
    api.failing[("update", GITHUB)] = "InternalError"
    with pytest.raises(RunnerError) as failed:
        pods.renew(RUN, Secret("github-2"))
    assert str(failed.value) == f"update secrets {GITHUB}: InternalError"


# --- Collecting -------------------------------------------------------------------------------


def test_the_names_and_limits_are_pilot_s(api, pods):
    text = (ROOT / "images" / "factory-run" / "factory-run-pod.sh").read_text()
    limits = {name: eval(value) for name, value in re.findall(r"^(\w+_MAX)=\$\(\(([0-9 *]+)\)\)$", text, re.MULTILINE)}
    collected, egress = (re.search(rf"^{name}=\((.*)\)$", text, re.MULTILINE)[1].split() for name in ("COLLECTED", "EGRESS"))
    assert {name: limits["FILE_MAX"] for name in collected} | {name: limits["EGRESS_MAX"] for name in egress} == pod_runner.FILE_LIMITS
    assert (limits["KIT_MAX"], limits["OUT_MAX"]) == (runner.KIT_MAX_BYTES, pod_runner.OUT_MAX_BYTES)
    assert sum(pod_runner.FILE_LIMITS.values()) < runner.COLLECT_MAX_BYTES

    pods.start(a_run())
    # Each file as big as it may be.
    api.pod.files = {name: "x" * limit for name, limit in pod_runner.FILE_LIMITS.items()}
    assert pods.collect(RUN) == {name: b"x" * limit for name, limit in pod_runner.FILE_LIMITS.items()}


@pytest.mark.parametrize("name", sorted(pod_runner.FILE_LIMITS))
def test_a_file_over_its_limit_is_refused(api, pods, name):
    pods.start(a_run())
    api.pod.files = {name: "x" * (pod_runner.FILE_LIMITS[name] + 1)}
    with pytest.raises(CollectRefused, match="is over"):
        pods.collect(RUN)
    assert api.pod.verbs.count("collect") == 1, "it is the run's outcome, not a failure to ask again"


def tar_with(kind, name="result.json", twice=False):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for _ in range(2 if twice else 1):
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, "/etc/passwd" if kind == tarfile.SYMTYPE else ""
            archive.addfile(info, io.BytesIO())
    return buffer.getvalue()


@pytest.mark.parametrize(
    "data",
    [
        tar_with(tarfile.SYMTYPE),
        tar_with(tarfile.DIRTYPE),
        tar_with(tarfile.FIFOTYPE),
        tar_with(tarfile.REGTYPE, twice=True),
        b"\0" * (runner.COLLECT_MAX_BYTES + 1),
    ],
    ids=["link", "directory", "fifo", "twice", "too much"],
)
def test_what_is_not_the_run_s_files_is_refused(api, pods, data):
    pods.start(a_run())
    api.pod.collected = Done(0, data)
    with pytest.raises(CollectRefused):
        pods.collect(RUN)


def test_what_the_launcher_refuses_is_refused(api, pods):
    pods.start(a_run())
    api.pod.collected = Done(3, b"", b"factory-run-pod: left result.json that is not a regular file within its size")
    with pytest.raises(CollectRefused, match="result.json"):
        pods.collect(RUN)


def test_other_names_are_left_out_and_no_files_are_no_fault(api, pods):
    pods.start(a_run())
    api.pod.files = {"result.json": "{}", "../../etc/passwd": "x", "kit/item.json": "x"}
    assert pods.collect(RUN) == {"result.json": b"{}"}
    api.pod.files = {}
    assert pods.collect(RUN) == {}


def test_a_collect_that_is_cut_off_is_asked_again(api, pods):
    pods.start(a_run())
    api.pod.files = {"result.json": "{}", "harness.tail": "y" * 600}
    whole = tar_of(api.pod.files)
    # With kubectl's status, and without: inside a header, inside a file, between two files (where
    # tar sees nothing wrong), before the end's zeros, and with nothing at all.
    assert whole[1024:1536].startswith(b"harness.tail")
    answers = [Done(137), Done(1, whole[:700]), *(Done(0, whole[:cut]) for cut in (0, 300, 700, 1024, 1700, 2560))]
    good = Done(0, whole)
    for answer in answers:
        left = [answer, good]
        api.pod.collect = lambda stdin, left=left: left.pop(0)
        assert pods.collect(RUN) == {"result.json": b"{}", "harness.tail": b"y" * 600}
        assert left == []
        api.pod.collect = lambda stdin, answer=answer: answer
        with pytest.raises(RunnerError, match="cut off"):
            pods.collect(RUN)


def test_out_hands_back_one_file_within_its_limit(api, pods):
    pods.start(a_run())
    api.pod.files = {"harness.out": "x" * pod_runner.OUT_MAX_BYTES}
    api.pod.cut.append("out")
    assert len(pods.out(RUN, "harness.out")) == pod_runner.OUT_MAX_BYTES
    assert pods.out(RUN, "comment.md") == b""
    api.pod.files["harness.out"] += "x"
    with pytest.raises(CollectRefused):
        pods.out(RUN, "harness.out")
    with pytest.raises(RunnerError, match="hands back"):
        pods.out(RUN, "result.json")


# --- Removing ---------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["success", "failure", "cap", "setup failed", "gone"])
def test_nothing_is_left_of_a_run_however_it_ended(api, pods, how):
    pods.start(a_run())
    assert len(api.objects) == 4
    if how == "cap":
        assert pods.keep_cap(RUN, pods.read(RUN), CAP, STARTED + timedelta(minutes=CAP))
    elif how == "setup failed":
        api.status = terminated(1)
    elif how == "gone":
        del api.objects[("pods", POD)]
    else:
        api.pod.now = {"state": "ended", "exit_status": 0 if how == "success" else 3, "stopped": False}
    if how in ("success", "failure", "cap"):
        assert pods.read(RUN).name == ENDED and "result.json" in pods.collect(RUN)
    pods.remove(RUN)
    assert api.objects == {}
    pods.remove(RUN)


@pytest.mark.parametrize("how", ["refused", "made, and failed", "timed out"])
def test_a_failed_login_leaves_nothing_the_login_included(api, how):
    sudo, clock = Sudo(api, how), Clock()
    pods = PodRunner(kubectl=api.kubectl, sudo=sudo, clock=clock, sleep=clock.sleep)
    with pytest.raises((RunnerError, subprocess.TimeoutExpired)):
        pods.start(a_run())
    assert ("secrets", "delete", LOGIN) in api.asked
    assert api.objects == {}


@pytest.mark.parametrize("late", [False, True], ids=["not made", "made all the same"])
@pytest.mark.parametrize("name", [GITHUB, CREDENTIALS, POD])
def test_a_create_that_fails_leaves_nothing(api, pods, name, late):
    api.failing[("create", name)] = "InternalError"
    if late:
        api.late.add(("create", name))
    with pytest.raises(RunnerError, match="InternalError"):
        pods.start(a_run())
    assert api.objects == {}


def test_a_container_that_never_runs_or_ends_at_once_leaves_nothing(api, pods):
    for status, said in (
        ({"phase": "Pending", "containerStatuses": [{"name": "run", "state": {"waiting": {"reason": "ErrImagePull"}}}]}, "ErrImagePull"),
        (terminated(1, "no space"), "no space"),
    ):
        api.status = status
        with pytest.raises(RunnerError, match=said):
            pods.start(a_run())
        assert api.objects == {}


def test_a_kit_that_never_arrives_leaves_nothing(api, pods):
    api.pod.cut += ["put"] * pod_runner.ATTEMPTS
    with pytest.raises(RunnerError, match="did not take its kit"):
        pods.start(a_run())
    assert api.pod.kit is None and api.objects == {}


def test_a_kubeconfig_without_a_token_starts_nothing(api, sudo):
    def kubectl(args, *rest):
        return Done(0) if args[0] == "config" else api.kubectl(args, *rest)

    with pytest.raises(RunnerError, match="has no token"):
        PodRunner(kubectl=kubectl, sudo=sudo, sleep=lambda seconds: None).start(a_run())
    assert sudo.calls == [] and api.objects == {}


@pytest.mark.parametrize("name", [POD, LOGIN, GITHUB, CREDENTIALS])
def test_a_delete_that_fails_keeps_none_of_the_others_and_is_told(api, pods, name):
    pods.start(a_run())
    api.failing[("delete", name)] = "InternalError"
    with pytest.raises(NotRemoved, match=name):
        pods.remove(RUN)
    assert {left for _, left in api.objects} == {name}
    api.failing.clear()
    pods.remove(RUN)
    assert api.objects == {}


def test_a_failed_start_that_can_t_be_removed_says_both(api, pods):
    api.failing |= {("create", POD): "Unavailable", ("delete", LOGIN): "InternalError"}
    with pytest.raises(NotRemoved, match=f"(?s)Unavailable.*{LOGIN}"):
        pods.start(a_run())
    api.failing.clear()
    pods.remove(RUN)
    assert api.objects == {}


# --- What the Role grants ---------------------------------------------------------------------


def test_the_fake_api_refuses_what_the_role_does_not_grant():
    """The check that every test above ends with."""
    api, secrets = FakeApi(), "/api/v1/namespaces/factory-runs/secrets"
    asks = [
        ("GET", f"{secrets}/{LOGIN}"),
        ("GET", secrets),
        ("PATCH", f"{secrets}/{GITHUB}"),
        ("PUT", f"/api/v1/namespaces/factory-runs/pods/{POD}"),
        ("GET", f"/api/v1/namespaces/factory-runs/pods/{POD}/log"),
        ("POST", f"/api/v1/namespaces/factory-runs/pods/{POD}/attach"),
        ("GET", "/api/v1/namespaces/default/pods"),
        ("GET", "/api/v1/nodes"),
    ]
    for method, path in asks:
        assert api.request(method, path, b"{}")[0] == 403, (method, path)
    assert len(api.refused) == len(asks)


# The discovery that every account may read.
DISCOVERY = {
    "/api": {"kind": "APIVersions", "versions": ["v1"], "serverAddressByClientCIDRs": []},
    "/apis": {"kind": "APIGroupList", "apiVersion": "v1", "groups": []},
    "/api/v1": {"kind": "APIResourceList", "groupVersion": "v1", "resources": [
        {"name": "pods", "singularName": "pod", "namespaced": True, "kind": "Pod", "verbs": ["get"], "shortNames": ["po"]}]},
}


class Handler(BaseHTTPRequestHandler):
    """The fake API over HTTP, with DISCOVERY."""

    protocol_version = "HTTP/1.1"

    def body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            data = b""
            while size := int(self.rfile.readline().split(b";")[0], 16):
                data += self.rfile.read(size)
                self.rfile.readline()
            self.rfile.readline()
            return data
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def answer(self):
        body = self.body()
        plain = self.path.split("?")[0]
        code, said = (200, DISCOVERY[plain]) if plain in DISCOVERY else self.server.api.request(self.command, self.path, body)
        data = json.dumps(said).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = answer

    def log_message(self, *args):
        pass


@pytest.fixture
def served(api, tmp_path, monkeypatch):
    """A PodRunner on the real kubectl, whose kubeconfig names the fake API."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.api = api
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = tmp_path / "kubeconfig"
    config.write_text(json.dumps({
        "apiVersion": "v1", "kind": "Config", "current-context": "silhouette",
        "clusters": [{"name": "silhouette", "cluster": {"server": f"http://127.0.0.1:{server.server_port}"}}],
        "users": [{"name": "dispatcher", "user": {"token": BEARER}}],
        "contexts": [{"name": "silhouette", "context": {"cluster": "silhouette", "user": "dispatcher"}}],
    }))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    sudo = Sudo(api)
    yield PodRunner(kubectl=partial(pod_runner.run_kubectl, config), sudo=sudo, sleep=lambda seconds: None), sudo
    server.shutdown()
    server.server_close()


def test_the_real_kubectl_asks_for_no_more_than_the_role_grants(api, served):
    """The fake can't take an exec's upgrade, so the start fails once the pod is there: every request
    of a start, a renewal and a removal is made, and `api` checks each at the end."""
    pods, sudo = served
    seen = []
    api.created = lambda pod: seen.append(sorted(api.objects))
    with pytest.raises(RunnerError, match="did not say where it is"):
        pods.start(a_run())
    assert sudo.calls == [(["login", RUN], BEARER.encode())]
    assert seen == [[("pods", POD), ("secrets", CREDENTIALS), ("secrets", GITHUB), ("secrets", LOGIN)]]
    assert api.objects == {}
    asked = {(resource, verb) for resource, verb, _ in api.asked}
    assert {("pods", "get"), ("pods", "create"), ("pods", "delete"), ("secrets", "create"), ("secrets", "delete")} <= asked
    assert [verb for resource, verb in asked if resource == "pods/exec"]

    assert pods.read(RUN) == RunState(GONE)
    pods.remove(RUN)
    with pytest.raises(RunnerError, match="NotFound"):
        pods.renew(RUN, Secret("github-2"))
    sudo(["login", RUN], b"")
    api.objects[("secrets", GITHUB)] = {"stringData": {"github-token": "github-1"}}
    pods.renew(RUN, Secret("github-2"))
    assert api.files(GITHUB) == {"github-token": "github-2"} and api.files(LOGIN) == {"claude-token": CLAUDE}


# --- kubectl's own run ------------------------------------------------------------------------


@pytest.fixture
def program(tmp_path, monkeypatch):
    """A stand-in for the kubectl on the PATH."""

    def make(body):
        path = tmp_path / "kubectl"
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
        return partial(pod_runner.run_kubectl, Path("/the/config"))

    return make


def test_kubectl_gets_its_arguments_and_its_stdin(program):
    run = program('printf "%s\\n" "$@"; cat; echo "no such thing" >&2; exit 3')
    done = run(["get", "x"], b"the body", 30, 1000)
    assert done == Done(3, b"--kubeconfig=/the/config\nget\nx\nthe body", b"no such thing\n")
    assert done.why() == "no such thing" and Done(3).why() == "exit 3"


def test_a_kubectl_that_says_too_much_or_never_ends_is_killed(program):
    began = time.monotonic()
    flood = program("exec cat /dev/zero")(["x"], b"", 30, 1000)
    assert len(flood.out) == 1001 and flood.code < 0
    # One that never reads its stdin, which is more than a pipe holds.
    hung = program("exec sleep 60")(["x"], b"x" * runner.KIT_MAX_BYTES, 0.5, 1000)
    assert hung.code < 0 and hung.out == b""
    assert time.monotonic() - began < 25


def test_no_kubectl_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(RunnerError, match="can't be run"):
        pod_runner.run_kubectl(tmp_path / "config", ["get"], b"", 5, 10)


# --- With the launcher itself -----------------------------------------------------------------


class RealPod:
    """The pod as the kubelet would run it: the launcher, with the pod's Secrets mounted."""

    def __init__(self, api, launcher):
        self.api, self.launcher = api, launcher
        api.pod, api.created = self, self.start

    def start(self, pod):
        (volume,) = [volume for volume in pod["spec"]["volumes"] if volume["name"] == "credentials"]
        files = {}
        for source in volume["projected"]["sources"]:
            files |= self.api.files(source["secret"]["name"])
        self.launcher.mount(files)
        assert pod["spec"]["containers"][0]["args"][1:] == ["run", RUN]
        self.launcher.start()

    def exec(self, verb, run_id, *args, stdin=b""):
        assert run_id == RUN
        done = self.launcher.exec(verb, *args, stdin=stdin)
        return Done(done.returncode, done.stdout, done.stderr)

    def refresh(self):
        code = self.launcher.launcher.poll()
        if code is not None:
            self.api.status = terminated(code, self.launcher.log())


@pytest.fixture
def real(api, sudo, tmp_path):
    launcher = Launcher(tmp_path)
    yield RealPod(api, launcher), PodRunner(kubectl=api.kubectl, sudo=sudo)
    launcher.close()


def test_a_run_through_the_launcher_from_start_to_end(api, real):
    pod, pods = real
    pods.start(a_run(kit=a_kit(clone=["sometimeskind/factory"])))
    wait_until(lambda: pods.read(RUN).name == ENDED)
    assert pods.read(RUN) == RunState(ENDED, 0, started_at=STARTED)
    assert f"CLAUDE_CODE_OAUTH_TOKEN={CLAUDE}\n" in (pod.launcher.home / "env.claude").read_text()
    files = pods.collect(RUN)
    assert set(files) == {"result.json", "harness.tail", "stopped.json", "egress/critical.bin"}
    assert files["result.json"] == b'{"close": {}}\n'
    assert pods.out(RUN, "harness.out") == b'{"type":"result"}\n' and pods.out(RUN, "comment.md") == b""
    (pod.launcher.dir / "result.json").write_bytes(b"x" * (256 * 1024 + 1))
    with pytest.raises(CollectRefused):
        pods.collect(RUN)
    pods.remove(RUN)
    assert api.objects == {}


def test_the_cap_through_the_launcher(api, real):
    pod, pods = real
    pod.launcher.fake("claude", SLOW)
    pods.start(a_run())
    wait_until(lambda: (pod.launcher.home / "started").exists())
    state = pods.read(RUN)
    assert state == RunState(RUNNING, started_at=STARTED)
    assert pods.keep_cap(RUN, state, CAP, STARTED + timedelta(minutes=CAP))
    wait_until(lambda: pods.read(RUN).name == ENDED)
    assert pods.read(RUN, stopped=True) == RunState(ENDED, 143, stopped=True, started_at=STARTED)
    assert "result.json" in pods.collect(RUN)


def test_a_setup_that_fails_in_the_launcher(api, real):
    pod, pods = real
    pod.launcher.fake("git", "exit 1")
    pods.start(a_run(kit=a_kit(clone=["sometimeskind/factory"])))
    wait_until(lambda: pod.launcher.launcher.poll() is not None)
    pod.refresh()
    state = pods.read(RUN)
    assert (state.name, state.exit_status) == (SETUP_FAILED, 1) and "setup failed" in state.detail


# --- Nothing uses it yet ----------------------------------------------------------------------


def test_no_stage_starts_a_run_on_silhouette():
    modules = [path for path in (ROOT / "factory").rglob("*.py") if "tests" not in path.parts and path.name != "pod_runner.py"]
    assert len(modules) > 20
    assert not [path.name for path in modules if re.search(r"^\s*(from|import)\b.*\bpod_runner\b", path.read_text(), re.MULTILINE)]
    assert not [path for path in (ROOT / "factory").rglob("*.toml") if "silhouette-dispatcher" in path.read_text()]
