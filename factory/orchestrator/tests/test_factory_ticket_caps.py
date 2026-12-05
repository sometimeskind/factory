"""The cap on a `work` ticket's points (ticket_caps.py), and the runner's refusal to start one."""

import asyncio

import pytest
from helpers_factory import HOMELAB

from factory.orchestrator import ticket_caps, tickets
from factory.orchestrator.ticket_caps import Step

ISSUE = {"repo": HOMELAB, "number": 41}
PULL = {"repo": "sometimeskind/widgets", "number": 7}


def a_ticket(**more):
    return {"issue": ISSUE, "pull_requests": [PULL], "runs": 3, "points": 31, "cost_usd": 4.2, "home": "work-x", "session_id": "s", **more}


def work(item_id, held_by=None, is_open=True, **fields):
    return {"id": item_id, "kind": "work", "open": is_open, "held_by": held_by, "fields": {"kind": "work", **fields}}


def test_a_ticket_under_its_cap_gets_nothing():
    assert ticket_caps.decide([a_ticket(points=29)], [work("w1", issue=ISSUE)], 30) == []


def test_a_ticket_at_its_cap_asks_once_and_holds_its_items():
    items = [
        work("w1", issue=ISSUE),
        work("w2", **PULL, head_sha="a" * 40, cause="review-block"),
        work("w3", held_by="run:work-1", issue=ISSUE),
        work("w4", issue={"repo": HOMELAB, "number": 42}),
    ]
    steps = ticket_caps.decide([a_ticket(points=30)], items, 30)
    assert [(s.does, s.item_id) for s in steps] == [("ask", None), ("hold", "w1"), ("hold", "w2")]
    ask = steps[0]
    assert ask.key == "ticket-cap:homelab:41:0" and ask.item["ticket"] == ISSUE and len(ask.item["summary"]) <= 500
    assert "used 30 points" in ask.item["summary"] and "3 runs ($4.20 in all)" in ask.item["summary"]


def test_while_the_decision_is_open_nothing_is_asked_again():
    steps = ticket_caps.decide([a_ticket(cap_item="dec00001")], [{"id": "dec00001", "open": True}, work("w1", issue=ISSUE)], 30)
    assert [(s.does, s.item_id) for s in steps] == [("hold", "w1")]


def test_once_the_decision_is_closed_the_ticket_goes_on():
    steps = ticket_caps.decide([a_ticket(cap_item="dec00001")], [work("w1", issue=ISSUE)], 30)
    assert [(s.does, s.item_id) for s in steps] == [("allow", "dec00001")]


def test_points_count_from_the_last_answer():
    assert not ticket_caps.capped(a_ticket(points=45, allowed_from=20), 30)
    assert ticket_caps.capped(a_ticket(points=50, allowed_from=20), 30)
    assert ticket_caps.capped(a_ticket(points=0, cap_item="dec00001"), 30)
    # The second round's key differs, so the board writes a new item and does not return the first.
    (ask,) = [s for s in ticket_caps.decide([a_ticket(points=50, allowed_from=20, cap_rounds=1)], [], 30) if s.does == "ask"]
    assert ask.key == "ticket-cap:homelab:41:1"


class FakeBoard:
    def __init__(self, refuse=False):
        self.calls, self.refuse = [], refuse

    async def write_operator_item(self, item, *, key=None, urgent=False, holds=True):
        self.calls.append(("write", item["kind"], key))
        if self.refuse:
            raise RuntimeError("refused")
        return {"status": "created", "item": {"id": "dec00001"}}

    async def close_for_fact(self, item_id, cause, *, superseded=True):
        self.calls.append(("close", item_id, cause, superseded))
        return {"status": "superseded"}


def run(steps, directory, board, write=True):
    lines = []
    out = asyncio.run(ticket_caps.apply(steps, board, directory, lambda **fields: lines.append(fields), write=write))
    return out, lines


def test_the_ask_is_written_and_kept_on_the_ticket(tmp_path):
    tickets.keep(tmp_path, a_ticket())
    board = FakeBoard()
    (written, errors), lines = run(ticket_caps.decide(tickets.every(tmp_path), [work("w1", issue=ISSUE)], 30), tmp_path, board)
    assert (written, errors) == (2, [])
    assert board.calls == [("write", "decision", "ticket-cap:homelab:41:0"), ("close", "w1", "ticket-cap", True)]
    (ticket,) = tickets.every(tmp_path)
    assert ticket["cap_item"] == "dec00001"
    assert lines[0] == {"event": "ticket", "ticket": f"{HOMELAB}#41", "does": "capped", "cap_by": "points", "points": 31, "item": "dec00001"}


def test_the_allow_starts_the_count_again(tmp_path):
    tickets.keep(tmp_path, a_ticket(cap_item="dec00001"))
    (written, _), lines = run([Step("allow", ISSUE, item_id="dec00001")], tmp_path, FakeBoard())
    (ticket,) = tickets.every(tmp_path)
    assert written == 1 and "cap_item" not in ticket and (ticket["allowed_from"], ticket["cap_rounds"]) == (31, 1)
    assert not ticket_caps.capped(ticket, 30) and lines[0]["does"] == "allowed"


def test_a_refused_ask_keeps_the_ticket_as_it_was_and_is_an_error(tmp_path):
    tickets.keep(tmp_path, a_ticket())
    (written, errors), _ = run(ticket_caps.decide(tickets.every(tmp_path), [], 30), tmp_path, FakeBoard(refuse=True))
    assert written == 0 and errors and "cap_item" not in tickets.every(tmp_path)[0]


def test_a_pass_that_may_not_write_only_says_what_it_would_do(tmp_path):
    tickets.keep(tmp_path, a_ticket())
    board = FakeBoard()
    (written, errors), lines = run(ticket_caps.decide(tickets.every(tmp_path), [work("w1", issue=ISSUE)], 30), tmp_path, board, write=False)
    assert (written, errors, board.calls) == (0, [], [])
    assert [line["does"] for line in lines] == ["would-ask", "would-hold"]


@pytest.mark.parametrize("item", [{"kind": "work", "fields": {"issue": ISSUE}}, {"kind": "work", "fields": PULL}], ids=["issue", "continuation"])
def test_the_runner_refuses_to_start_a_capped_ticket(tmp_path, item):
    from test_factory_work_ticket import FIRST, ON_ISSUE, ON_PR, World

    from factory.orchestrator.runner import RunnerError

    world = World(tmp_path, _definition(tmp_path))
    tickets.keep(world.state_dir / tickets.DIR, a_ticket(points=30, pull_requests=[{"repo": ON_PR["fields"]["repo"], "number": 7}]))
    with pytest.raises(RunnerError, match="at its cap"):
        world.start(FIRST, ON_ISSUE if "issue" in item["fields"] else ON_PR)
    assert world.sudo.calls == [] and world.runner.records() == []


def _definition(tmp_path):
    import json
    import shutil
    from pathlib import Path

    root = tmp_path / "factory"
    role = root / "roles" / "work"
    role.mkdir(parents=True)
    (role / "AGENTS.md").write_text("You do the work.\n")
    (role / "settings.json").write_text(json.dumps({"model": "opus"}))
    (root / "results").mkdir()
    shutil.copy(Path(__file__).resolve().parents[2] / "results" / "work.json", root / "results" / "work.json")
    return root
