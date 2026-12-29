"""homelab#4666: what runs a run inside a silhouette pod (images/factory-run/).

The launcher runs here as the test's user, with a home and a credentials directory of the test's
own and a fake `claude`, `git`, `gh` and `kubectl` in ~/.local/bin, which is before the system's on
the harness's PATH. The run itself is factory-run-unit.sh's, a copy of homelab's, whose own tests are
there. No container is started; CI's image build puts the files where the last tests say."""

import hashlib
import io
import json
import os
import re
import signal
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

from factory.orchestrator import runner

IMAGE = Path(__file__).resolve().parents[3] / "images" / "factory-run"
POD = IMAGE / "factory-run-pod.sh"
UNIT = IMAGE / "factory-run-unit.sh"
RUN = "work-20261228T120000Z-abc123"
LOGIN = "sk-test-login"
STOPPED_EXIT = 143

# Each fake leaves a line in ~/calls and its whole environment in ~/env.<name>.
FAKE = """#!/bin/bash
printf '%s %s\\n' {name} "$*" >> "$HOME/calls"
env > "$HOME/env.{name}"
{body}
"""
GIT = """printf '%s %s\\n' "${@: -1}" "$FACTORY_GITHUB_TOKEN_FILE" >> "$HOME/clone.tokens"
mkdir "${@: -1}"
"""
RESULTS = """echo '{"type":"result"}'
echo '{"close": {}}' > result.json
mkdir -p egress && printf x > egress/critical.bin
"""
# A session that goes on until it is stopped.
SLOW = RESULTS + """touch "$HOME/started"
sleep 60 &
wait
"""


def tar_of(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            archive.addfile(info, io.BytesIO(text.encode()))
    return buffer.getvalue()


def kit(harness="claude", files=None, **manifest):
    manifest = {"run_id": RUN, "clone": [], "kubectl": False} | manifest
    agent = {"harness": harness, "argv": [harness, "-p", "--setting-sources", "", "the prompt"]}
    return tar_of({"manifest.json": json.dumps(manifest), "agent.json": json.dumps(agent), "item.json": "{}"} | (files or {}))


def wait_until(true, seconds=30):
    deadline = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < deadline, "it never came"
        time.sleep(0.05)


class Pod:
    """One pod: its home, its Secret's mount, and the launcher once it is started."""

    def __init__(self, root):
        self.root = root
        self.home = root / "home"
        self.dir = self.home / "runs" / RUN
        self.credentials = root / "credentials"
        self.launcher = None
        (self.home / ".local" / "bin").mkdir(parents=True)
        self.credentials.mkdir()
        self.mount({"claude-token": LOGIN + "\n", "github-token": "token-1", "github-read-token": "read-token"})
        self.fake("claude", RESULTS)
        self.fake("git", GIT)
        self.fake("kubectl", "")
        self.program("gh", f'#!/bin/bash\nexec bash "{IMAGE / "factory-gh.sh"}" "$@"\n')
        real = root / "real-gh"
        real.write_text(FAKE.format(name="gh", body='printf \'%s\\n\' "$2 ${GH_TOKEN:-none}" >> "$HOME/gh.tokens"'))
        real.chmod(0o755)
        self.env = {
            "PATH": os.environ["PATH"],
            "FACTORY_TEST_HOME": str(self.home),
            "FACTORY_TEST_CREDENTIALS": str(self.credentials),
            "FACTORY_TEST_UNIT_LAUNCHER": str(UNIT),
            "FACTORY_TEST_STOP_SECONDS": "10",
            "FACTORY_REAL_GH": str(real),
            # What the pod's spec should not have, and the launcher does not believe.
            "CREDENTIALS_DIRECTORY": "/nonexistent",
        }

    def program(self, name, text):
        path = self.home / ".local" / "bin" / name
        path.write_text(text)
        path.chmod(0o755)

    def fake(self, name, body):
        self.program(name, FAKE.format(name=name, body=body))

    def mount(self, files):
        """Fill the credentials directory as the kubelet does: the files are links through
        `..data`, and a renewed Secret swaps that one link."""
        version = self.credentials / f"..{time.monotonic_ns()}"
        version.mkdir()
        for name, text in files.items():
            (version / name).write_text(text)
            if not (self.credentials / name).is_symlink():
                (self.credentials / name).symlink_to(f"..data/{name}")
        (self.credentials / "..new").symlink_to(version.name)
        os.replace(self.credentials / "..new", self.credentials / "..data")

    def start(self, **env):
        self.env |= env
        with (self.root / "log").open("wb") as log:
            self.launcher = subprocess.Popen(
                ["bash", str(POD), "run", RUN], env=self.env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True
            )

    def log(self):
        return (self.root / "log").read_text()

    def exec(self, verb, *args, stdin=b""):
        return subprocess.run(
            ["bash", str(POD), verb, RUN, *args], env=self.env, input=stdin, capture_output=True, timeout=60, check=False
        )

    def put(self, data):
        return self.exec("put", str(len(data)), hashlib.sha256(data).hexdigest(), stdin=data)

    def state(self):
        done = self.exec("state")
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    def wait_ended(self):
        wait_until(lambda: self.launcher.poll() is not None or self.state()["state"] == "ended")
        assert self.launcher.poll() is None, self.log()
        return self.state()

    def collect(self):
        """What the runner makes of the collected tar."""
        done = self.exec("collect")
        assert done.returncode == 0, done.stderr
        return runner._collected(done.stdout)

    def calls(self):
        path = self.home / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def end(self):
        """The pod's deletion, once the run is over."""
        self.launcher.send_signal(signal.SIGTERM)
        return self.launcher.wait(timeout=30)

    def close(self):
        if self.launcher is None:
            return
        for _ in range(200):
            if self.launcher.poll() is not None:
                return
            self.launcher.send_signal(signal.SIGTERM)
            time.sleep(0.1)
        self.launcher.kill()
        self.launcher.wait()


@pytest.fixture
def pod(tmp_path):
    made = Pod(tmp_path)
    yield made
    made.close()


# --- The kit, the setup and the harness -------------------------------------------------------


def test_nothing_starts_before_the_whole_kit_is_there_and_then_the_run_does(pod):
    pod.start()
    wait_until(lambda: (pod.home / ".factory-run.json").exists())
    data = kit(clone=["sometimeskind/factory"], clone_read=["sometimeskind/homelab"], kubectl=True)
    size, digest = str(len(data)), hashlib.sha256(data).hexdigest()
    # Cut in the middle of a file, and between two files, where tar sees nothing wrong.
    for cut in (700, 1024):
        done = pod.exec("put", size, digest, stdin=data[:cut])
        assert done.returncode == 2 and b"did not arrive whole" in done.stderr
    time.sleep(1.5)
    assert pod.state() == {"state": "waiting"}
    assert pod.calls() == [] and list(pod.dir.iterdir()) == []
    assert pod.exec("collect").returncode == 2
    assert pod.launcher.poll() is None

    assert pod.put(data).returncode == 0
    assert pod.wait_ended() == {"state": "ended", "exit_status": 0, "stopped": False}
    assert pod.calls() == [
        "kubectl get --raw /readyz",
        "git clone -q --filter=blob:none https://github.com/sometimeskind/factory.git repos/factory",
        "git clone -q --depth=1 https://github.com/sometimeskind/homelab.git repos/homelab",
        "claude -p --setting-sources  the prompt",
    ]
    # git asks the wrapper for a token, which finds the read-only clone's own one first.
    assert "GIT_CONFIG_VALUE_1=!/usr/local/libexec/factory/bin/gh auth git-credential" in (pod.home / "env.git").read_text()
    assert (pod.home / "clone.tokens").read_text().splitlines() == [
        f"repos/factory {pod.dir}/kit/github-token",
        f"repos/homelab {pod.credentials}/github-read-token",
    ]
    # A run has one kit.
    assert pod.put(data).returncode == 2


def test_the_kit_arrives_without_the_end_of_stdin(pod):
    """An exec may never say that stdin has ended."""
    data = kit()
    put = subprocess.Popen(
        ["bash", str(POD), "put", RUN, str(len(data)), hashlib.sha256(data).hexdigest()],
        env=pod.env, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        put.stdin.write(data)
        put.stdin.flush()
        assert put.wait(timeout=30) == 0, put.stderr.read()
    finally:
        put.kill()
        put.communicate()
    assert (pod.dir / "kit" / "agent.json").is_file()


def test_a_kit_over_the_runner_s_bound_or_without_its_files_is_refused(pod):
    assert pod.exec("put", str(runner.KIT_MAX_BYTES), "0" * 64).stderr.endswith(b"did not arrive whole\n")
    assert b"a kit is 1 to" in pod.exec("put", str(runner.KIT_MAX_BYTES + 1), "0" * 64).stderr
    done = pod.put(tar_of({"manifest.json": "{}"}))
    assert done.returncode == 2 and b"no agent.json" in done.stderr
    assert not (pod.dir / "kit").exists()


def test_a_kit_that_never_arrives_is_a_failed_setup(pod):
    pod.start(FACTORY_TEST_KIT_SECONDS="1")
    assert pod.launcher.wait(timeout=30) == 1
    assert "setup failed at kit" in pod.log()
    assert pod.calls() == []


def test_a_failed_check_of_the_kubeconfig_is_a_failed_setup(pod):
    pod.fake("kubectl", "exit 1")
    pod.put(kit(kubectl=True))
    pod.start()
    assert pod.launcher.wait(timeout=30) == 1
    assert "setup failed at kubeconfig" in pod.log()
    assert pod.calls() == ["kubectl get --raw /readyz"]


@pytest.mark.parametrize("harness", ["agy", "codex"])
def test_a_harness_that_is_not_in_the_image_is_refused(pod, harness):
    pod.put(kit(harness=harness, clone=["sometimeskind/factory"]))
    pod.start()
    assert pod.launcher.wait(timeout=30) == 1
    assert "setup failed at harness" in pod.log()
    assert pod.calls() == []


def test_the_kubeconfig_of_the_secret_is_the_run_s(pod):
    pod.mount({"claude-token": LOGIN, "kubeconfig": "the kubeconfig"})
    pod.put(kit(kubectl=True))
    pod.start()
    pod.wait_ended()
    assert (pod.home / ".kube" / "config").read_text() == "the kubeconfig"


# --- The credentials --------------------------------------------------------------------------


def test_the_login_is_in_the_harness_s_environment_only(pod):
    probes = (
        "import json, os, pathlib, sys\n"
        "pathlib.Path(os.environ['HOME'], 'env.probes').write_text('\\n'.join(f'{k}={v}' for k, v in os.environ.items()))\n"
        "pathlib.Path(sys.argv[2]).write_text('{\"probed\": true}')\n"
    )
    pod.fake("claude", RESULTS + """gh api user
if echo planted > kit/item.json; then touch "$HOME/kit.written"; fi
touch "$HOME/started"
until [[ -e "$HOME/go" ]]; do sleep 0.1; done
""")
    pod.put(kit(clone=["sometimeskind/factory"], kubectl=True, files={"probes.json": "{}", "role/probes.py": probes}))
    pod.start()
    wait_until(lambda: (pod.home / "started").exists())
    launcher = Path(f"/proc/{pod.launcher.pid}/environ").read_bytes()
    (pod.home / "go").touch()
    pod.wait_ended()
    assert f"CLAUDE_CODE_OAUTH_TOKEN={LOGIN}\n" in (pod.home / "env.claude").read_text()
    # gh is the harness's own child here, so the fake harness's environment is in it: not looked at.
    for name in ("git", "kubectl", "probes"):
        assert LOGIN not in (pod.home / f"env.{name}").read_text(), name
    assert LOGIN.encode() not in launcher
    assert LOGIN not in pod.log()
    # The kit is read-only to the harness, but for what the probes wrote.
    assert not (pod.home / "kit.written").exists()
    assert (pod.dir / "kit" / "probe-results.json").read_text() == '{"probed": true}'


def test_gh_uses_a_renewed_token_on_its_next_call(pod):
    pod.fake("claude", """gh api first
touch "$HOME/started"
until [[ -e "$HOME/go" ]]; do sleep 0.1; done
gh api second
""")
    pod.put(kit())
    pod.start()
    wait_until(lambda: (pod.home / "started").exists())
    pod.mount({"claude-token": LOGIN, "github-token": "token-2"})
    (pod.home / "go").touch()
    pod.wait_ended()
    assert (pod.home / "gh.tokens").read_text().splitlines() == ["first token-1", "second token-2"]
    # The harness itself never had one.
    assert "token-1" not in (pod.home / "env.claude").read_text()


def test_the_gateway_wrapper_runs_the_bridge_with_the_run_s_token(pod):
    token = "Zm9vYmFy-gateway_token-0123456789abcdefghijklmn"
    pod.mount({"gateway-token": token + "\n"})
    bridge = pod.root / "bridge"
    bridge.write_text('#!/bin/bash\nprintf \'%s\\n\' "$MCP_HTTP_URL" "$MCP_HTTP_HEADERS_JSON" "$#"\n')
    bridge.chmod(0o755)

    def wrapper(**env):
        return subprocess.run(
            ["bash", str(IMAGE / "factory-gateway-mcp.sh")],
            env={"PATH": os.environ["PATH"], "CREDENTIALS_DIRECTORY": str(pod.credentials)} | env,
            input="", capture_output=True, text=True, timeout=30, check=False,
        )

    done = wrapper(FACTORY_GATEWAY_BRIDGE=str(bridge))
    assert done.returncode == 0, done.stderr
    url, headers, arguments = done.stdout.splitlines()
    assert (url, arguments) == ("https://gateway.prins.id/mcp", "0")
    assert json.loads(headers) == {"Authorization": f"Bearer {token}"}
    # The bridge that is in the image starts from it, and ends with its stdin.
    real = pod.root / "mcp-http-stdio"
    real.write_bytes((IMAGE / "mcp-http-stdio.py").read_bytes())
    real.chmod(0o755)
    done = wrapper(FACTORY_GATEWAY_BRIDGE=str(real))
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


# --- The end and the results ------------------------------------------------------------------


@pytest.mark.parametrize("status", [0, 3])
def test_the_results_are_kept_after_success_and_failure(pod, status):
    pod.fake("claude", RESULTS + f"echo 'the comment' > comment.md\nexit {status}")
    pod.put(kit())
    pod.start()
    assert pod.wait_ended() == {"state": "ended", "exit_status": status, "stopped": False}
    files = pod.collect()
    assert set(files) == {"result.json", "harness.tail", "stopped.json", "egress/critical.bin"}
    assert files["result.json"] == b'{"close": {}}\n'
    assert files["harness.tail"] == b'{"type":"result"}\n'
    stopped = json.loads(files["stopped.json"])
    assert (stopped["service_result"], stopped["exit_code"], stopped["exit_status"]) == (
        "exit-code" if status else "success", "exited", str(status))
    assert pod.exec("out", "harness.out").stdout == b'{"type":"result"}\n'
    assert pod.exec("out", "comment.md").stdout == b"the comment\n"
    assert pod.exec("out", "result.json").returncode == 2
    # Collected again, after a stop that comes too late, and until the pod is deleted.
    assert pod.exec("stop").returncode == 0
    pod.launcher.send_signal(signal.SIGUSR1)
    time.sleep(0.5)
    assert pod.launcher.poll() is None
    assert pod.collect() == files
    assert pod.end() == status


@pytest.mark.parametrize("how", ["stop", "SIGTERM"])
def test_the_results_are_kept_after_a_stop(pod, how):
    pod.fake("claude", SLOW)
    pod.put(kit())
    pod.start()
    wait_until(lambda: (pod.home / "started").exists())
    assert pod.state() == {"state": "running"}
    assert pod.exec("collect").returncode == 2 and pod.exec("out", "harness.out").returncode == 2
    if how == "stop":
        assert pod.exec("stop").returncode == 0
    else:
        pod.launcher.send_signal(signal.SIGTERM)
    assert pod.wait_ended() == {"state": "ended", "exit_status": STOPPED_EXIT, "stopped": True}
    files = pod.collect()
    assert set(files) == {"result.json", "harness.tail", "stopped.json", "egress/critical.bin"}
    assert files["harness.tail"] == b'{"type":"result"}\n'
    assert json.loads(files["stopped.json"])["exit_status"] == str(STOPPED_EXIT)
    assert pod.end() == STOPPED_EXIT


def test_a_harness_that_ignores_a_stop_is_killed(pod):
    pod.fake("claude", "trap '' TERM\n" + RESULTS + 'touch "$HOME/started"\nwhile :; do sleep 0.2; done')
    pod.put(kit())
    pod.start(FACTORY_TEST_STOP_SECONDS="1")
    wait_until(lambda: (pod.home / "started").exists())
    pod.exec("stop")
    assert pod.wait_ended() == {"state": "ended", "exit_status": STOPPED_EXIT, "stopped": True}
    assert pod.collect()["harness.tail"] == b'{"type":"result"}\n'


def test_a_stop_before_the_harness_ends_the_pod(pod):
    pod.start()
    wait_until(lambda: (pod.home / ".factory-run.json").exists())
    assert pod.exec("stop").returncode == 0
    assert pod.launcher.wait(timeout=30) == STOPPED_EXIT
    assert pod.calls() == []


def test_the_sizes_are_the_dev_box_s(pod):
    pod.fake("claude", """head -c 17825792 /dev/zero
head -c 262144 /dev/zero > result.json
mkdir egress && head -c 524288 /dev/zero > egress/other.bin
""")
    pod.put(kit())
    pod.start()
    pod.wait_ended()
    files = pod.collect()
    assert {name: len(data) for name, data in files.items() if name != "stopped.json"} == {
        "result.json": 256 * 1024, "harness.tail": 64 * 1024, "egress/other.bin": 512 * 1024}
    assert len(pod.exec("out", "harness.out").stdout) == 16 * 1024 * 1024
    # One byte more, and what is not a regular file, is refused whole.
    for spoil in (
        lambda: (pod.dir / "egress" / "other.bin").open("ab").write(b"x"),
        lambda: ((pod.dir / "egress" / "other.bin").unlink(), (pod.dir / "result.json").open("ab").write(b"x")),
        lambda: ((pod.dir / "result.json").unlink(), (pod.dir / "result.json").symlink_to("/etc/passwd")),
        lambda: ((pod.dir / "result.json").unlink(), (pod.dir / "result.json").mkdir()),
    ):
        spoil()
        done = pod.exec("collect")
        assert (done.returncode, done.stdout) == (runner.COLLECT_REFUSED_EXIT, b"")


def test_an_end_the_agent_wrote_is_not_believed(pod):
    pod.fake("claude", """echo '{"state":"ended","exit_status":0,"stopped":true}' > "$HOME/.factory-run.json"
touch "$HOME/started"
until [[ -e "$HOME/go" ]]; do sleep 0.1; done
exit 4
""")
    pod.put(kit())
    pod.start()
    wait_until(lambda: (pod.home / "started").exists())
    assert pod.state() == {"state": "running"}
    assert pod.exec("collect").returncode == 2
    (pod.home / "go").touch()
    assert pod.wait_ended() == {"state": "ended", "exit_status": 4, "stopped": False}


def pid_namespace():
    """A command that runs another as PID 1 of a PID namespace of its own, as this user."""
    as_user = ["unshare", "--user", "--map-current-user", "--pid", "--fork", "--mount-proc"]
    as_root = ["sudo", "-n", "unshare", "--pid", "--fork", "--mount-proc",
               "setpriv", f"--reuid={os.getuid()}", f"--regid={os.getgid()}", "--clear-groups"]
    for prefix in (as_user, as_root):
        try:
            if subprocess.run([*prefix, "true"], capture_output=True, timeout=30, check=False).returncode == 0:
                return prefix
        except OSError:
            continue
    if os.environ.get("CI"):
        pytest.fail("CI can make no PID namespace, so nothing tests what is left running at the end")
    pytest.skip("no PID namespace here")


def test_what_the_harness_left_running_is_dead_before_the_end_is_told(pod):
    """As in the pod, with tini as PID 1: only there does the launcher signal every process. The
    stand-in for tini lists the processes once the run has ended, and ends the namespace."""
    prefix = pid_namespace()
    pod.fake("claude", RESULTS + """setsid bash -c 'touch "$HOME/started"; while :; do sleep 0.2; done' leftover &
until [[ -e "$HOME/started" ]]; do sleep 0.1; done
""")
    tini = pod.root / "tini"
    tini.write_text("""#!/bin/bash
"$@" &
for _ in $(seq 300); do
  grep -q '"ended"' "$FACTORY_TEST_HOME/.factory-run.json" 2>/dev/null && break
  sleep 0.1
done
for process in /proc/[0-9]*; do tr '\\0' ' ' < "$process/cmdline"; echo; done > "$FACTORY_TEST_HOME/processes" 2>/dev/null
""")
    tini.chmod(0o755)
    assert pod.put(kit()).returncode == 0
    done = subprocess.run(
        [*prefix, "env", *(f"{name}={value}" for name, value in pod.env.items()), str(tini), "bash", str(POD), "run", RUN],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90, check=False,
    )
    assert json.loads((pod.home / ".factory-run.json").read_text()) == {
        "state": "ended", "exit_status": 0, "stopped": False}, done.stderr
    assert (pod.home / "started").exists()
    processes = (pod.home / "processes").read_text()
    assert f"\nbash {POD} run {RUN}" in processes, "the launcher itself goes on"
    assert "leftover" not in processes


# --- The image --------------------------------------------------------------------------------


def test_the_image_has_each_program_where_the_kit_and_the_others_name_it():
    copied = dict(re.findall(r"^COPY --chmod=755 (\S+) (\S+)$", (IMAGE / "Containerfile").read_text(), re.MULTILINE))
    libexec = "/usr/local/libexec/factory"
    assert copied == {
        "factory-run-pod.sh": f"{libexec}/factory-run-pod",
        "factory-run-unit.sh": f"{libexec}/factory-run-unit",
        "mcp-http-stdio.py": runner.GRAFANA_MCP_POD["mcpServers"]["grafana"]["command"],
        "factory-gh.sh": f"{libexec}/bin/gh",
        "factory-gateway-mcp.sh": runner.GATEWAY_MCP["gateway"]["command"],
    }
    assert all((IMAGE / name).is_file() for name in copied)
    assert f"FACTORY_GH={copied['factory-gh.sh']}\n" in UNIT.read_text()
    assert f":-{copied['factory-run-unit.sh']}}}" in POD.read_text()
    assert f":-{copied['mcp-http-stdio.py']}}}" in (IMAGE / "factory-gateway-mcp.sh").read_text()
    # The run's directory, which the harness's arguments name.
    assert runner.FACTORY_RUNS == "/var/home/factory/runs"
    assert "HOME=${FACTORY_TEST_HOME:-/var/home/factory}\n" in POD.read_text()


def test_the_readme_has_every_verb_and_credential():
    readme = (IMAGE / "README.md").read_text()
    for verb in ("put <run> <bytes> <sha256>", "state <run>", "stop <run>", "collect <run>", "out <run> "):
        assert f"| `{verb}" in readme
    for name in ("claude-token", "github-token", "github-read-token", "gateway-token", "kubeconfig"):
        assert f"| `{name}` |" in readme
