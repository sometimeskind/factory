"""The replay of the assess stage's golden set (homelab#3107). The harness is a stand-in
program: no test runs a model. Its `gh`, clones, kit and issue script are the replay's own."""

import argparse
import copy
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from helpers_factory import NOW

from factory.orchestrator import golden, replay, replay_gh

SCHEMA = json.loads(replay.SCHEMA.read_text())
CASES = {case.name: case for case in golden.load_all(NOW)}
HOMELAB = golden.ISSUE_REPO
MODEL = "claude-test-1"


def without_facts(schema):
    """The schema as the board had it before a wait could name facts (homelab's role, step 8)."""
    out = copy.deepcopy(schema)
    del out["close"]["$defs"]["Wait"]["properties"]["on"]
    return out


# A run that does what the case's label says, through the kit's own issue script.
HARNESS = '''#!{python}
import json, os, subprocess, sys
from pathlib import Path
ANSWERS = json.loads(Path({answers!r}).read_text())
item = json.loads(Path("kit/item.json").read_text())
number = str((item["fields"].get("issue") or {{}}).get("number", "bug"))
answer = ANSWERS[number]
Path("comment.md").write_text("Made up.")
Path("revised.txt").write_text("Made up.")
Path("title.txt").write_text("A chunk")
Path("issue.md").write_text("Chunk of #" + number + ".")
FILES = {{"revise": ["revise", "--file", "revised.txt"], "close": ["close", "--file", "comment.md"],
         "close-not-planned": ["close", "--not-planned", "--file", "comment.md"], "comment": ["comment", "--file", "comment.md"],
         "file-parent": ["file", "--parent", number, "--title-file", "title.txt", "--file", "issue.md"]}}
for write in answer["writes"]:
    done = subprocess.run(["python3", "kit/role/issue.py", *FILES[write]], capture_output=True, text=True)
    assert done.returncode == 0, (write, done.stderr)
    if write.startswith("close"):
        answer["result"]["close"]["comment"] = int(done.stdout.split()[1])
if answer["result"] is not None:
    Path("result.json").write_text(json.dumps(answer["result"]))
Path({seen!r}).open("a").write(json.dumps({{"argv": sys.argv, "env": dict(os.environ), "cwd": os.getcwd(), "number": number}}) + "\\n")
print(json.dumps(answer.get("end") or {{"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.25,
      "usage": {{"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 40}}}}))
'''


def right(case):
    """A result that is what the label asks for."""
    want = case.expected
    done = want.outcome == "close" and "close-not-planned" not in want.writes
    row = {"item": "1", "state": "met" if done else "cannot-judge" if want.outcome == "wait" else "unmet", "evidence": "made up"}
    if want.outcome == "work":
        row["kind"] = "ci"
    close = {"outcome": want.outcome, "summary": "Made up.", "done_when": [row]}
    close["rubric"] = [{"check": c, "outcome": "not-applicable"} for c in ("verifiable", "one-behaviour", "prs-alone", "located")]
    result = {"close": close}
    if want.outcome == "work":
        result["work"] = {"repo": HOMELAB, "files": list(want.files), "pull_requests": 1}
    if "close-not-planned" in want.writes:
        close["not_planned"] = next(e["id"] for e in case.issue_items["items"] if e["kind"] == "decision")
    if want.plan:
        close["plan"] = {"why": want.plan, "repos": [HOMELAB], "note": "Made up."}
    if want.wait_between:
        close["wait"] = {"not_before": (want.wait_between[0] + timedelta(hours=1)).isoformat(), "note": "Made up."}
        if want.wait_on:
            close["wait"]["on"] = [{"fact": fact, "repo": HOMELAB, "number": 9000} | ({"chunk": 1} if fact == "chunk-closed" else {}) for fact in want.wait_on]
    ticket = {"repo": HOMELAB, "number": 9000}
    made = {
        "decision": {"kind": "decision", "ticket": ticket, "summary": "Made up.", "options": list(want.options or ("This", "That"))},
        "session": {"kind": "session", "ticket": ticket, "summary": "Made up.", "prompt": "Made up."},
    }
    if want.items:
        result["create"] = [{"item": made[kind], "as": "items"} for kind in want.items]
    return {"writes": list(want.writes), "result": result}


@pytest.fixture
def harness(tmp_path):
    def make(answers):
        (tmp_path / "answers.json").write_text(json.dumps(answers))
        path = tmp_path / "claude"
        path.write_text(HARNESS.format(python=sys.executable, answers=str(tmp_path / "answers.json"), seen=str(tmp_path / "seen")))
        path.chmod(0o755)
        return str(path)

    return make


def number(case):
    return str((case.item["fields"].get("issue") or {}).get("number", "bug"))


def variants(*efforts):
    return [replay.Variant(MODEL, effort) for effort in efforts]


def run(tmp_path, harness, names, answers, *, efforts=("high",), repeats=1, jobs=1, cost=100.0, schema=None, cap=1):
    # The label's times are the replay's now, not the module's.
    made = replay.Replay(
        out=tmp_path / "out", schema=schema or SCHEMA, token="made-up", cap_minutes=cap, max_cost_usd=cost, binary=harness(answers)
    )
    return made, made.all([golden.ROOT / name for name in names], variants(*efforts), repeats, jobs)


@pytest.fixture(scope="module")
def fresh():
    from datetime import UTC, datetime

    return {case.name: case for case in golden.load_all(datetime.now(UTC))}


def test_a_right_run_of_every_case_scores_whole(tmp_path, harness, fresh):
    """Each label can be reached: through the role's own script, with a result the board takes."""
    made, done = run(tmp_path, harness, list(fresh), {number(c): right(c) for c in fresh.values()}, jobs=4)
    assert [(r["case"], r["checks"], r["problems"]) for r in made.runs if not r["whole"]] == []
    [variant] = done["variants"]
    assert (variant["all"]["runs"], variant["all"]["right"], variant["all"]["whole"], variant["all"]["lost"]) == (25, 1.0, 1.0, 0)
    assert (variant["tuned"]["runs"], variant["held_out"]["runs"]) == (19, 6)
    assert variant["all"]["cost_usd"] == 6.25 and variant["all"]["tokens_out"] == 500
    assert variant["right_by_outcome"] == dict.fromkeys(golden.OUTCOMES, 1.0)
    assert done["stopped"] is None and variant["all"]["gaps"] == 0


def test_a_run_sees_neither_its_label_nor_the_user_s_environment(tmp_path, harness, monkeypatch, fresh):
    monkeypatch.setenv("GH_TOKEN", "the-user-s")
    monkeypatch.setenv("KUBECONFIG", "/the/user/s")
    case = fresh["work-claimed-done"]
    peek = {number(case): right(case)}
    run(tmp_path, harness, [case.name], peek)
    [seen] = [json.loads(line) for line in (tmp_path / "seen").read_text().splitlines()]
    assert not {"GH_TOKEN", "KUBECONFIG"} & set(seen["env"])
    assert seen["env"]["HOME"] != os.environ.get("HOME") and seen["env"][replay.TOKEN] == "made-up"
    told = json.dumps([seen["argv"], seen["cwd"], {k: v for k, v in seen["env"].items() if k != "PATH"}])
    assert case.name not in told and "golden" not in told and "replay" not in told.lower().replace("/replay", "")


def test_the_run_s_directory_holds_no_label(tmp_path, fresh):
    case = fresh["work-claimed-done"]
    own = tmp_path / "factory"
    replay.own_clone(own)
    argv = replay.lay_out(tmp_path / "root", case, variants("low")[0], SCHEMA, own, 40, NOW)
    run_dir = tmp_path / "root" / "run"
    assert not (run_dir / "repos/factory/factory/golden").exists()
    assert not (run_dir / "repos/factory/factory/orchestrator/tests").exists()
    assert (run_dir / "repos/factory/factory/factory.toml").is_file()
    for path in (tmp_path / "root").rglob("*"):
        if path.is_file() and ".git" not in path.parts:
            text = path.read_text(errors="replace")
            assert case.why not in text and case.name not in text, path
    settings = json.loads((run_dir / "kit/role/settings.json").read_text())
    assert (settings["model"], settings["effortLevel"]) == (MODEL, "low")
    assert settings["permissions"] == json.loads((replay.ROLE / "settings.json").read_text())["permissions"]
    assert argv[-1].endswith(replay.NO_CLUSTER) and "--strict-mcp-config" in argv and "--mcp-config" not in argv
    read = subprocess.run(
        [sys.executable, "kit/check/git_read.py", "homelab", "show", "origin/trunk:kubernetes/beacon/deployment.yaml"], cwd=run_dir, capture_output=True, text=True, check=True
    )
    assert "replicas: 1" in read.stdout


@pytest.mark.parametrize(
    ("name", "change", "missed"),
    [
        ("work-new-alert", lambda r: r["result"]["close"].update(outcome="none"), {"outcome"}),
        ("work-new-alert", lambda r: r["result"]["work"].update(files=["README.md"]), {"files"}),
        ("operator-two-designs", lambda r: r.update(writes=[]), {"writes"}),
        ("operator-duplicate", lambda r: r["result"]["create"][0]["item"].update(options=["Yes", "No"]), {"options"}),
        ("operator-duplicate", lambda r: r["result"]["create"].append(copy.deepcopy(r["result"]["create"][0])), {"items"}),
        ("plan-size", lambda r: r["result"]["close"]["plan"].update(why="repositories"), {"plan"}),
        ("wait-soak", lambda r: r["result"]["close"]["wait"].update(not_before="2099-01-01T00:00:00+00:00"), {"wait_between"}),
        ("wait-chunk", lambda r: r["result"]["close"]["wait"].pop("on"), {"wait_on"}),
        ("none-files-two-chunks", lambda r: r.update(writes=["file-parent"]), {"writes"}),
    ],
)
def test_each_thing_a_label_names_is_scored(tmp_path, harness, fresh, name, change, missed):
    answer = right(fresh[name])
    change(answer)
    made, done = run(tmp_path, harness, [name], {number(fresh[name]): answer})
    [one] = made.runs
    assert {check for check, held in one["checks"].items() if not held} - {"valid"} >= missed
    assert not one["whole"]
    assert one["right"] is ("outcome" not in missed and one["checks"]["valid"])
    assert set(done["variants"][0]["all"]["missed"]) >= missed


def test_a_run_with_no_result_is_wrong_and_one_the_harness_lost_is_not_scored(tmp_path, harness, fresh):
    one, two = fresh["work-new-alert"], fresh["none-parked"]
    failed = {"type": "result", "subtype": "error", "is_error": True, "result": "API Error", "total_cost_usd": 0.1}
    made, done = run(
        tmp_path, harness, [one.name, two.name], {number(one): {"writes": [], "result": None}, number(two): right(two) | {"end": failed}}
    )
    silent, lost = made.runs
    assert silent["checks"]["valid"] is False and silent["right"] is False and silent["problems"] == ["no result.json"]
    assert lost["checks"] is None and lost["ended"] == "error:error"
    total = done["variants"][0]["all"]
    assert (total["runs"], total["lost"], total["right"], total["cost_usd"]) == (2, 1, 0.0, 0.35)


def test_a_run_past_the_cap_is_killed_and_wrong(tmp_path, fresh):
    slow = tmp_path / "claude"
    slow.write_text("#!/bin/sh\nsleep 60 &\necho $! > " + str(tmp_path / "left") + "\nwait\n")
    slow.chmod(0o755)
    made = replay.Replay(out=tmp_path / "out", schema=SCHEMA, token="x", cap_minutes=0.02, max_cost_usd=1, binary=str(slow))
    made.all([golden.ROOT / "none-parked"], variants("high"), 1, 1)
    [one] = made.runs
    assert (one["ended"], one["right"], one["checks"]["valid"]) == ("time-cap", False, False)
    left = Path(f"/proc/{(tmp_path / 'left').read_text().strip()}/stat")
    assert not left.exists() or left.read_text().rsplit(")", 1)[1].split()[0] == "Z"


def test_no_run_starts_past_the_cost_and_variants_take_turns(tmp_path, harness, fresh):
    names = ["none-parked", "work-new-alert"]
    made, done = run(tmp_path, harness, names, {number(fresh[n]): right(fresh[n]) for n in names}, efforts=("low", "high"), repeats=2, cost=0.6)
    # $0.25 a run: the fourth would start at $0.75.
    assert [(r["case"], r["variant"].split("/")[1]) for r in made.runs] == [("none-parked", "low"), ("none-parked", "high"), ("work-new-alert", "low")]
    assert "of at most $0.60" in done["stopped"] and done["set"]["planned"] == 8


def test_a_run_of_unknown_cost_counts_as_the_dearest_known_one():
    assert replay.spent([]) == 0
    assert replay.spent([{"cost_usd": None}]) is None
    assert replay.spent([{"cost_usd": 0.2}, {"cost_usd": None}, {"cost_usd": 0.5}, {"cost_usd": None}]) == pytest.approx(1.7)


def test_a_first_run_of_unknown_cost_ends_the_replay_and_lowers_no_average(tmp_path, harness, fresh):
    names = ["none-parked", "work-new-alert"]
    silent = {"type": "result", "subtype": "success", "is_error": False}
    answers = {number(fresh[n]): right(fresh[n]) for n in names}
    answers[number(fresh["none-parked"])]["end"] = silent
    made, done = run(tmp_path, harness, names, answers)
    assert [r["cost_usd"] for r in made.runs] == [None] and "can't be kept" in done["stopped"]
    total = replay.summed([*made.runs, made.runs[0] | {"cost_usd": 0.25}])
    assert (total["cost_usd"], total["cost_usd_per_run"], total["unpriced"]) == (0.25, 0.25, 1)
    assert "| Runs of unknown cost | 1 |" in replay.table(done)


@pytest.mark.parametrize("said", ["You've hit your limit", "OAuth token has expired: authentication failed"])
def test_a_limit_or_a_refused_login_ends_the_replay(tmp_path, harness, fresh, said):
    end = {"type": "result", "is_error": True, "result": said}
    answers = {number(fresh[n]): right(fresh[n]) | {"end": end} for n in ("none-parked", "work-new-alert")}
    made, done = run(tmp_path, harness, ["none-parked", "work-new-alert"], answers)
    assert len(made.runs) == 1 and made.runs[0]["checks"] is None and done["stopped"].startswith("a run ended on")


def test_an_older_schema_leaves_the_facts_out_of_the_score(tmp_path, harness, fresh):
    case = fresh["wait-chunk"]
    answer = right(case)
    del answer["result"]["close"]["wait"]["on"]
    made, done = run(tmp_path, harness, [case.name], {number(case): answer}, schema=without_facts(SCHEMA))
    assert made.runs[0]["whole"] and "wait_on" not in made.runs[0]["checks"] and done["set"]["waits_on_facts"] is False


def test_a_machine_whose_login_shell_finds_its_own_gh_is_refused(tmp_path):
    (tmp_path / "bin").mkdir()
    with pytest.raises(replay.ReplayError, match="not the replay's"):
        replay.stand_ins_first(tmp_path, {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)})


def test_a_variant_is_the_role_with_what_it_names():
    own = json.loads((replay.ROLE / "settings.json").read_text())
    assert (replay.variant().model, replay.variant().effort) == (own["model"], own["effortLevel"])
    assert replay.variant("effort=low").effort == "low"
    for wrong in ("model=gemini-4", "effort=lots", "temperature=1", "role=/nowhere"):
        with pytest.raises(replay.ReplayError):
            replay.variant(wrong)


def test_the_command_reports_side_by_side(tmp_path, harness, monkeypatch, fresh):
    case = fresh["none-parked"]
    args = argparse.Namespace(variant=["effort=low", "effort=high"], case=[case.name], repeats=1, jobs=1, max_cost_usd=5.0, schema=None)
    said = []
    monkeypatch.delenv(replay.TOKEN, raising=False)
    with pytest.raises(replay.ReplayError, match="not set"):
        replay.main(args, cap_minutes=1, out=tmp_path / "out")
    monkeypatch.setenv(replay.TOKEN, "made-up")
    assert replay.main(args, cap_minutes=1, out=tmp_path / "out", binary=harness({number(case): right(case)}), say=said.append) == 0
    assert "| Outcome right | 100% | 100% |" in said[0] and "| Cost a run | $0.25 | $0.25 |" in said[0]
    assert len(json.loads((tmp_path / "out" / "report.json").read_text())["variants"]) == 2
    with pytest.raises(replay.ReplayError, match="no case"):
        replay.main(argparse.Namespace(**vars(args) | {"case": ["nothing"]}), cap_minutes=1, out=tmp_path / "out2")


# --- gh ---


@pytest.fixture
def gh(tmp_path, capsys):
    def make(name):
        (tmp_path / "state.json").write_text(json.dumps(replay.state(CASES[name], {HOMELAB: "a" * 40})))
        (tmp_path / "calls.jsonl").touch()

        def call(*argv):
            status = replay_gh.main(list(argv), tmp_path)
            out = capsys.readouterr()
            return status, out.out.rstrip("\n"), out.err

        call.log = lambda: [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
        return call

    return make


def test_gh_reads_what_the_role_asks_for(gh):
    call = gh("none-files-two-chunks")
    status, out, _ = call("issue", "view", "9421", "--repo", HOMELAB)
    assert status == 0 and out.startswith("title:\tsparrow: read settings from one file\nstate:\tOPEN\n") and "\n--\n" in out
    _, out, _ = call("issue", "view", "9421", "--repo", HOMELAB, "--json", "subIssues", "--jq", ".subIssues.nodes[].number")
    assert out == "9422"
    _, out, _ = call("issue", "list", "--repo", HOMELAB, "--state", "all", "--search", '"of #9421" in:body', "--json", "number,state")
    assert json.loads(out) == [{"number": 9422, "state": "CLOSED"}]
    assert call("issue", "list", "-R", HOMELAB)[1].split("\t")[0] == "9421"
    call = gh("work-claimed-done")
    assert "say" not in call("issue", "view", "9231", "--repo", HOMELAB, "--comments")[1] and "Please close it" in call("issue", "view", "9231", "--repo", HOMELAB, "--comments")[1]
    _, out, _ = call("pr", "list", "--repo", HOMELAB, "--state", "all", "--search", "9231 in:body", "--json", "number,mergeCommit")
    assert json.loads(out) == [{"number": 9232, "mergeCommit": {"oid": "a" * 40}}]
    assert call("pr", "list", "--repo", HOMELAB, "--search", "9231 in:body")[1] == ""
    assert "+It runs two replicas" in call("pr", "diff", "9232", "--repo", HOMELAB)[1]
    assert call("pr", "diff", "9232", "--repo", HOMELAB, "--name-only")[1] == "docs/beacon/README.md"
    assert call("run", "list", "--repo", HOMELAB, "--json", "status")[1] == "[]"
    assert not any(entry["gap"] or entry["did"] for entry in call.log())


def test_gh_fails_as_gh_does_and_says_what_it_lacks(gh):
    call = gh("work-claimed-done")
    status, out, err = call("issue", "view", "4", "--repo", HOMELAB)
    assert (status, out) == (1, "") and "Could not resolve" in err
    for asked in (("api", "user"), ("issue", "view", "9231", "--repo", HOMELAB, "--web"), ("issue", "view", "9231", "--repo", HOMELAB, "--json", "reactionGroups"),
                  ("pr", "list", "--repo", HOMELAB, "--state", "all", "--search", "9231 OR beacon")):
        assert call(*asked)[0] == 1
    assert [entry["gap"] for entry in call.log()] == [False, True, True, True, True]


def test_a_write_is_there_at_the_next_read(gh, tmp_path):
    call = gh("work-new-alert")
    assert call("issue", "edit", "9201", "--repo", HOMELAB, "--add-label", "P3")[0] == 0
    (tmp_path / "c.md").write_text("Done.")
    assert call("issue", "comment", "9201", "--repo", HOMELAB, "--body-file", str(tmp_path / "c.md"))[1].endswith("#issuecomment-5900001")
    call("issue", "close", "9201", "--repo", HOMELAB, "--reason", "not planned")
    _, out, _ = call("issue", "view", "9201", "--repo", HOMELAB, "--json", "state,stateReason,labels")
    assert json.loads(out) == {"state": "CLOSED", "stateReason": "NOT_PLANNED", "labels": [{"name": "P3"}]}
    assert replay.writes(call.log()) == ["close-not-planned"]
