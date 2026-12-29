"""homelab#4677: the tick runs a stage whose config names silhouette as a pod there, from the claim to
the cleanup. The API and the launcher are test_factory_pod_runner.py's fakes, the board and GitHub the
tick's. Every tick has a runner of its own, as every tick is a process of its own. No cluster is
reached, and every token here is made up."""

import asyncio
import dataclasses
import json
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from helpers_factory import HOMELAB, MUSIC, NOW, STAGES, FakeBoard, FakeSchemas, config
from test_factory_pod_runner import (
    BEARER,
    CREDENTIALS,
    GITHUB,
    IMAGE,
    LOGIN,
    POD,
    SILHOUETTE,
    Clock,
    FakeApi,
    Script,
    Sudo,
    documents,
    terminated,
)
from test_factory_run_image import IMAGE as RUN_IMAGE_DIR
from test_factory_run_image import RUN
from test_factory_runner import (
    EXITED,
    RUNNING,
    FakeRunBoard,
    FakeSudo,
    harness_tail,
    run_line,
    untar,
)
from test_factory_runner_tokens import NEW_TOKEN, minting
from test_factory_tick import (
    CONTINUATION,
    GH_TOKEN,
    ISSUES,
    RUN_TOKEN,
    FakeGitHub,
    FakeQueue,
    dispatch_lines,
)

from factory.orchestrator import __main__ as main_module
from factory.orchestrator import dispatcher, pod_runner, tickets
from factory.orchestrator.__main__ import Starter, tick
from factory.orchestrator.board import Claimed
from factory.orchestrator.pod_runner import Done, PodRunner
from factory.orchestrator.pods import SilhouettePods
from factory.orchestrator.reconciler import issue_hash
from factory.orchestrator.runner import SystemdRunner
from factory.orchestrator.secret import Secret

GATEWAY_TOKEN = "gateway-token-madeup-0123456789"
WORK = {
    "id": "wrk00002", "kind": "work", "urgent": False, "open": True, "held_by": None, "subject": f"issue {HOMELAB}#101",
    "fields": {"kind": "work", "issue": {"repo": HOMELAB, "number": 101}, "repo": MUSIC, "files": [], "evidence": []},
}
READY = {"close": {"outcome": "ready", "summary": "The widget is fixed.", "pr": {"repo": MUSIC, "number": 12}, "head_sha": "b" * 40, "more": False}}
FAILED_START, REFUSED = ("wrk00002", "start-failed"), ("wrk00002", "result-refused")
CAP = STAGES["work"].cap_minutes
ALL = {("pods", POD), ("secrets", LOGIN), ("secrets", GITHUB), ("secrets", CREDENTIALS)}


class Killed(BaseException):
    """The tick's process is killed: nothing after it runs, no `except Exception` either."""


class Queue(FakeQueue):
    """The dispatcher's board, whose item is gone from the queue once it is claimed."""

    def __init__(self):
        super().__init__([WORK], refuse=Claimed(RUN, Secret(RUN_TOKEN), Secret(GATEWAY_TOKEN)))
        self.reports = []
        # Called when a claim was given back, before the tick reads the queue again.
        self.given_back = lambda: None

    async def claim(self, *args):
        self.listing["items"] = []
        return await super().claim(*args)

    async def release(self, *args):
        answer = await super().release(*args)
        self.given_back()
        return answer

    async def report_run(self, record):
        self.reports.append(record)
        return {"status": "recorded"}


class World:
    def __init__(self, tmp_path, runs_on="silhouette", login="made", grafana=False):
        self.path, self.state, self.grafana = tmp_path, tmp_path / "state", grafana
        role = tmp_path / "factory" / "roles" / "work"
        role.mkdir(parents=True)
        (role / "AGENTS.md").write_text("You do the work.\n")
        (role / "settings.json").write_text(json.dumps({"model": "opus"}))
        self.api, self.queue, self.log = FakeApi(), Queue(), []
        self.login = Sudo(self.api, login)
        # What the tick asks of silhouette, and of pilot: the wrapper's calls and the unit's state.
        self.asked = []
        self.wrapper = FakeSudo({"result.json": READY, "harness.tail": harness_tail()})
        self.unit = RUNNING
        self.requests, self.mint = [], minting([], token=GH_TOKEN, expires="2026-11-24T13:00:00Z")
        self.clock = Clock()
        self.pods = PodRunner(kubectl=self.kubectl, sudo=self.login, clock=self.clock, sleep=self.clock.sleep)
        self.runs_on(runs_on)
        self.up_for(minutes=1)
        self.leaves(READY)

    def kubectl(self, args, *rest):
        self.asked.append(args)
        return self.api.kubectl(args, *rest)

    def runs_on(self, where):
        """What the stage's config says from the next tick on."""
        token = dataclasses.replace(STAGES["work"].token, reads="issue-repo")
        work = dataclasses.replace(STAGES["work"], runs_on=where, token=token, gateway=True, grafana=self.grafana)
        self.cfg = config(dispatcher_mode="run", stages={**STAGES, "work": work}, run_image=IMAGE)

    def up_for(self, minutes):
        """The run's container started this long ago."""
        at = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
        self.api.status = {"phase": "Running", "containerStatuses": [{"name": "run", "state": {"running": {"startedAt": at}}}]}

    def leaves(self, result):
        self.api.pod.files = {"harness.tail": harness_tail().decode()} | ({} if result is None else {"result.json": json.dumps(result)})

    def ends(self, code=0):
        self.api.pod.now = {"state": "ended", "exit_status": code, "stopped": False}

    def runner(self):
        return SystemdRunner(
            self.cfg,
            state_dir=self.state,
            runtime_dir=self.path / "runtime",
            definition_dir=self.path / "factory",
            open_board=lambda token: FakeRunBoard(self.log, WORK) if token == Secret(RUN_TOKEN) else pytest.fail("wrong token"),
            sudo=self.wrapper,
            show=lambda run_id: self.unit,
            pr_branch=lambda repo, number: "fix/loop-101",
            result_schemas=FakeSchemas(),
            pods=SilhouettePods(self.pods, clock=self.clock, sleep=self.clock.sleep),
        )

    def tick(self, now=NOW):
        starter = Starter(self.runner(), self.state / "starts.json", self.mint)
        github = FakeGitHub(ISSUES)
        return asyncio.run(
            tick(self.cfg, github, FakeBoard(), now, self.path / "seen.json", dispatcher_board=self.queue, starter=starter)
        )

    def records(self):
        return self.runner().records()

    def fail_starts(self, times):
        """Starts of the item that failed before, one after the other."""
        for _ in range(times):
            dispatcher.record_start_failure(self.state / "start-failures.json", "wrk00002", None, NOW)

    def failed_starts(self):
        """The item's failed starts in a row, as its start back-off counts them."""
        path = self.state / "start-failures.json"
        return json.loads(path.read_text()).get("wrk00002", {}).get("failures", 0) if path.exists() else 0

    def closes(self):
        return [call[1] for call in self.log if call[0] == "close_my_item"]

    def gone(self):
        """Nothing is left of the run: on silhouette, in its record or in core's runtime directory."""
        return self.api.objects == {} and self.records() == [] and not (self.path / "runtime" / "runs" / RUN).exists()


@pytest.fixture
def make(tmp_path, monkeypatch):
    """Makes the one World of a test. None may ask the API for what the account's Role denies it."""
    monkeypatch.setattr(main_module, "new_run_id", lambda stage, now: RUN)
    made = []

    def world(**changes):
        made.append(World(tmp_path, **changes))
        return made[-1]

    yield world
    assert [each.api.refused for each in made] == [[]]


# --- From the claim to the submit -------------------------------------------------------------


def test_the_tick_starts_a_run_on_silhouette_renews_its_token_and_submits_its_result(make, capsys):
    world = make()
    assert world.tick() == 0
    assert set(world.api.objects) == ALL and world.api.objects[("pods", POD)]["spec"]["containers"][0]["image"] == IMAGE
    # The same three tokens as a unit's; the login by the wrapper's own verb alone.
    assert world.api.files(GITHUB) == {"github-token": GH_TOKEN}
    assert world.api.files(CREDENTIALS) == {"github-read-token": GH_TOKEN, "gateway-token": GATEWAY_TOKEN}
    assert world.login.calls == [(["login", RUN], BEARER.encode())]
    # The same kit, handed over whole.
    kit = untar(world.api.pod.kit)
    manifest = json.loads(kit["manifest.json"])
    assert (manifest["run_id"], manifest["clone"], manifest["clone_read"], manifest["gateway"]) == (RUN, [MUSIC], [HOMELAB], True)
    assert json.loads(kit["item.json"])["id"] == "wrk00002" and "check/result.schema.json" in kit
    # The board token stays here, and no other credential is written here at all.
    assert RUN_TOKEN not in json.dumps(list(world.api.objects.values())) and not any(RUN_TOKEN.encode() in (data or b"") for data in kit.values())
    assert [path.name for path in (world.path / "runtime" / "runs" / RUN).iterdir()] == ["board-token"]
    (record,) = world.records()
    assert record["runs_on"] == "silhouette" and "starting" not in record and record["result_schema"]["stage"] == "work"
    assert not any(token in json.dumps(record) for token in (GH_TOKEN, GATEWAY_TOKEN, RUN_TOKEN))

    # Ten minutes before its token ends, a new one for what the first was granted.
    world.mint = minting(world.requests, token=NEW_TOKEN, expires="2026-11-24T13:50:00Z")
    assert world.tick(NOW + timedelta(minutes=50)) == 0
    (request,) = world.requests
    assert request["repositories"] == ["music-pipeline"] and request["permissions"]["contents"] == "write"
    assert world.api.files(GITHUB) == {"github-token": NEW_TOKEN} and world.api.files(CREDENTIALS)["gateway-token"] == GATEWAY_TOKEN
    assert world.records()[0]["github_token"]["expires_at"] == "2026-11-24T13:50:00Z"
    # The next tick finds a run that goes on, and changes nothing.
    assert world.tick(NOW + timedelta(minutes=51)) == 0 and len(world.requests) == 1
    assert world.closes() == [] and set(world.api.objects) == ALL

    world.ends()
    capsys.readouterr()
    assert world.tick(NOW + timedelta(minutes=52)) == 0
    assert world.closes() == [READY["close"]] and world.queue.releases == []
    out = capsys.readouterr().out
    fields = run_line(out)
    assert (fields["outcome"], fields["released"], fields["cost_usd"], fields["unit"]) == ("closed", "no", "0.31", "success")
    assert [report["outcome"] for report in world.queue.reports] == ["closed"]
    assert world.gone()
    # Pilot's wrapper had no part in any of it.
    assert world.wrapper.calls == [] and not any(token in out for token in (NEW_TOKEN, GH_TOKEN, RUN_TOKEN, GATEWAY_TOKEN))


def test_a_result_from_a_pod_is_held_to_the_checks_of_a_unit_s(make, capsys):
    world = make()
    world.tick()
    world.leaves({"close": {"outcome": "done", "summary": "Not an outcome of the stage."}})
    world.ends()
    assert world.tick() == 0
    assert run_line(capsys.readouterr().out)["outcome"] == "invalid"
    assert world.closes() == [] and world.queue.releases == [REFUSED] and world.gone()


def test_a_collect_that_the_run_spoiled_is_its_outcome(make, capsys):
    world = make()
    world.tick()
    world.leaves({"close": {"summary": "x" * pod_runner.FILE_MAX_BYTES}})
    world.ends()
    assert world.tick() == 0
    assert run_line(capsys.readouterr().out)["outcome"] == "collect-refused"
    assert world.queue.releases == [REFUSED] and world.gone()


def test_a_run_is_finished_where_it_started_after_its_stage_moved_back(make):
    world = make()
    world.tick()
    world.runs_on("pilot")
    world.ends()
    assert world.tick() == 0
    assert world.closes() == [READY["close"]] and world.gone() and world.wrapper.calls == []


# --- Grafana in its kit (homelab#4629) --------------------------------------------------------


def started_kit(world):
    """The kit of the run that a tick starts, wherever the stage runs."""
    assert world.tick() == 0
    if world.api.pod.kit is not None:
        return untar(world.api.pod.kit)
    ((_, packed),) = [call for call in world.wrapper.calls if call[0][0] == "start"]
    return untar(packed)


def test_a_pod_s_grafana_server_is_the_bridge_to_the_gate_s_service(make):
    kit = started_kit(make(grafana=True))
    servers = json.loads(kit["mcp.json"])["mcpServers"]
    assert set(servers) == {"grafana", "gateway"} and json.loads(kit["manifest.json"])["grafana"] is True
    server = servers["grafana"]
    assert (server["type"], server["command"], server["args"]) == ("stdio", "/usr/local/libexec/factory/mcp-http-stdio", [])
    (service,) = documents(SILHOUETTE / "grafana-gate" / "service.yaml")
    (port,) = service["spec"]["ports"]
    address = service["spec"]["clusterIP"]
    # The address and nothing secret: no token, no header.
    assert server["env"] == {"MCP_HTTP_URL": f"http://{address}:{port['port']}/mcp", "no_proxy": address}
    assert "socat" not in json.dumps(servers) and ".sock" not in json.dumps(servers)


def test_a_run_on_pilot_still_has_socat_to_the_socket(make):
    servers = json.loads(started_kit(make(runs_on="pilot", grafana=True))["mcp.json"])["mcpServers"]
    assert servers["grafana"] == {
        "type": "stdio", "command": "/usr/bin/socat", "args": ["STDIO", "UNIX-CONNECT:/run/factory-grafana-mcp.sock"]}


@pytest.mark.parametrize("runs_on", ["silhouette", "pilot"])
def test_a_stage_without_grafana_gets_no_grafana_server(make, runs_on):
    kit = started_kit(make(runs_on=runs_on))
    assert set(json.loads(kit["mcp.json"])["mcpServers"]) == {"gateway"}
    assert json.loads(kit["manifest.json"])["grafana"] is False


class Hop(BaseHTTPRequestHandler):
    """The gate, or a proxy: it keeps each request's target, which a proxy gets as a whole URL."""

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.asked.append(self.path)
        data = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"from": self.server.name}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def hops():
    """A gate and a proxy, each on a port of its own."""
    made = []
    for name in ("gate", "proxy"):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Hop)
        server.name, server.asked = name, []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        made.append(server)
    yield made
    for server in made:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("elsewhere", [{}, {"NO_PROXY": "example.com"}, {"NO_PROXY": "example.com", "no_proxy": "example.com"}])
def test_the_bridge_calls_the_gate_past_whatever_proxy_the_pod_has(make, hops, elsewhere):
    gate, proxy = hops
    server = json.loads(started_kit(make(grafana=True))["mcp.json"])["mcpServers"]["grafana"]
    # The kit's own settings, with the gate of this test at the Service's address.
    (service,) = documents(SILHOUETTE / "grafana-gate" / "service.yaml")
    address, port = service["spec"]["clusterIP"], service["spec"]["ports"][0]["port"]
    here = {
        name: value.replace(f"{address}:{port}", f"127.0.0.1:{gate.server_port}").replace(address, "127.0.0.1")
        for name, value in server["env"].items()
    }
    names = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    pod = {"PATH": os.environ["PATH"]} | dict.fromkeys(names, f"http://{RUN}:x@127.0.0.1:{proxy.server_port}") | elsewhere

    def call(env):
        done = subprocess.run(
            [sys.executable, str(RUN_IMAGE_DIR / "mcp-http-stdio.py")],
            env=env, input='{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n', capture_output=True, text=True, timeout=60, check=False,
        )
        assert (done.returncode, done.stderr) == (0, "")
        return json.loads(done.stdout)["result"]["from"]

    # A server's own variables come over those of the harness that starts it.
    assert call(pod | here) == "gate"
    assert (gate.asked, proxy.asked) == (["/mcp"], [])
    # Without the kit's setting the same call does go to the proxy, so the test can tell.
    assert call(pod | {"MCP_HTTP_URL": here["MCP_HTTP_URL"]}) == "proxy"
    assert (gate.asked, proxy.asked) == (["/mcp"], [here["MCP_HTTP_URL"]])


# --- Its end, however it comes ----------------------------------------------------------------


def dies(world):
    world.api.status = terminated(137)


def deleted(world):
    del world.api.objects[("pods", POD)]


def finds_nothing(world):
    world.leaves(None)
    world.ends(1)


@pytest.mark.parametrize(
    ("ends", "outcome", "releases"),
    [
        (finds_nothing, "no-result", [REFUSED]),
        (dies, "no-result", [REFUSED]),
        (deleted, "stopped", [("wrk00002", "stopped")]),
        (lambda world: setattr(world.api, "status", terminated(1, "setup failed at clone")), "start-failed", [FAILED_START]),
    ],
    ids=["the-harness-failed", "the-container-died", "the-pod-is-gone", "a-late-failed-setup"],
)
def test_a_run_that_failed_is_released_and_removed(make, capsys, ends, outcome, releases):
    world = make()
    world.tick()
    ends(world)
    assert world.tick() == 0
    assert run_line(capsys.readouterr().out)["outcome"] == outcome
    assert world.queue.releases == releases and world.closes() == [] and world.gone()


def test_a_run_at_its_cap_is_stopped_then_removed_and_its_claim_left_to_expire(make, capsys):
    world = make()
    world.tick()
    world.up_for(minutes=CAP - 1)
    assert world.tick() == 0 and "stop" not in world.api.pod.verbs
    world.up_for(minutes=CAP)
    assert world.tick() == 0
    # Stopped in this tick; its end is read in a later one, with the record that says who stopped it.
    assert "stop" in world.api.pod.verbs and set(world.api.objects) == ALL and world.records()[0]["stopped"] is True
    capsys.readouterr()
    assert world.tick() == 0
    fields = run_line(capsys.readouterr().out)
    # As a unit at its cap: nothing is submitted, whatever it left, and the board counts the expiry.
    assert (fields["outcome"], fields["released"], fields["unit"]) == ("cap", "no", "timeout")
    assert world.queue.releases == [] and world.closes() == [] and world.gone()


def test_a_stop_that_failed_is_tried_again_and_is_still_the_cap(make, capsys):
    world = make()
    world.tick()
    world.up_for(minutes=CAP)
    world.api.pod.cut += ["stop"] * pod_runner.ATTEMPTS
    assert world.tick() == 1 and world.records()[0]["stopped"] is True
    assert world.tick() == 0 and world.api.pod.now["state"] == "ended"
    capsys.readouterr()
    assert world.tick() == 0
    assert run_line(capsys.readouterr().out)["outcome"] == "cap" and world.gone()


def test_a_run_that_ended_before_the_stop_reached_it_keeps_its_result(make):
    world = make()
    world.tick()
    world.up_for(minutes=CAP)
    world.api.pod.stop = lambda stdin: Done(0)
    world.tick()
    world.ends()
    assert world.tick() == 0
    assert world.closes() == [READY["close"]] and world.gone()


# --- A start that fails -----------------------------------------------------------------------


def refused_pod(world):
    world.api.failing[("create", POD)] = "Invalid"


def no_image(world):
    waiting = {"waiting": {"reason": "ImagePullBackOff"}}
    world.api.status = {"phase": "Pending", "containerStatuses": [{"name": "run", "state": waiting}]}


def failed_setup(world):
    def state(stdin):
        # The setup is going on in this answer, and over by the next look.
        world.api.status = terminated(1, "setup failed at clone")
        return Done(0, b'{"state": "setup"}\n')

    world.api.pod.state = state


@pytest.mark.parametrize("breaks", [refused_pod, no_image, failed_setup])
def test_a_failed_start_releases_the_claim_and_leaves_nothing(make, capsys, breaks):
    world = make()
    breaks(world)
    assert world.tick() == 1
    assert world.queue.releases == [FAILED_START] and world.gone()
    assert f"event=start run={RUN} item=wrk00002 outcome=start-failed released=yes" in capsys.readouterr().out
    # It counts toward the item's start back-off, as a unit's does, a failed setup included.
    assert json.loads((world.state / "start-failures.json").read_text())["wrk00002"]["failures"] == 1


@pytest.mark.parametrize("login", ["refused", "timed out"])
def test_a_failed_login_releases_the_claim_and_leaves_nothing(make, login):
    world = make(login=login)
    assert world.tick() == 1
    assert world.queue.releases == [FAILED_START] and world.gone()


def test_a_setup_longer_than_a_start_waits_is_left_to_the_next_tick(make):
    world = make()
    world.api.pod.then = {"state": "setup"}
    assert world.tick() == 0 and set(world.api.objects) == ALL and world.queue.releases == []
    # Still going, then over.
    assert world.tick() == 0 and set(world.api.objects) == ALL
    world.ends()
    assert world.tick() == 0 and world.closes() == [READY["close"]] and world.gone()


# --- The start back-off, for a setup that outlasts the start's wait (homelab#4683) --------------


def slow_setup(world):
    """The next pod's setup is still going when its start has waited for it."""
    world.up_for(minutes=1)
    world.api.pod = Script()
    world.api.pod.then = {"state": "setup"}
    world.leaves(READY)


def test_an_item_whose_setup_fails_after_the_start_s_wait_three_times_in_a_row_backs_off(make, capsys):
    world = make()
    current = issue_hash(ISSUES[0], "parked")
    item = {**WORK, "input_hash": current}

    def queued():
        world.queue.listing["items"] = [item]
        slow_setup(world)

    queued()
    # A claim that is given back is in the queue again for the same tick's decision.
    world.queue.given_back = queued
    assert world.tick() == 0
    for failures in (1, 2):
        world.api.status = terminated(1, "setup failed at clone")
        capsys.readouterr()
        assert world.tick() == 0 and world.failed_starts() == failures
        assert "does=start item=wrk00002" in dispatch_lines(capsys.readouterr().out)[0]
    world.api.status = terminated(1, "setup failed at clone")
    assert world.tick() == 0 and world.failed_starts() == 3
    # Held in the very tick that counted the third.
    assert "does=none gate=start-backoff item=wrk00002" in dispatch_lines(capsys.readouterr().out)[0]
    assert world.queue.releases == [FAILED_START] * 3 and [claim["hash"] for claim in world.queue.claims] == [current] * 3 and world.gone()
    assert json.loads((world.state / "start-failures.json").read_text())["wrk00002"]["hash"] == current
    # And passed over for the item behind it.
    world.cfg = dataclasses.replace(world.cfg, dispatcher_mode="dry-run")
    world.queue.listing["items"] = [item, CONTINUATION]
    assert world.tick() == 0
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert "does=would-start item=wrk00001" in line and "skipped=wrk00002:start-backoff" in line


@pytest.mark.parametrize(
    "now",
    [{"state": "running"}, {"state": "ended", "exit_status": 0, "stopped": False}, {"state": "ended", "exit_status": 1, "stopped": False}],
    ids=["it-runs", "it-ended", "its-harness-failed"],
)
def test_a_setup_that_outlasts_the_wait_and_succeeds_clears_the_count_once_it_is_over(make, now):
    world = make()
    world.fail_starts(2)
    slow_setup(world)
    # Neither the start nor a tick that finds the setup going on says anything about it.
    for _ in range(2):
        assert world.tick() == 0 and set(world.api.objects) == ALL and world.failed_starts() == 2
    world.api.pod.now = now
    assert world.tick() == 0 and world.failed_starts() == 0


@pytest.mark.parametrize("runs_on", ["silhouette", "pilot"])
def test_a_start_that_saw_its_setup_succeed_clears_the_count(make, runs_on):
    world = make(runs_on=runs_on)
    world.fail_starts(2)
    assert world.tick() == 0 and len(world.records()) == 1 and world.failed_starts() == 0


# --- A removal that fails---------------------------------------------------------------------


@pytest.mark.parametrize("name", [POD, LOGIN, GITHUB, CREDENTIALS])
def test_what_an_ended_run_could_not_have_removed_is_removed_in_a_later_tick(make, name):
    world = make()
    world.tick()
    world.ends()
    world.api.failing[("delete", name)] = "InternalError"
    for _ in range(2):
        assert world.tick() == 1
        assert [key[1] for key in world.api.objects] == [name] and world.records()[0]["handled"] == "closed"
    world.api.failing.clear()
    assert world.tick() == 0 and world.gone()
    # Its result was submitted once, and its record sent once.
    assert world.closes() == [READY["close"]] and len(world.queue.reports) == 1


def test_what_a_failed_start_could_not_remove_is_removed_in_a_later_tick(make):
    world = make()
    refused_pod(world)
    world.api.failing[("delete", LOGIN)] = "InternalError"
    assert world.tick() == 1
    assert set(world.api.objects) == {("secrets", LOGIN)} and world.queue.releases == [FAILED_START]
    assert world.records()[0]["handled"] == "start-failed"
    assert world.tick() == 1 and set(world.api.objects) == {("secrets", LOGIN)}
    world.api.failing.clear()
    assert world.tick() == 0 and world.gone()
    # The claim was given back once, by the tick whose start failed.
    assert world.queue.releases == [FAILED_START] and world.queue.reports == []


# --- A tick that is killed --------------------------------------------------------------------


def killing(world, step, *, after):
    """The tick is killed at this step of the start, before it or once it is done."""
    real = getattr(world.pods, step)

    def cut(*args):
        if after:
            real(*args)
        raise Killed

    setattr(world.pods, step, cut)
    return lambda: setattr(world.pods, step, real)


@pytest.mark.parametrize(
    ("step", "after", "left"),
    [("_create", False, set()), ("_create", True, ALL), ("_put", False, ALL)],
    ids=["before-anything-was-made", "with-its-pod", "before-the-kit"],
)
def test_a_start_whose_tick_was_killed_leaves_nothing_for_good(make, step, after, left):
    world = make()
    revive = killing(world, step, after=after)
    with pytest.raises(Killed):
        world.tick()
    assert set(world.api.objects) == left and world.records()[0]["starting"] is True and world.queue.releases == []
    revive()
    assert world.tick() == 0
    assert world.queue.releases == [FAILED_START] and world.gone()
    # As a lost start's (#3424), it says nothing about the item.
    assert world.failed_starts() == 0


def test_a_run_that_has_its_kit_goes_on_though_its_tick_was_killed(make):
    world = make()
    revive = killing(world, "_put", after=True)
    with pytest.raises(Killed):
        world.tick()
    revive()
    assert world.tick() == 0
    assert "starting" not in world.records()[0] and set(world.api.objects) == ALL and world.queue.releases == []
    world.ends()
    assert world.tick() == 0 and world.closes() == [READY["close"]] and world.gone()


# --- What stays as it was ---------------------------------------------------------------------


def test_a_tick_with_no_stage_on_silhouette_asks_nothing_of_it(make, monkeypatch, tmp_path):
    # Not a call for a run's whole life on pilot, and no kubeconfig to make the calls' object.
    monkeypatch.setattr(pod_runner, "KUBECONFIG", str(tmp_path / "missing" / "kubeconfig"))
    SilhouettePods()
    world = make(runs_on="pilot")
    assert world.tick() == 0
    world.mint = minting([], token=NEW_TOKEN, expires="2026-11-24T13:50:00Z")
    assert world.tick(NOW + timedelta(minutes=50)) == 0
    assert "runs_on" not in world.records()[0]
    world.unit = EXITED
    assert world.tick(NOW + timedelta(minutes=51)) == 0
    assert world.closes() == [READY["close"]] and world.records() == []
    assert world.wrapper.commands() == ["start", "token", "collect", "out", "park"]
    assert world.asked == [] and world.login.calls == []


def test_a_ticket_s_run_there_starts_from_the_note_and_leaves_the_parked_directory_alone(make):
    world = make()
    home = "work-20261227T120000Z-abc122"
    parked = {
        "issue": {"repo": HOMELAB, "number": 101}, "pull_requests": [], "runs": 1, "points": 2, "cost_usd": 0.5,
        "home": home, "session_id": "a-session", "handoff": "Left: the second widget.", "handoff_run": home,
    }
    tickets.keep(world.state / tickets.DIR, parked)
    assert world.tick() == 0
    kit = untar(world.api.pod.kit)
    assert kit["handoff.md"].decode() == parked["handoff"] and "--resume" not in json.loads(kit["agent.json"])["argv"]
    world.ends()
    assert world.tick() == 0 and world.gone() and world.wrapper.calls == []
    (ticket,) = tickets.every(world.state / tickets.DIR)
    # The directory is still the ticket's, for the sweep; the session in it is not the last run's.
    assert (ticket["home"], ticket["session_id"], ticket["runs"]) == (home, None, 2)
    assert ticket["pull_requests"] == [{"repo": MUSIC, "number": 12}]


def test_a_ticket_whose_only_run_was_there_has_no_parked_directory(make):
    world = make()
    world.tick()
    world.ends()
    world.tick()
    (ticket,) = tickets.every(world.state / tickets.DIR)
    assert "home" not in ticket and ticket["runs"] == 1


def test_a_seat_there_is_left_out_of_the_status_without_an_error(make, capsys):
    world = make()
    world.tick()
    runner = world.runner()
    assert runner.is_on_silhouette(RUN) and not runner.is_on_silhouette("work-20261227T120000Z-abc122")
    capsys.readouterr()
    running = [{"item": "wrk00002", "run": f"run:{RUN}", "seat": "oslo"}]
    assert asyncio.run(main_module._seats(world.cfg, running, lambda run_id: None)) == []
    assert capsys.readouterr().out == ""
