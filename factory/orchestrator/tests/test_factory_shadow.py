"""The shadow reviewers (shadow.py, #3410): their config, the queue a closed review fills, one
shadow run at a time with a read-only token and no board, what is kept when one ends, and the
gating in the tick. Against fakes for the wrapper, the unit's state and the token call."""

import asyncio
import copy
import dataclasses
import io
import json
import tarfile
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from helpers_factory import HOMELAB, STAGES, FakeSchemas, config, result_schema

from factory.orchestrator import __main__ as main_module
from factory.orchestrator import config as config_module
from factory.orchestrator import dispatcher, usage
from factory.orchestrator.config import ConfigError, ShadowArm
from factory.orchestrator.runner import RunnerError, SystemdRunner, UnitState, prompt
from factory.orchestrator.secret import Secret
from factory.orchestrator.shadow import (
    QUEUE_MAX_AGE,
    READ_ONLY,
    ShadowRunner,
    pr_key,
)

FACTORY = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
HEAD = "ab" * 20
ITEM = {
    "id": "rev00001",
    "kind": "review",
    "urgent": False,
    "subject": f"pr {HOMELAB}#88",
    "fields": {"kind": "review", "repo": HOMELAB, "number": 88, "head_sha": HEAD},
}
KEY = f"sometimeskind_homelab-88-{HEAD[:12]}"
CHECKS = [{"check": name, "outcome": "pass"} for name in ("scope", "done-when", "test", "quoted-data")]
CLOSE = {"verdict": "pass", "summary": "Fine.", "checks": CHECKS, "comment": 1}
NEON = ShadowArm("neon", "agy", "gemini-4-neon-high")
OPUS = ShadowArm("opus", "claude", "claude-opus-5-5", grafana=True)
EXITED = UnitState("loaded", "active", "exited", "success", "0")
RUNNING = UnitState("loaded", "active", "running")
GH_TOKEN = "ghs_shadowReadOnly0123456789"


def tar(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            data = data if isinstance(data, bytes) else json.dumps(data).encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def untar(data):
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        return {m.name: (archive.extractfile(m).read() if m.isfile() else None) for m in archive.getmembers()}


class FakeSudo:
    def __init__(self, collected=None, out=None, fail=()):
        self.calls, self.collected, self.out, self.fail = [], collected or {}, out or {}, set(fail)

    def __call__(self, args, stdin):
        self.calls.append((args, stdin))
        if args[0] in self.fail:
            raise RunnerError(f"factory-run {args[0]} failed (2): refused")
        if args[0] == "collect":
            return tar(self.collected)
        if args[0] == "out":
            return self.out.get(args[2], b"")
        return b""

    def commands(self):
        return [args[0] for args, _ in self.calls]

    def kit(self):
        ((_, stdin),) = [(args, stdin) for args, stdin in self.calls if args[0] == "start"]
        return untar(stdin)


class FakeMint:
    def __init__(self):
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        return {
            "token": GH_TOKEN,
            "expires_at": "2026-12-09T13:00:00Z",
            "permissions": dict(request["permissions"]),
            "repositories": [{"full_name": f"sometimeskind/{name}"} for name in request["repositories"]],
        }


def cfg_with(*arms):
    return config(stages={**STAGES, "review": dataclasses.replace(STAGES["review"], shadows=tuple(arms))})


def shadow(tmp_path, *arms, sudo=None, state=EXITED, mint=None, schemas=None):
    runner = ShadowRunner(
        cfg_with(*arms),
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=FACTORY,
        sudo=sudo or FakeSudo(),
        show=lambda run_id: state if not callable(state) else state(run_id),
        issue_files=lambda item: {"issues/3410.md": b"# the issue\n"},
        mint=mint or FakeMint(),
        critical_namespaces=lambda: ["mail"],
        sha="abc1234",
        result_schemas=FakeSchemas() if schemas is None else schemas,
    )
    return runner


def review_record(run_id="review-20261209T110000Z-aaa111"):
    return {"run_id": run_id, "item_id": ITEM["id"], "stage": "review", "model": "claude-fable-5-2", "started_at": "2026-12-09T11:00:00+00:00", "item": ITEM, "closed_with": CLOSE}


def queued(tmp_path, *arms, at=NOW, **kwargs):
    runner = shadow(tmp_path, *arms, **kwargs)
    runner.queue(review_record(), {"outcome": "closed", "cost_usd": "1.20", "minutes": "9"})
    path = tmp_path / "state" / "shadow" / "queue.json"
    path.write_text(json.dumps([entry | {"queued_at": at.isoformat()} for entry in json.loads(path.read_text())]))
    return runner


def step(runner, *, may_start=True, claude=True, now=NOW):
    async def may_start_claude():
        return claude

    return asyncio.run(runner.step(may_start=may_start, may_start_claude=may_start_claude, now=now))


def lines(out, event="shadow"):
    return [dict(part.split("=", 1) for part in line.split()) for line in out.splitlines() if line.startswith(f"event={event} ")]


# --- the config ---


def test_trunk_s_review_stage_has_the_neon_arm_only():
    # #3410: no Opus arm since #3703 put the real review on Opus; its result is the control.
    cfg = config_module.load(FACTORY / "factory.toml")
    assert cfg.stages["review"].shadows == (NEON,)
    assert all(not stage.shadows for name, stage in cfg.stages.items() if name != "review")


def stage_toml(tmp_path, shadows, name="review", token=True):
    text = 'cap_minutes = 40\n[[seats]]\nname = "dublin"\ntype = "normal"\n'
    if token:
        text += '[token]\nrepos = "item"\n[token.permissions]\npull_requests = "write"\n'
    for arm in shadows:
        text += "[[shadows]]\n" + "".join(f"{key} = {json.dumps(value)}\n" for key, value in arm.items())
    return config_module._stage(name, tomllib.loads(text))


@pytest.mark.parametrize(
    ("arm", "why"),
    [
        ({"name": "neon", "harness": "agy", "model": "gemini-4-neon-high", "grafana": True}, "no Grafana"),
        ({"name": "neon", "harness": "agy", "model": "claude-opus-5-5"}, "not a model ID of agy"),
        ({"name": "opus", "harness": "claude", "model": "gemini-4-neon-high"}, "not a model ID of claude"),
        ({"name": "neon", "harness": "gemini", "model": "gemini-4-neon-high"}, "harness is one of"),
        ({"name": "review", "harness": "claude", "model": "claude-opus-5-5"}, "not an arm's name"),
        ({"name": "Neon 2", "harness": "agy", "model": "gemini-4-neon-high"}, "not an arm's name"),
        ({"name": "neon", "harness": "agy", "model": "--yolo"}, "not a model ID"),
        ({"name": "neon", "harness": "agy", "model": "gemini-4-neon-high", "kubectl": True}, "unknown key"),
    ],
)
def test_an_arm_that_would_reach_further_or_is_malformed_is_refused(tmp_path, arm, why):
    with pytest.raises(ConfigError, match=why):
        stage_toml(tmp_path, [arm])


def test_shadows_are_the_review_stage_s_with_a_token_and_names_once(tmp_path):
    neon = {"name": "neon", "harness": "agy", "model": "gemini-4-neon-high"}
    with pytest.raises(ConfigError, match="the review stage's"):
        stage_toml(tmp_path, [neon], name="work")
    with pytest.raises(ConfigError, match="needs one"):
        stage_toml(tmp_path, [neon], token=False)
    with pytest.raises(ConfigError, match="twice"):
        stage_toml(tmp_path, [neon, neon])
    assert stage_toml(tmp_path, [neon]).shadows == (NEON,)


# --- the queue ---


def test_a_closed_review_queues_its_head_for_every_arm_and_keeps_its_own_close(tmp_path, capsys):
    runner = shadow(tmp_path, NEON, OPUS)
    runner.queue(review_record(), {"outcome": "closed", "cost_usd": "1.20"})
    entries = json.loads((tmp_path / "state" / "shadow" / "queue.json").read_text())
    assert [(e["arm"], e["key"], e["item"]) for e in entries] == [("neon", KEY, ITEM), ("opus", KEY, ITEM)]
    own = tmp_path / "state" / "shadow" / "results" / KEY / "review"
    assert json.loads((own / "result.json").read_text()) == {"close": CLOSE}
    assert json.loads((own / "run.json").read_text())["cost_usd"] == "1.20"
    assert (tmp_path / "state" / "shadow").stat().st_mode & 0o777 == 0o700
    assert lines(capsys.readouterr().out) == [{"event": "shadow", "does": "queued", "review": "review-20261209T110000Z-aaa111", "pr": KEY, "arms": "neon,opus"}]


def test_a_head_shadowed_already_is_not_queued_again(tmp_path, capsys):
    runner = shadow(tmp_path, NEON)
    runner.queue(review_record(), {"outcome": "closed"})
    runner.queue(review_record("review-20261209T113000Z-bbb222"), {"outcome": "closed"})
    assert len(json.loads((tmp_path / "state" / "shadow" / "queue.json").read_text())) == 1
    assert lines(capsys.readouterr().out)[-1]["why"] == "shadowed"


def test_an_item_without_a_pr_head_is_refused():
    with pytest.raises(RunnerError):
        pr_key({**ITEM, "fields": {**ITEM["fields"], "head_sha": "../../x"}})
    with pytest.raises(RunnerError):
        pr_key({**ITEM, "fields": {**ITEM["fields"], "repo": "a/b/../c"}})


def test_no_arm_queues_nothing(tmp_path):
    runner = shadow(tmp_path)
    runner.queue(review_record(), {"outcome": "closed"})
    assert not (tmp_path / "state" / "shadow").exists()


# --- the runner tells it of closed reviews only ---


class FakeRunBoard:
    def __init__(self, item):
        self.item = item

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def my_item(self):
        return self.item

    async def close_my_item(self, result):
        return {"status": "closed"}


class FakeDispatcher:
    async def release(self, item_id, reason):
        return {"status": "released"}

    async def report_run(self, record):
        return {"status": "recorded", "run": record["run"]}


@pytest.mark.parametrize(("result", "told"), [({"close": CLOSE}, True), ({"close": {"verdict": "pass"}}, False)])
def test_the_runner_tells_of_a_review_the_board_closed_with_the_item_it_read(tmp_path, result, told):
    from factory.orchestrator.config import Seat
    from factory.orchestrator.runner import Run

    heard = []
    cfg = cfg_with(NEON)
    runner = SystemdRunner(
        cfg,
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=FACTORY,
        open_board=lambda token: FakeRunBoard(ITEM),
        sudo=FakeSudo({"result.json": result, "harness.tail": b""}),
        show=lambda run_id: EXITED,
        on_review=lambda record, fields: heard.append((record, fields)),
        result_schemas=FakeSchemas(),
    )
    asyncio.run(runner.start(Run(ITEM, "review-20261209T110000Z-aaa111", Secret("run-token"), Seat("dublin", "normal"), None, 40)))
    asyncio.run(runner.finish(FakeDispatcher()))
    if told:
        ((record, fields),) = heard
        assert record["item"] == ITEM and record["closed_with"] == CLOSE and fields["outcome"] == "closed"
    else:
        assert heard == []


def test_a_review_stage_without_arms_keeps_no_item_in_its_record(tmp_path):
    from factory.orchestrator.config import Seat
    from factory.orchestrator.runner import Run

    runner = SystemdRunner(
        config(), state_dir=tmp_path / "state", runtime_dir=tmp_path / "runtime", definition_dir=FACTORY,
        open_board=lambda token: FakeRunBoard(ITEM), sudo=FakeSudo(), show=lambda run_id: RUNNING,
        result_schemas=FakeSchemas(),
    )
    asyncio.run(runner.start(Run(ITEM, "review-20261209T110000Z-aaa111", Secret("run-token"), Seat("dublin", "normal"), None, 40)))
    (record,) = runner.records()
    assert "item" not in record


# --- the start ---


def test_a_neon_run_starts_with_a_read_only_token_no_mcp_and_a_shadow_prompt(tmp_path, capsys):
    sudo, mint = FakeSudo(), FakeMint()
    runner = queued(tmp_path, NEON, sudo=sudo, mint=mint)
    assert step(runner) == 0
    (args, _), = [(a, s) for a, s in sudo.calls if a[0] == "start"]
    run_id = args[1]
    assert args == ["start", run_id, "40", "yes"] and run_id.startswith("review-20261209T120000Z-")
    assert mint.requests == [{"repositories": ["homelab"], "permissions": READ_ONLY}]
    kit = sudo.kit()
    assert "mcp.json" not in kit and "board-token" not in json.dumps({k: str(v) for k, v in kit.items()})
    manifest, agent = json.loads(kit["manifest.json"]), json.loads(kit["agent.json"])
    assert (manifest["shadow"], manifest["kubectl"], manifest["grafana"], manifest["model"], manifest["stage"]) == ("neon", False, False, "gemini-4-neon-high", "review")
    # A shadow run is told its limits too (#3859), from its own manifest.
    prompt_text = kit["system-prompt.md"].decode()
    assert f"\n- Started: {manifest['started_at']}\n" in prompt_text and "\n- Time cap: 40 minutes." in prompt_text
    assert agent["harness"] == "agy" and agent["argv"][:5] == ["agy", "--output-format", "stream-json", "--model", "gemini-4-neon-high"]
    assert "shadow run" in agent["argv"][-1] and "Write nothing to GitHub" in agent["argv"][-1]
    assert json.loads(kit["item.json"]) == ITEM and kit["issues/3410.md"] == b"# the issue\n"
    assert "role/agy-settings.json" in kit and GH_TOKEN not in json.dumps({k: str(v) for k, v in kit.items()})
    # The token file is gone once the start returns; the record names the PR and the arm.
    assert not (tmp_path / "runtime" / "runs" / run_id / "github-token").exists()
    (record,) = runner.records()
    assert (record["shadow"], record["key"], record["review"]) == ("neon", KEY, "review-20261209T110000Z-aaa111")
    assert json.loads((tmp_path / "state" / "shadow" / "queue.json").read_text()) == []
    assert lines(capsys.readouterr().out)[-1]["does"] == "started"


class SecretsSudo(FakeSudo):
    """Notes the secret files that are there while the wrapper's start runs."""

    def __init__(self, runs):
        super().__init__()
        self._runs, self.seen = runs, set()

    def __call__(self, args, stdin):
        if args[0] == "start":
            self.seen = {path.name for path in (self._runs / args[1]).iterdir()}
        return super().__call__(args, stdin)


@pytest.mark.parametrize(("arm", "servers"), [(NEON, None), (OPUS, {"grafana"})], ids=["agy", "claude"])
def test_a_shadow_run_gets_no_tool_gateway_though_its_stage_has_it(tmp_path, arm, servers):
    """homelab#4576: the review stage has `gateway = true`, and a shadow run has no claim, so
    its kit names no gateway server, its manifest says so and it gets no token."""
    assert config_module.load(FACTORY / "factory.toml").stages["review"].gateway is True
    sudo = SecretsSudo(tmp_path / "runtime" / "runs")
    runner = queued(tmp_path, arm, sudo=sudo)
    review = dataclasses.replace(runner._cfg.stages["review"], gateway=True)
    runner._cfg = dataclasses.replace(runner._cfg, stages={**runner._cfg.stages, "review": review})
    step(runner)
    kit = sudo.kit()
    assert json.loads(kit["manifest.json"])["gateway"] is False
    assert (set(json.loads(kit["mcp.json"])["mcpServers"]) if "mcp.json" in kit else None) == servers
    assert "github-token" in sudo.seen and "gateway-token" not in sudo.seen


def test_an_opus_run_gets_the_grafana_gate_and_its_model(tmp_path):
    sudo = FakeSudo()
    runner = queued(tmp_path, OPUS, sudo=sudo)
    step(runner)
    kit = sudo.kit()
    agent = json.loads(kit["agent.json"])
    assert "mcp.json" in kit and json.loads(kit["manifest.json"])["grafana"] is True
    argv = agent["argv"]
    assert agent["harness"] == "claude" and argv[argv.index("--model") + 1] == "claude-opus-5-5"
    assert argv[argv.index("--mcp-config") + 1].endswith("/kit/mcp.json")


def test_one_shadow_run_at_a_time(tmp_path):
    sudo = FakeSudo()
    runner = queued(tmp_path, NEON, OPUS, sudo=sudo, state=RUNNING)
    step(runner)
    step(runner)
    assert sudo.commands() == ["start"] and len(runner.records()) == 1
    assert [e["arm"] for e in json.loads((tmp_path / "state" / "shadow" / "queue.json").read_text())] == ["opus"]


def test_nothing_starts_when_the_tick_says_no(tmp_path):
    sudo = FakeSudo()
    runner = queued(tmp_path, NEON, sudo=sudo)
    step(runner, may_start=False)
    assert sudo.commands() == [] and len(json.loads((tmp_path / "state" / "shadow" / "queue.json").read_text())) == 1


def test_a_claude_arm_waits_for_the_subscription_and_an_agy_arm_behind_it_goes(tmp_path):
    sudo = FakeSudo()
    runner = queued(tmp_path, OPUS, NEON, sudo=sudo)
    step(runner, claude=False)
    assert json.loads(sudo.kit()["manifest.json"])["shadow"] == "neon"
    assert [e["arm"] for e in json.loads((tmp_path / "state" / "shadow" / "queue.json").read_text())] == ["opus"]


def test_an_old_entry_and_one_of_an_arm_no_longer_configured_are_dropped(tmp_path, capsys):
    sudo = FakeSudo()
    runner = queued(tmp_path, NEON, OPUS, sudo=sudo, at=NOW - QUEUE_MAX_AGE - timedelta(minutes=1))
    step(runner)
    assert sudo.commands() == [] and json.loads((tmp_path / "state" / "shadow" / "queue.json").read_text()) == []
    queued(tmp_path / "b", NEON, OPUS, sudo=sudo)
    # The same state, with opus taken out of the config: its entry goes, neon's starts.
    step(shadow(tmp_path / "b", NEON, sudo=sudo))
    assert sudo.commands() == ["start"]
    assert [d["arm"] for d in lines(capsys.readouterr().out) if d["does"] == "dropped"] == ["neon", "opus", "opus"]


def test_a_start_that_fails_is_not_retried_and_leaves_no_record_or_token(tmp_path, capsys):
    sudo = FakeSudo(fail={"start"})
    runner = queued(tmp_path, NEON, sudo=sudo)
    assert step(runner) == 1
    assert runner.records() == [] and json.loads((tmp_path / "state" / "shadow" / "queue.json").read_text()) == []
    assert not any((tmp_path / "runtime" / "runs").rglob("github-token"))
    assert lines(capsys.readouterr().out)[-1]["does"] == "start-failed"


# --- the review schema, from the board at the start (homelab#4166) ---


def served_review(**close):
    """The review schema as a board at another commit serves it, its summary's properties
    changed by `close`."""
    schema = copy.deepcopy(result_schema("review"))
    schema["board"]["commit"] = "e" * 40
    schema["close"]["properties"]["summary"] |= close
    return schema


def test_a_shadow_run_s_kit_has_the_review_schema_the_board_served_and_its_record_keeps_it(tmp_path):
    sudo, served = FakeSudo(), served_review()
    schemas = FakeSchemas(served={"review": served})
    runner = queued(tmp_path, NEON, sudo=sudo, schemas=schemas)
    assert step(runner) == 0
    assert schemas.asked == ["review"]
    assert json.loads(sudo.kit()["check/result.schema.json"]) == served
    (record,) = runner.records()
    assert record["result_schema"] == served


def test_a_board_that_refuses_the_schema_fails_the_shadow_start(tmp_path, capsys):
    sudo = FakeSudo()
    runner = queued(tmp_path, NEON, sudo=sudo, schemas=FakeSchemas(refuse="Error calling tool 'result_schemas': refused"))
    assert step(runner) == 1
    # The entry is gone, as for any failed start, and nothing was started or kept.
    assert sudo.commands() == [] and runner.records() == []
    assert json.loads((tmp_path / "state" / "shadow" / "queue.json").read_text()) == []
    assert lines(capsys.readouterr().out)[-1]["does"] == "start-failed"


def test_a_shadow_result_is_checked_against_the_schema_its_record_kept(tmp_path, capsys):
    # The schema the run was given takes no summary over two characters; the board's now
    # (the fixture) would take CLOSE's. The end reads the record's copy and asks no board.
    schemas = FakeSchemas(served={"review": served_review(maxLength=2)})
    states = {"now": RUNNING}
    sudo = FakeSudo({"result.json": {"close": CLOSE}, "harness.tail": agy_tail()})
    runner = queued(tmp_path, NEON, sudo=sudo, state=lambda run_id: states["now"], schemas=schemas)
    step(runner)
    states["now"] = EXITED
    assert step(runner, may_start=False, now=NOW + timedelta(minutes=12)) == 0
    assert lines(capsys.readouterr().out)[-1]["outcome"] == "invalid" and schemas.asked == ["review"]


# --- the end ---


def agy_tail(status="SUCCESS", error=""):
    result = {"conversation_id": "c1", "status": status, "response": "done", "error": error, "usage": {"input_tokens": 9}}
    return (json.dumps({"event": "step_update"}) + "\n" + json.dumps({"event": "result", "result": result}) + "\n").encode()


def ended(tmp_path, collected, out=None, *arms):
    arms = arms or (NEON,)
    states = {"now": RUNNING}
    sudo = FakeSudo(collected, out)
    runner = queued(tmp_path, *arms, sudo=sudo, state=lambda run_id: states["now"])
    step(runner)
    states["now"] = EXITED
    status = step(runner, may_start=False, now=NOW + timedelta(minutes=12))
    return status, runner, sudo


def test_an_ended_run_s_result_comment_and_transcript_are_kept_then_it_is_removed(tmp_path, capsys):
    result = {"close": CLOSE | {"verdict": "block", "block": "fixable"}}
    status, runner, sudo = ended(tmp_path, {"result.json": result, "harness.tail": agy_tail()}, {"harness.out": b"stream\n", "comment.md": b"**Review: block**\n"})
    assert status == 0 and sudo.commands() == ["start", "collect", "out", "out", "remove"]
    assert [args[2] for args, _ in sudo.calls if args[0] == "out"] == ["harness.out", "comment.md"]
    kept = tmp_path / "state" / "shadow" / "results" / KEY / "neon"
    assert json.loads((kept / "result.json").read_text()) == result
    assert (kept / "harness.out").read_bytes() == b"stream\n" and (kept / "comment.md").read_bytes() == b"**Review: block**\n"
    run = json.loads((kept / "run.json").read_text())
    assert (run["harness"], run["minutes"], run["model"]) == ("finished", "12", "gemini-4-neon-high")
    assert runner.records() == [] and not any((tmp_path / "runtime" / "runs").glob("*"))
    end = lines(capsys.readouterr().out)[-1]
    assert (end["does"], end["arm"], end["pr"], end["outcome"], end["verdict"]) == ("ended", "neon", KEY, "reviewed", "block")


def test_a_result_that_does_not_check_is_kept_and_said_invalid(tmp_path, capsys):
    result = {"close": {"verdict": "pass"}}
    status, _, _ = ended(tmp_path, {"result.json": result, "harness.tail": agy_tail()})
    assert status == 0 and lines(capsys.readouterr().out)[-1]["outcome"] == "invalid"
    assert json.loads((tmp_path / "state" / "shadow" / "results" / KEY / "neon" / "result.json").read_text()) == result


def test_a_valid_close_is_reviewed_with_its_verdict(tmp_path, capsys):
    status, _, _ = ended(tmp_path, {"result.json": {"close": CLOSE}, "harness.tail": agy_tail()})
    end = lines(capsys.readouterr().out)[-1]
    assert status == 0 and (end["outcome"], end["verdict"]) == ("reviewed", "pass")


def test_a_usage_limit_backs_the_arm_off_and_its_entries_wait(tmp_path, capsys):
    status, runner, sudo = ended(tmp_path, {"harness.tail": agy_tail("ERROR", "You have exhausted your quota")})
    assert status == 0 and "neon" in runner.backing_off(NOW + timedelta(minutes=12))
    out = capsys.readouterr().out
    assert any(d["does"] == "backoff" for d in lines(out)) and lines(out)[-1]["outcome"] == "usage-limit"
    runner.queue(review_record("review-20261209T120000Z-ccc333") | {"item": {**ITEM, "fields": {**ITEM["fields"], "head_sha": "cd" * 20}}}, {"outcome": "closed"})
    step(runner, now=NOW + timedelta(hours=1))
    assert sudo.commands().count("start") == 1
    step(runner, now=NOW + timedelta(hours=6))
    assert sudo.commands().count("start") == 2


def test_a_wrapper_from_before_out_still_keeps_the_result(tmp_path, capsys):
    sudo = FakeSudo({"result.json": {"close": CLOSE}, "harness.tail": agy_tail()}, fail={"out"})
    states = {"now": RUNNING}
    runner = queued(tmp_path, NEON, sudo=sudo, state=lambda run_id: states["now"])
    step(runner)
    states["now"] = EXITED
    assert step(runner, may_start=False) == 0
    assert (tmp_path / "state" / "shadow" / "results" / KEY / "neon" / "result.json").exists()


def test_a_cleanup_that_fails_keeps_the_record_and_starts_nothing_else(tmp_path):
    states = {"now": RUNNING}
    sudo = FakeSudo({"harness.tail": agy_tail()}, fail={"remove"})
    runner = queued(tmp_path, NEON, OPUS, sudo=sudo, state=lambda run_id: states["now"])
    step(runner)
    states["now"] = EXITED
    assert step(runner) == 1
    assert len(runner.records()) == 1 and sudo.commands().count("start") == 1


# --- the prompt ---


def test_a_real_run_s_prompt_says_nothing_of_a_shadow():
    manifest = {"run_id": "review-20261209T120000Z-aaa111", "stage": "review", "seat": "dublin"}
    assert "shadow" not in prompt(manifest)
    assert "comment` is 1" in prompt(manifest | {"shadow": "neon"})


def test_only_an_agy_run_is_told_an_unlisted_command_ends_it():
    """#3410: three Neon runs out of three ended at their first unlisted command (Ask)."""
    manifest = {"run_id": "review-20261209T120000Z-aaa111", "stage": "review", "seat": "shadow", "shadow": "neon"}
    assert "ends your run at once" in prompt(manifest | {"harness": "agy"})
    assert "ends your run at once" not in prompt(manifest | {"harness": "claude"})


# --- the tick's gating ---


class FakeShadows:
    def __init__(self):
        self.asked = []

    async def step(self, *, may_start, may_start_claude, now):
        self.asked.append((may_start, await may_start_claude()))
        return 0


def gated(gates, decision_gate, paused=False, reading=None):
    shadows = FakeShadows()
    starter = main_module.Starter(runner=None, starts_path=Path("/nonexistent/starts.json"), shadows=shadows)
    decision = dispatcher.Decision("none", decision_gate, None, 0, 0)
    asyncio.run(main_module._shadow(config(), starter, gates, decision, paused, NOW))
    return shadows.asked[0]


UNDER = usage.Reading(0.1, 0.1, None, None)
OVER = usage.Reading(0.9, 0.1, None, None)


@pytest.mark.parametrize(
    ("gates", "decision_gate", "paused", "expected"),
    [
        (dispatcher.Gates(usage=UNDER), "empty", False, (True, True)),
        (dispatcher.Gates(usage=UNDER), "stage-off", False, (True, True)),
        (dispatcher.Gates(usage=UNDER), "seat", False, (True, False)),
        (dispatcher.Gates(usage=UNDER), None, False, (True, False)),
        (dispatcher.Gates(usage=OVER), "empty", False, (True, False)),
        (dispatcher.Gates(), "empty", False, (True, False)),
        (dispatcher.Gates(usage=UNDER, usage_backoff=True), "empty", False, (True, False)),
        (dispatcher.Gates(usage=UNDER), "empty", True, (False, True)),
        (dispatcher.Gates(usage=UNDER, infra_window=True), "empty", False, (False, True)),
        (dispatcher.Gates(usage=UNDER, memory_available_mb=100), "empty", False, (False, True)),
        (dispatcher.Gates(usage=UNDER, unreadable=("start-limit",)), "empty", False, (False, False)),
    ],
)
def test_the_tick_gates_every_arm_and_a_claude_arm_more(gates, decision_gate, paused, expected):
    assert gated(gates, decision_gate, paused) == expected


def test_a_shadow_step_that_raises_still_lets_the_merges_run(monkeypatch, capsys):
    async def boom(*args, **kwargs):
        raise RuntimeError("queue.json: disk full")

    monkeypatch.setattr(main_module, "_shadow", boom)
    merged = []

    class Board:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def list_claimable(self):
            return {"items": [], "last_claims": [], "running": [], "paused": False}

    class Runner:
        async def finish(self, board):
            return 0

        async def release_lost(self, board, running, now):
            return running

        def has_runs(self):
            return False

        async def renew_tokens(self, mint, now):
            return None

    async def merges(paused, through):
        merged.append(paused)
        return 0

    starter = main_module.Starter(runner=Runner(), starts_path=Path("/nonexistent/starts.json"), shadows=FakeShadows())
    cfg = dataclasses.replace(config(), dispatcher_mode="run")
    status = asyncio.run(main_module.dispatch(cfg, Board(), {}, dispatcher.Gates(), reconciled=True, now=NOW, starter=starter, merges=merges))
    assert status == 1 and merged == [False] and "disk full" in capsys.readouterr().out
