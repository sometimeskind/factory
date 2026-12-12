"""A stage's fallback model (#3235): a believed usage-limit end on the role's own model starts
the stage's next runs on the fallback until the limit resets, and closes no gate for the other
stages; an end on the fallback too closes the gate, as before."""

import asyncio
import dataclasses
import json
import shutil
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from helpers_factory import STAGES, config
from test_factory_runner import (
    EXITED,
    FAILED,
    GH_TOKEN,
    ITEM,
    RUN_ID,
    RUN_TOKEN,
    FakeDispatcher,
    FakeRunBoard,
    FakeSudo,
    harness_tail,
    run_line,
    untar,
)

from factory.orchestrator import claude_code, dispatcher
from factory.orchestrator import runner as runner_module
from factory.orchestrator.config import ConfigError, Seat, _stage
from factory.orchestrator.runner import Run, SystemdRunner
from factory.orchestrator.secret import Secret
from factory.orchestrator.tokens import GitHubToken

FACTORY = Path(__file__).resolve().parents[2]
OWN, FALLBACK = "sonnet", "claude-opus-5-5"
# A believable reset, relative to the clock the suite runs on: a fixed time passes (#3392).
RESETS_AT = (datetime.now(UTC) + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
RESETS = int(RESETS_AT.timestamp())
# The refusal as Claude Code 2.1.x printed it for the Fable limit, cut to what is read.
REFUSAL = {
    "type": "rate_limit_event",
    "rate_limit_info": {"status": "rejected", "resetsAt": RESETS, "rateLimitType": "seven_day_overage_included"},
}


@pytest.fixture
def definition(tmp_path):
    """A deploy-check role whose settings name the model "sonnet"."""
    root = tmp_path / "factory"
    role = root / "roles" / "deploy-check"
    role.mkdir(parents=True)
    (role / "AGENTS.md").write_text("You check that a merged change is live and healthy.\n")
    (role / "settings.json").write_text(json.dumps({"model": OWN}))
    (root / "results").mkdir()
    shutil.copy(FACTORY / "results" / "deploy-check.json", root / "results" / "deploy-check.json")
    return root


def refused(resets=RESETS):
    event = json.loads(json.dumps(REFUSAL))
    event["rate_limit_info"]["resetsAt"] = resets
    return json.dumps(event).encode() + b"\n" + harness_tail(is_error=True, result="You've hit your Fable limit · resets Dec 2, 12am (UTC).", total_cost_usd=0)


class World:
    def __init__(self, tmp_path, definition, fallback=FALLBACK, now=None):
        stages = {**STAGES, "deploy-check": dataclasses.replace(STAGES["deploy-check"], kubectl=True, fallback_model=fallback)}
        self.sudo, self.state = FakeSudo(), EXITED
        self.state_dir = tmp_path / "state"
        self.runner = SystemdRunner(
            config(stages=stages),
            state_dir=self.state_dir,
            runtime_dir=tmp_path / "runtime",
            definition_dir=definition,
            open_board=lambda token: FakeRunBoard([], ITEM),
            sudo=self.sudo,
            show=lambda run_id: self.state,
            sha="abc1234",
        )

    def start(self, run_id=RUN_ID):
        token = GitHubToken(Secret(GH_TOKEN), "2026-11-29T13:00:00Z", ("sometimeskind/homelab",), {"contents": "read"})
        asyncio.run(self.runner.start(Run(ITEM, run_id, Secret(RUN_TOKEN), Seat("nairobi", "normal"), token, 30)))
        argv = json.loads(untar(self.sudo.calls[-1][1])["agent.json"])["argv"]
        return argv[argv.index("--model") + 1] if "--model" in argv else None

    def end(self, tail, state=FAILED):
        self.sudo.collected, self.state = {"harness.tail": tail}, state
        queue = FakeDispatcher()
        asyncio.run(self.runner.finish(queue))
        return queue

    def gate_closed(self):
        return dispatcher.read_gates(config(), self.state_dir, self.state_dir.parent / "runtime", datetime.now(UTC)).usage_backoff


def test_the_harness_reads_when_the_refused_limit_resets():
    end = claude_code.ending(refused())
    assert (end.outcome, end.resets_at) == ("usage-limit", RESETS_AT)
    assert claude_code.ending(refused(resets="soon")).resets_at is None
    assert claude_code.ending(json.dumps(REFUSAL).encode() + b"\n").resets_at == RESETS_AT


def test_the_harness_takes_a_model_only_when_given_one():
    job = claude_code.AgentJob("/runs/x", "/runs/x/kit/role", "/runs/x/kit/system-prompt.md", "Go.", "s-1")
    assert "--model" not in claude_code.argv(job)
    swapped = claude_code.argv(dataclasses.replace(job, model=FALLBACK))
    assert swapped[swapped.index("--model") + 1] == FALLBACK and swapped.index("--model") > swapped.index("--settings")


def test_a_limit_on_the_role_s_model_moves_the_stage_to_its_fallback_and_stops_nothing_else(tmp_path, definition, capsys):
    world = World(tmp_path, definition)
    assert world.start() is None
    queue = world.end(refused())
    fields = run_line(capsys.readouterr().out)
    assert (fields["model"], fields["outcome"]) == (OWN, "usage-limit") and queue.releases == [("dck00001", "usage-limit")]
    assert not world.gate_closed()
    assert world.runner.models_backing_off(datetime.now(UTC)) == {OWN: RESETS_AT}
    assert world.start("deploy-check-20261126T120100Z-abc124") == FALLBACK
    world.end(harness_tail(), state=EXITED)
    assert run_line(capsys.readouterr().out)["model"] == FALLBACK


def test_a_limit_on_the_fallback_too_closes_the_gate_as_before(tmp_path, definition, capsys):
    world = World(tmp_path, definition)
    world.start()
    world.end(refused())
    assert world.start("deploy-check-20261126T120100Z-abc124") == FALLBACK
    queue = world.end(refused())
    assert queue.releases == [("dck00001", "usage-limit")] and world.gate_closed()


def test_after_the_reset_the_next_run_tries_the_role_s_model(tmp_path, definition):
    world = World(tmp_path, definition)
    world.start()
    world.end(refused(resets=int((datetime.now(UTC) + timedelta(seconds=2)).timestamp())))
    backoff = world.state_dir / runner_module.MODEL_BACKOFF_FILE
    backoff.write_text(json.dumps({OWN: (datetime.now(UTC) - timedelta(seconds=1)).isoformat()}))
    assert world.start("deploy-check-20261126T120100Z-abc124") is None


@pytest.mark.parametrize("resets", [None, 1, int((datetime.now(UTC) + timedelta(days=30)).timestamp())], ids=["none", "past", "too-far"])
def test_a_reset_that_is_missing_or_not_believable_is_six_hours(tmp_path, definition, resets):
    world = World(tmp_path, definition)
    world.start()
    tail = harness_tail(is_error=True, result="You've hit your limit", total_cost_usd=0) if resets is None else refused(resets)
    world.end(tail)
    (until,) = world.runner.models_backing_off(datetime.now(UTC)).values()
    assert abs(until - (datetime.now(UTC) + runner_module.MODEL_BACKOFF)) < timedelta(minutes=1)


def test_a_stage_without_a_fallback_closes_the_gate_as_before(tmp_path, definition):
    world = World(tmp_path, definition, fallback=None)
    world.start()
    world.end(refused())
    assert world.gate_closed() and world.runner.models_backing_off(datetime.now(UTC)) == {}


def test_ends_are_counted_per_model(tmp_path, definition):
    world = World(tmp_path, definition)
    believe = world.runner._usage_limit
    assert believe("A", OWN, FALLBACK) and not believe("A", OWN, FALLBACK)
    # The same item on the fallback is another limit.
    assert believe("A", FALLBACK, FALLBACK)
    assert all(believe(f"item{n}", OWN, FALLBACK) for n in range(runner_module.USAGE_LIMIT_DAILY_MAX - 1))
    assert not believe("item9", OWN, FALLBACK) and believe("item9", FALLBACK, FALLBACK)


@pytest.mark.parametrize("text", ["not json", "[1]", '{"sonnet": 5}', '{"sonnet": "soon"}'])
def test_a_backoff_file_that_can_t_be_read_is_none(tmp_path, definition, text):
    world = World(tmp_path, definition)
    world.state_dir.mkdir(parents=True)
    (world.state_dir / runner_module.MODEL_BACKOFF_FILE).write_text(text)
    assert world.start() is None


@pytest.mark.parametrize("model", ["--dangerously-skip-permissions", "opus", "claude-", "claude-opus 5"])
def test_a_fallback_model_is_a_model_id(model):
    table = {"cap_minutes": 30, "seats": [{"name": "lisbon", "type": "normal"}], "fallback_model": model}
    with pytest.raises(ConfigError, match="fallback_model"):
        _stage("assess", table)


@pytest.mark.parametrize(("stage", "model"), [("assess", "claude-sonnet-5-5"), ("review", "claude-opus-5-5")])
def test_assess_and_review_fall_back_to_another_model(stage, model):
    # Every assess run starts on Sonnet (#3842, Opus since #3454 until then), and every code
    # review on Opus (#3701).
    own = json.loads((FACTORY / "roles" / stage / "settings.json").read_text())["model"]
    fallback = tomllib.loads((FACTORY / "stages" / stage / "stage.toml").read_text())["fallback_model"]
    assert own == model and fallback != own


def test_a_recheck_model_is_no_longer_a_stage_key():
    # Removed with #3454: every assess run starts on the role's model, dated re-checks too.
    table = {"cap_minutes": 40, "seats": [{"name": "lisbon", "type": "normal"}], "recheck_model": "claude-opus-5-5"}
    with pytest.raises(ConfigError, match="unknown key"):
        _stage("assess", table)
