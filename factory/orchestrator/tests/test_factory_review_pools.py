"""A review in the first open usage pool (homelab#4814): which pool the dispatcher picks, what the
tick reads for it, and a run in an `agy` pool from its start to its close, with the comment the
runner posts for it. Against fakes for the board, the wrapper, the probes and GitHub."""

import asyncio
import dataclasses
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from helpers_factory import HOMELAB, NOW, STAGES, FakeSchemas, config
from test_factory_dispatcher import HASHES, item
from test_factory_runner import (
    REVIEW_CLOSE,
    REVIEW_ITEM,
    REVIEW_RUN,
    RUN_TOKEN,
    TIMEOUT,
    FakeDispatcher,
    FakeRunBoard,
    run_line,
)
from test_factory_shadow import EXITED, FakeSudo, agy_tail
from test_factory_tick import FakeQueue, FakeRunner, dispatch_lines, fake_mint

from factory.orchestrator import config as config_module
from factory.orchestrator import dispatcher, github, usage
from factory.orchestrator.__main__ import Starter, dispatch
from factory.orchestrator.config import Pool, Seat
from factory.orchestrator.dispatcher import Gates, decide, fields
from factory.orchestrator.runner import (
    MODEL_BACKOFF_FILE,
    POOL_BACKOFF,
    Run,
    SystemdRunner,
)
from factory.orchestrator.secret import Secret
from factory.orchestrator.shadow import READ_ONLY
from factory.orchestrator.tokens import GitHubToken
from factory.orchestrator.usage import Reading

FACTORY = Path(__file__).resolve().parents[2]
# agy-claude's model is made up: its name in agy is not known yet, and the config takes none.
POOLS = {"agy-claude": Pool(0.85, 0.85, "made-up-opus"), "agy-gemini": Pool(0.5, 0.85, "gemini-4-neon-high")}
ROUTED = {"pools": POOLS, "stage_pools": {"review": ("agy-claude", "agy-gemini", "claude")}}
REVIEW = item("review", "rvw00001", number=88)
OPEN = Reading(0.1, 0.2, None, NOW)
FULL = Reading(0.1, 0.9, None, NOW)
BOTH = {"agy-claude": OPEN, "agy-gemini": OPEN}


# --- the decision ---


def decided(queue=(REVIEW,), *, routed=ROUTED, running=(), **gates):
    return decide(list(queue), [], list(running), HASHES, Gates(**gates), config(**routed))


@pytest.mark.parametrize(
    ("readings", "backing_off", "pool"),
    [
        (BOTH, (), "agy-claude"),
        ({"agy-claude": FULL, "agy-gemini": OPEN}, (), "agy-gemini"),
        ({"agy-gemini": OPEN}, (), "agy-gemini"),
        (BOTH, ("agy-claude",), "agy-gemini"),
        (BOTH, ("agy-claude", "agy-gemini"), "claude"),
        ({"agy-claude": FULL, "agy-gemini": FULL}, (), "claude"),
        ({}, (), "claude"),
        # Each pool's own share: 0.6 of the 5-hour window is over the second's and not the first's.
        ({"agy-gemini": Reading(0.6, 0.1, None, NOW)}, (), "claude"),
        ({"agy-claude": Reading(0.6, 0.1, None, NOW)}, (), "agy-claude"),
        # A window that doesn't apply holds nothing.
        ({"agy-claude": Reading(None, 0.1, None, NOW)}, (), "agy-claude"),
        ({"agy-claude": Reading(None, 1.0, None, NOW)}, (), "claude"),
    ],
)
def test_a_review_goes_to_the_first_pool_under_its_shares(readings, backing_off, pool):
    decision = decided(pool_usage=readings, pools_backing_off=frozenset(backing_off))
    assert (decision.does, decision.pool, decision.harness) == ("start", pool, "claude" if pool == "claude" else "agy")
    line = fields(decision, dry_run=False)
    assert (line["pool"], line["harness"]) == (decision.pool, decision.harness)


CLAUDE_CLOSED = [
    ({"usage_backoff": True}, "usage-backoff"),
    ({"usage_unknown": True}, "usage-share"),
    ({"usage": Reading(0.9, 0.1, None, NOW)}, "usage-share"),
    ({"own_points": (60, 10)}, "own-share"),
    ({"unreadable": ("own-share",)}, "own-share"),
]


@pytest.mark.parametrize(("gates", "gate"), CLAUDE_CLOSED)
def test_what_closes_the_claude_pool_holds_no_review_in_another(gates, gate):
    assert (decided(pool_usage=BOTH, **gates).does, decided(pool_usage=BOTH, **gates).pool) == ("start", "agy-claude")
    # With no agy pool open today's gates hold it, and with none listed, whatever was read.
    assert decided(**gates).gate == gate and decided(routed={}, pool_usage=BOTH, **gates).gate == gate


@pytest.mark.parametrize(
    ("gates", "gate"),
    [
        ({"infra_window": True}, "infra-window"),
        ({"memory_available_mb": 100}, "memory"),
        ({"starts_last_hour": 12}, "start-limit"),
        ({"unreadable": ("memory",)}, "memory"),
    ],
)
def test_every_other_gate_holds_a_review_in_any_pool(gates, gate):
    assert decided(pool_usage=BOTH, **gates).gate == gate


def test_a_review_in_an_agy_pool_takes_a_seat_as_any_other():
    held = {"run": "r", "item": "held0001", "stage": "work", "seat": "oslo", "seat_type": "normal", "urgent": False}
    assert decided(running=[held], pool_usage=BOTH).gate == "seat"


def test_another_stage_s_run_is_in_the_claude_pool():
    decision = decided([item("assess", "ass00001")], pool_usage=BOTH)
    assert (decision.does, decision.pool, decision.harness) == ("start", "claude", "claude")
    assert decided([item("assess", "ass00001")], pool_usage=BOTH, usage_backoff=True).gate == "usage-backoff"


def test_the_pools_are_read_only_when_a_reading_could_change_the_decision():
    cfg = config(**ROUTED)

    def asked(queue=(REVIEW,), **gates):
        return dispatcher.pools_to_read(decided(queue, **gates), Gates(**gates), cfg)

    assert asked() == asked(usage_backoff=True) == ("agy-claude", "agy-gemini")
    assert asked(pool_usage={"agy-gemini": OPEN}) == ("agy-claude",)
    assert asked(pool_usage={"agy-claude": OPEN}) == ()
    assert asked(pool_usage={"agy-claude": FULL, "agy-gemini": FULL}) == ()
    assert asked(pools_backing_off=frozenset({"agy-claude", "agy-gemini"})) == ()
    # Held whatever the pools say, another stage's, and none at all.
    assert asked(infra_window=True) == asked([item("assess", "ass00001")]) == asked(()) == ()


def test_the_gates_read_the_agy_pools_only_while_a_stage_lists_one(tmp_path):
    usage.store(tmp_path / "usage-agy-gemini.json", OPEN)
    usage.back_off(tmp_path, "agy-claude", NOW + timedelta(hours=1), NOW)
    routed = dispatcher.read_gates(config(**ROUTED), tmp_path, tmp_path, NOW)
    assert routed.pool_usage == {"agy-gemini": OPEN} and routed.pools_backing_off == {"agy-claude"}
    off = dispatcher.read_gates(config(pools=POOLS), tmp_path, tmp_path, NOW)
    assert off.pool_usage == {} and off.pools_backing_off == frozenset()


# --- the tick ---


def ticked(tmp_path, queue, *, agy=None, claude=OPEN, gates=None, model_for=lambda item, pool: f"model-of-{pool}", routed=ROUTED):
    """One run-mode pass. Returns the runner, the token requests and how often each probe was asked."""
    asked, requests, runner = {"agy": 0, "claude": 0}, [], FakeRunner()

    def probe(pool, answer):
        def answered(now):
            asked[pool] += 1
            return answer

        return answered

    starter = Starter(
        runner, tmp_path / "state" / "starts.json", fake_mint(requests), usage_path=tmp_path / "state" / "usage.json",
        usage_probe=probe("claude", claude), agy_probe=probe("agy", {"agy-claude": None, "agy-gemini": None} | (agy or {})), model_for=model_for,
    )
    cfg = config(dispatcher_mode="run", **routed)
    assert asyncio.run(dispatch(cfg, queue, HASHES, gates or Gates(), reconciled=True, now=NOW, starter=starter)) == 0
    return runner, requests, asked


def test_a_review_in_an_agy_pool_starts_with_a_token_that_only_reads_and_no_claude_reading(tmp_path, capsys):
    queue = FakeQueue([REVIEW])
    runner, requests, asked = ticked(tmp_path, queue, agy=BOTH)
    (run,) = runner.runs
    assert (run.pool, run.usage, run.seat) == ("agy-claude", None, Seat("dublin", "normal"))
    assert requests == [{"repositories": ["homelab"], "permissions": READ_ONLY}]
    assert asked == {"agy": 1, "claude": 0} and len(queue.claims) == 1
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert "does=start item=rvw00001" in line and "pool=agy-claude harness=agy" in line and "model=model-of-agy-claude" in line
    # Kept for the next ticks.
    assert usage.fresh_pools(tmp_path / "state", NOW, timedelta(minutes=10)) == BOTH


def test_a_review_falls_back_to_claude_as_it_starts_today(tmp_path, capsys):
    runner, requests, asked = ticked(tmp_path, FakeQueue([REVIEW]), agy={"agy-claude": FULL})
    (run,) = runner.runs
    assert (run.pool, run.usage) == ("claude", OPEN) and asked == {"agy": 1, "claude": 1}
    assert requests[0]["permissions"]["pull_requests"] == "write"
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert "pool=claude harness=claude" in line and "model=model-of-claude" in line


def test_a_review_the_claude_windows_hold_starts_in_an_open_agy_pool(tmp_path):
    runner, _, asked = ticked(tmp_path, FakeQueue([REVIEW]), agy={"agy-gemini": OPEN}, gates=Gates(usage=Reading(0.9, 0.2, None, NOW)))
    assert [run.pool for run in runner.runs] == ["agy-gemini"] and asked == {"agy": 1, "claude": 0}


def test_with_every_pool_over_its_shares_the_claude_gate_holds_the_review(tmp_path, capsys):
    queue = FakeQueue([REVIEW])
    runner, _, asked = ticked(tmp_path, queue, agy={"agy-claude": FULL, "agy-gemini": FULL}, claude=Reading(0.9, 0.2, None, NOW))
    assert runner.runs == [] and queue.claims == [] and asked == {"agy": 1, "claude": 1}
    assert "gate=usage-share" in dispatch_lines(capsys.readouterr().out)[0]


def test_a_fresh_reading_is_used_again_and_the_pools_not_asked(tmp_path):
    runner, _, asked = ticked(tmp_path, FakeQueue([REVIEW]), gates=Gates(pool_usage={"agy-claude": FULL, "agy-gemini": OPEN}))
    assert [run.pool for run in runner.runs] == ["agy-gemini"] and asked == {"agy": 0, "claude": 0}


def test_a_pool_that_backed_off_since_the_gates_were_read_is_passed_over(tmp_path):
    # A run collected in this tick may have ended on the pool's limit.
    usage.back_off(tmp_path / "state", "agy-claude", NOW + timedelta(hours=1), NOW)
    runner, _, _ = ticked(tmp_path, FakeQueue([REVIEW]), agy=BOTH)
    assert [run.pool for run in runner.runs] == ["agy-gemini"]


@pytest.mark.parametrize(("queued", "routed"), [(item("assess", "ass00001"), ROUTED), (REVIEW, {}), (REVIEW, {"pools": POOLS})])
def test_the_agy_pools_are_not_asked_for_another_stage_nor_while_switched_off(tmp_path, queued, routed):
    runner, _, asked = ticked(tmp_path, FakeQueue([queued]), agy=BOTH, routed=routed)
    assert [run.pool for run in runner.runs] == ["claude"] and asked == {"agy": 0, "claude": 1}


def test_a_model_that_can_t_be_read_does_not_stop_the_start(tmp_path, capsys):
    def broken(item, pool):
        raise OSError("no role")

    runner, _, _ = ticked(tmp_path, FakeQueue([REVIEW]), agy=BOTH, model_for=broken)
    assert len(runner.runs) == 1 and "model=-" in dispatch_lines(capsys.readouterr().out)[0]


# --- the run ---

COMMENT = "**Review: block** at aaaaaaa. The change has no test.\n"
POSTED = 987654


class Poster:
    def __init__(self, fail=None):
        self.posts, self.fail = [], fail

    def __call__(self, repo, number, text):
        self.posts.append((repo, number, text))
        if self.fail is not None:
            raise self.fail
        return POSTED


def no_probe(now):
    pytest.fail("the Claude windows were read for a run in an agy pool")


def a_runner(tmp_path, *, sudo=None, state=EXITED, post=None, probe=no_probe, log=None):
    review = dataclasses.replace(STAGES["review"], grafana=True, gateway=True, fallback_model="claude-fable-5-2")
    return SystemdRunner(
        config(stages={**STAGES, "review": review}, **ROUTED),
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=FACTORY,
        open_board=lambda token: FakeRunBoard([] if log is None else log, REVIEW_ITEM),
        sudo=sudo or FakeSudo(),
        show=lambda run_id: state,
        sha="abc1234",
        result_schemas=FakeSchemas(),
        usage_probe=probe,
        post_comment=post,
    )


def a_review(pool="agy-gemini", reading=None):
    token = GitHubToken(Secret("ghs_readOnly0123456789"), "2026-11-26T13:00:00Z", (HOMELAB,), dict(READ_ONLY))
    return Run(REVIEW_ITEM, REVIEW_RUN, Secret(RUN_TOKEN), Seat("dublin", "normal"), token, 40, reading, gateway_token=Secret("gateway-s3cret"), pool=pool)


def reviewed(tmp_path, collected=None, comment=COMMENT, *, post=None, state=EXITED, tail=None, pool="agy-gemini", **kwargs):
    """A review's start and the tick that collects it."""
    files = {"harness.tail": agy_tail() if tail is None else tail} | ({"result.json": {"close": REVIEW_CLOSE | {"comment": 1}}} if collected is None else collected)
    sudo, log, queue = FakeSudo(files, {"comment.md": comment.encode()}), [], FakeDispatcher()
    runner = a_runner(tmp_path, sudo=sudo, state=state, post=post, log=log, **kwargs)
    asyncio.run(runner.start(a_review(pool)))
    assert asyncio.run(runner.finish(queue)) == 0 and runner.records() == []
    return runner, log[1:], queue


def test_an_agy_review_starts_on_agy_with_its_pool_s_model_and_none_of_the_stage_s_servers(tmp_path):
    sudo = FakeSudo()
    runner = a_runner(tmp_path, sudo=sudo)
    asyncio.run(runner.start(a_review()))
    kit = sudo.kit()
    manifest, agent = json.loads(kit["manifest.json"]), json.loads(kit["agent.json"])
    assert (manifest["pool"], manifest["harness"], manifest["model"]) == ("agy-gemini", "agy", "gemini-4-neon-high")
    assert not (manifest["grafana"] or manifest["gateway"] or manifest["kubectl"] or manifest["session_id"]) and "mcp.json" not in kit
    assert agent["harness"] == "agy" and agent["argv"][:5] == ["agy", "--output-format", "stream-json", "--model", "gemini-4-neon-high"]
    assert "role/agy-settings.json" in kit and "gateway-s3cret" not in str(kit)
    # It is a real run, told that its comment is posted for it.
    assert "shadow" not in manifest and "shadow" not in agent["argv"][-1] and "do not post the comment" in agent["argv"][-1]
    (args,) = [args for args, _ in sudo.calls]
    assert args == ["start", REVIEW_RUN, "40", "yes"]
    (record,) = runner.records()
    assert (record["pool"], record["item"]) == ("agy-gemini", REVIEW_ITEM) and "usage_start" not in record


def test_the_role_s_agy_settings_let_no_run_post_a_comment():
    # The prompt says so too; this is what holds it, with the token that only reads.
    settings = json.loads((FACTORY / "roles" / "review" / "agy-settings.json").read_text())
    assert "command(gh pr comment)" in settings["permissions"]["deny"]
    assert set(READ_ONLY.values()) == {"read"}


def test_an_agy_review_s_comment_is_posted_and_its_verdict_closes_the_item(tmp_path, capsys):
    post = Poster()
    _, log, queue = reviewed(tmp_path, post=post)
    assert post.posts == [(HOMELAB, 88, COMMENT.strip())]
    # The close is the run's own, with the ID GitHub gave in place of the run's 1.
    assert log == [("close_my_item", REVIEW_CLOSE | {"comment": POSTED})] and queue.releases == []
    line = run_line(capsys.readouterr().out)
    assert (line["outcome"], line["pool"], line["harness_name"], line["model"]) == ("closed", "agy-gemini", "agy", "gemini-4-neon-high")
    # agy names the session; nothing of the Claude windows is read or counted.
    assert line["session"] == "c1" and not {"w5_start", "w5_end", "own_w5", "grafana"} & set(line)
    assert not (tmp_path / "state" / usage.OWN_FILE).exists()


@pytest.mark.parametrize(
    ("comment", "post", "outcome"),
    [
        ("", Poster(), "comment-refused"),
        ("  \n", Poster(), "comment-refused"),
        ("It names someone" + "@" + "mail.invalid.", Poster(), "comment-refused"),
        ("x" * 70_000, Poster(), "comment-refused"),
        (COMMENT, Poster(github.GitHubError("HTTP 502")), "comment-failed"),
        (COMMENT, Poster(subprocess.TimeoutExpired(["gh", COMMENT], 40)), "comment-failed"),
        (COMMENT, None, "comment-failed"),
    ],
    ids=["none", "blank", "an-address", "too-long", "github-refused", "timed-out", "no-call"],
)
def test_a_verdict_without_its_comment_is_not_submitted(tmp_path, capsys, comment, post, outcome):
    _, log, queue = reviewed(tmp_path, comment=comment, post=post)
    out = capsys.readouterr().out
    assert log == [] and queue.releases == [("rvw00001", "result-refused")]
    assert run_line(out)["outcome"] == outcome
    # Nothing of the comment is in the journal.
    assert "mail.invalid" not in out and "has no test" not in out
    if outcome == "comment-refused":
        assert post.posts == []


def test_a_result_that_does_not_check_posts_no_comment(tmp_path, capsys):
    post = Poster()
    _, log, queue = reviewed(tmp_path, {"result.json": {"close": {"verdict": "pass"}}}, post=post)
    assert run_line(capsys.readouterr().out)["outcome"] == "invalid" and post.posts == [] and log == []
    assert queue.releases == [("rvw00001", "result-refused")]


def test_a_run_that_is_handled_again_posts_no_second_comment(tmp_path):
    post = Poster()
    runner = a_runner(tmp_path, sudo=FakeSudo(out={"comment.md": COMMENT.encode()}), post=post)
    asyncio.run(runner.start(a_review()))
    (record,) = runner.records()
    assert asyncio.run(runner._comment(record)) == (POSTED, "")
    (again,) = runner.records()
    assert asyncio.run(runner._comment(again)) == (POSTED, "") and len(post.posts) == 1


def test_an_agy_review_that_hits_its_cap_expires_as_any_other(tmp_path, capsys):
    post = Poster()
    _, log, queue = reviewed(tmp_path, post=post, state=TIMEOUT)
    assert run_line(capsys.readouterr().out)["outcome"] == "cap" and (log, queue.releases, post.posts) == ([], [], [])


def limited(tmp_path, error):
    return reviewed(tmp_path, {}, tail=agy_tail("ERROR", error))


def test_a_usage_limit_backs_off_its_pool_alone_until_it_resets(tmp_path, capsys):
    before = datetime.now(UTC)
    _, log, queue = limited(tmp_path, "Individual quota reached. Resets in 2h0m0s.")
    line = run_line(capsys.readouterr().out)
    assert (line["outcome"], line["pool"]) == ("usage-limit", "agy-gemini") and log == [] and queue.releases == [("rvw00001", "usage-limit")]
    now, state = datetime.now(UTC), tmp_path / "state"
    gates = dispatcher.read_gates(config(**ROUTED), state, tmp_path / "runtime", now)
    assert gates.pools_backing_off == {"agy-gemini"} and not gates.usage_backoff
    until = usage.backing_off(state, now)["agy-gemini"]
    assert before + timedelta(hours=2, seconds=-1) <= until <= now + timedelta(hours=2)
    assert not (state / dispatcher.USAGE_LIMIT_FLAG).exists() and not (state / MODEL_BACKOFF_FILE).exists()
    # The next review goes to the next pool.
    later = dataclasses.replace(gates, pool_usage={"agy-claude": FULL, "agy-gemini": OPEN}, memory_available_mb=None)
    assert decide([REVIEW], [], [], HASHES, later, config(**ROUTED)).pool == "claude"


def test_a_limit_that_names_no_reset_waits_for_the_bucket_s_own(tmp_path):
    resets = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0)
    state = tmp_path / "state"
    usage.store(state / "usage-agy-gemini.json", Reading(None, 0.99, None, datetime.now(UTC), resets))
    limited(tmp_path, "Individual quota reached.")
    assert usage.backing_off(state, datetime.now(UTC)) == {"agy-gemini": resets}


def test_a_limit_with_no_reset_known_waits_five_hours(tmp_path):
    before = datetime.now(UTC)
    limited(tmp_path, "Individual quota reached.")
    until = usage.backing_off(tmp_path / "state", before)["agy-gemini"]
    assert before + POOL_BACKOFF - timedelta(seconds=1) <= until <= datetime.now(UTC) + POOL_BACKOFF


def test_an_item_s_second_limit_in_a_day_counts_and_still_backs_its_pool_off(tmp_path, capsys):
    limited(tmp_path, "Individual quota reached. Resets in 1h.")
    capsys.readouterr()
    _, _, queue = limited(tmp_path, "Individual quota reached. Resets in 3h.")
    assert run_line(capsys.readouterr().out)["outcome"] == "usage-limit-repeat" and queue.releases == [("rvw00001", "usage-limit-repeat")]
    now = datetime.now(UTC)
    assert usage.backing_off(tmp_path / "state", now)["agy-gemini"] > now + timedelta(hours=2)


def test_a_review_in_the_claude_pool_is_counted_in_the_factory_s_ledger(tmp_path, capsys):
    end = datetime.now(UTC)
    resets = end + timedelta(hours=2), end + timedelta(days=2)
    start, after = Reading(0.10, 0.20, resets[0], end, resets[1]), Reading(0.14, 0.21, resets[0], end, resets[1])
    sudo, log = FakeSudo({"result.json": {"close": REVIEW_CLOSE}, "harness.tail": b""}), []
    runner = a_runner(tmp_path, sudo=sudo, probe=lambda now: after, log=log)
    asyncio.run(runner.start(a_review("claude", start)))
    manifest = json.loads(sudo.kit()["manifest.json"])
    assert (manifest["pool"], manifest["harness"], manifest["grafana"]) == ("claude", "claude", True)
    assert asyncio.run(runner.finish(FakeDispatcher())) == 0
    # Its comment is its own, as it always was.
    assert log[1:] == [("close_my_item", REVIEW_CLOSE)] and "out" not in [args[0] for args, _ in sudo.calls if args[-1] == "comment.md"]
    assert run_line(capsys.readouterr().out)["pool"] == "claude"
    assert usage.load_own(tmp_path / "state" / usage.OWN_FILE).at(end) == (4, 1)


def test_the_model_a_start_would_have_is_the_pool_s_or_the_role_s(tmp_path):
    runner = a_runner(tmp_path)
    role = json.loads((FACTORY / "roles" / "review" / "settings.json").read_text())
    assert runner.model_for(REVIEW_ITEM, "agy-claude") == "made-up-opus"
    assert runner.model_for(REVIEW_ITEM, "claude") == role["model"]


def test_a_comment_is_posted_as_it_is_written():
    seen = []

    def gh(args, out='{"id": 42}', code=0):
        seen.append(args)
        return subprocess.CompletedProcess(args, code, out, "gh: HTTP 403" if code else "")

    # `-f` takes an @ as text, where `-F` would read a file of core's.
    assert github.post_comment(HOMELAB, 88, "@/etc/hostname", gh) == 42
    assert seen == [["api", "-X", "POST", f"repos/{HOMELAB}/issues/88/comments", "-f", "body=@/etc/hostname"]]
    with pytest.raises(github.GitHubError, match="403"):
        github.post_comment(HOMELAB, 88, "x", lambda args: gh(args, code=1))
    for out in ("", "[]", "{}", '{"id": "42"}'):
        with pytest.raises(github.GitHubError, match="no ID"):
            github.post_comment(HOMELAB, 88, "x", lambda args, out=out: gh(args, out))


def test_trunk_still_lists_no_agy_pool():
    assert not dispatcher.lists_agy(config_module.load(FACTORY / "factory.toml"))
