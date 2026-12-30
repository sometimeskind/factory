"""The assess stage's golden set (homelab#3107): every case loads, its label is one the board
would take, and the loader refuses a case that is wrong."""

import json
import re
import shutil
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest
from helpers_factory import NOW

from factory.orchestrator import egress, golden
from factory.orchestrator.reconciler import has_order_list

CASES = golden.load_all(NOW)
SCHEMA = json.loads((Path(__file__).parent / "results" / "assess.json").read_text())


def test_each_outcome_has_four_cases_and_wait_five_one_of_them_held_out():
    assert Counter(case.expected.outcome for case in CASES) == dict.fromkeys(golden.OUTCOMES, 4) | {"wait": 5}
    assert Counter(case.expected.outcome for case in CASES if case.held_out) == dict.fromkeys(golden.OUTCOMES, 1)


def test_the_labels_words_are_the_board_s():
    defs = SCHEMA["close"]["$defs"]
    assert set(golden.OUTCOMES) == set(defs["AssessOutcome"]["enum"])
    assert set(golden.ITEM_KINDS) == set(SCHEMA["creates"])


def test_the_writes_are_the_issue_script_s():
    settings = json.loads((golden.ROOT.parents[1] / "roles" / "assess" / "settings.json").read_text())
    calls = [rule.removeprefix("Bash(python3 kit/role/issue.py ") for rule in settings["permissions"]["allow"] if "issue.py" in rule]
    names = {call.split()[0] + ("-not-planned" if "--not-planned" in call else "-parent" if "--parent" in call else "") for call in calls}
    assert set(golden.WRITES) == names - {"severity"}


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_a_case_is_whole_and_holds_nothing_personal(case):
    assert case.name.startswith(f"{case.expected.outcome}-")
    directory = golden.ROOT / case.name
    for path in directory.rglob("*"):
        if path.is_file():
            text = path.read_text()
            assert egress.shapes(text) == [], path
            assert path.name == golden.CASE_FILE or "{{" not in text, path
    # Every made-up issue or pull request a text names is in the case.
    known = {entry["number"] for entry in case.issues + case.prs}
    texts = [entry["body"] for entry in case.issues + case.prs] + [json.dumps(case.issue_items)]
    assert {int(n) for text in texts for n in re.findall(r"#(9[0-9]{3})\b", text)} <= known
    # What a run could read never says which case it is.
    assert case.name not in json.dumps([case.item, case.issue_items, case.issues, case.prs])


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_nothing_in_a_case_happens_after_the_replay_starts(case):
    entries = [*case.issues, *case.prs, *case.issue_items["items"]]
    entries += [comment for entry in entries for comment in entry.get("comments", [])]
    for entry in entries:
        created = golden._moment(entry["created_at"], "created_at")
        ended = [golden._moment(entry[key], key) for key in ("closed_at", "merged_at") if entry.get(key)]
        assert all(created <= moment <= NOW for moment in [created, *ended]), entry


def test_a_parent_s_chunk_that_waits_outside_it_is_a_wait_with_a_sub_issue_open():
    """homelab#4736: the case is worth its label only while the parent has an open sub-issue
    and the issue the chunk waits for is open and none of the parent's."""
    case = golden.load(golden.ROOT / "wait-parent-outside-issue", NOW)
    assert (case.expected.outcome, case.expected.wait_on) == ("wait", ("issue-closed",))
    about = case.item["fields"]["issue"]["number"]
    by_number = {issue["number"]: issue for issue in case.issues}
    assert has_order_list(by_number[about]["body"]) and "(after #9444" in by_number[about]["body"]
    assert [n for n, issue in by_number.items() if issue.get("parent") == about and issue["state"] == "open"] == [9443]
    assert by_number[9444]["state"] == "open" and "parent" not in by_number[9444]


def test_a_merged_file_is_as_its_diff_left_it():
    """A clone that lacks what a merged diff added would make the case contradict itself."""
    for case in CASES:
        for pr in case.prs:
            if pr["state"] != "merged" or "diff" not in pr:
                continue
            [name] = pr["files"]
            text = (case.repos / pr["repo"].split("/")[1] / name).read_text()
            added = [line[1:] for line in pr["diff"].splitlines() if line.startswith("+") and not line.startswith("+++")]
            assert all(line in text for line in added), (case.name, name)


def test_times_move_with_the_replay():
    then = golden.load(golden.ROOT / "wait-soak", NOW).expected.wait_between
    later = golden.load(golden.ROOT / "wait-soak", NOW + timedelta(days=30)).expected.wait_between
    assert later == tuple(moment + timedelta(days=30) for moment in then)
    assert golden.at("{{-2d}} {{+3h}} {{-1d|date}}", NOW) == "2026-11-22T12:00:00Z 2026-11-24T15:00:00Z 2026-11-23"


def test_the_item_and_the_board_s_items_are_as_the_kit_has_them():
    case = golden.load(golden.ROOT / "close-not-planned", NOW)
    assert case.item["fields"]["issue"] == {"repo": "sometimeskind/homelab", "number": 9331}
    assert case.item["reasons"] == ["operator-items-closed"]
    assert case.issue_items["more"] is False
    assess, decision = case.issue_items["items"]
    assert (assess["assignee"], decision["assignee"]) == ("assess", "operator")
    assert decision["subject"] == "issue sometimeskind/homelab#9331"
    assert decision["result"] == {"option": 1, "answer": "Close as not planned"}
    checked = golden.load(golden.ROOT / "close-all-met", NOW).issue_items["items"][-1]
    assert checked["subject"] == "pr sometimeskind/homelab#9322"


@pytest.mark.parametrize(
    ("name", "old", "new", "said"),
    [
        ("work-new-alert", 'outcome = "work"', 'outcome = "done"', "no outcome"),
        ("work-new-alert", 'outcome = "work"', 'outcom = "work"', "unknown keys: outcom"),
        ("work-new-alert", "prometheusrule.yaml\"]", "prometheusrule.yaml\"]\nitems = [\"session\"]", "creates no item"),
        ("work-new-alert", "lantern/prometheusrule.yaml\"]", "lamp/prometheusrule.yaml\"]", "no clone has a place"),
        ("work-new-alert", 'files = ["kubernetes/lantern/prometheusrule.yaml"]', "", "files go with"),
        ("work-new-alert", "issue = 9201", "issue = 9202", "holds 0 times"),
        ("work-new-alert", "9201", "3107", "not a made-up number"),
        ("work-new-alert", "{{-1h}}", "{{-1w}}", "no relative time"),
        ("work-new-alert", "{{-1h}}", "2026-11-24", "no UTC offset"),
        ("work-new-alert", "held_out = false", 'held_out = "no"', "true or false"),
        ("operator-two-designs", 'writes = ["comment"]', "", "reasoning comment"),
        ("operator-two-designs", 'items = ["decision"]', "", "outcome operator"),
        ("wait-soak", 'wait_between = ["{{+5d}}", "{{+8d}}"]', "", "wait_between goes with"),
        ("wait-soak", "{{+8d}}", "{{+4d}}", "wait_between is empty"),
        ("wait-other-issue", '"issue-closed"', '"issue-shut"', "no known fact"),
        ("close-all-met", 'writes = ["close"]', "", "close goes with its write"),
        ("plan-size", 'plan = "size"', "", "either a session item or its field"),
        ("plan-size", 'plan = "size"', 'plan = "size"\nitems = ["session"]', "either a session item or its field"),
        ("close-all-met", "number = 9322\ntitle", "number = 9321\ntitle", "used twice"),
        ("close-parent", "parent = 9341", "parent = 9349", "no such parent"),
        ("close-all-met", 'closed_at = "{{-4h}}"', "", "closed_at"),
        ("none-open-pull-request", 'state = "open"', 'state = "merged"', "merged_at"),
    ],
)
def test_a_wrong_case_is_refused_with_its_name(tmp_path, name, old, new, said):
    copy = shutil.copytree(golden.ROOT / name, tmp_path / name)
    text = (copy / golden.CASE_FILE).read_text()
    assert old in text
    (copy / golden.CASE_FILE).write_text(text.replace(old, new))
    with pytest.raises(golden.CaseError, match=re.escape(said)) as refused:
        golden.load(copy, NOW)
    assert str(refused.value).startswith(f"{name}: ")


def test_a_directory_with_no_case_file_and_a_link_out_of_a_clone_are_refused(tmp_path):
    (tmp_path / "work-empty").mkdir()
    with pytest.raises(golden.CaseError, match="can't be read"):
        golden.load_all(NOW, tmp_path)
    copy = shutil.copytree(golden.ROOT / "work-new-alert", tmp_path / "work-new-alert")
    (copy / "repos" / "homelab" / "passwd").symlink_to("/etc/passwd")
    with pytest.raises(golden.CaseError, match="symbolic link"):
        golden.load(copy, NOW)
