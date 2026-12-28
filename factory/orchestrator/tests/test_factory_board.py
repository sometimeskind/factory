"""The dispatcher's board client: `claim` and `release` as the board's server answers them
(factory-board, server.py and migrations/0011_seats_and_pause.sql). The MCP call is a fake."""

import asyncio

import pytest

from factory.orchestrator.board import (
    Claimed,
    McpBoard,
    McpDispatcherBoard,
    McpRunBoard,
    NotClaimed,
    TokenCache,
    refusal,
)
from factory.orchestrator.secret import Secret

TOKEN = "run-token-s3cret-0123456789"


class Calls(McpDispatcherBoard):
    """The client with its MCP call replaced: each answer in turn, an Exception raised."""

    def __init__(self, *answers):
        super().__init__("https://board.invalid/mcp", TokenCache("op://v/i/f", None, read=lambda ref: "t"))
        self.answers, self.calls = list(answers), []

    async def _call(self, tool, arguments):
        self.calls.append((tool, arguments))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def claim(board, input_hash=None):
    return asyncio.run(board.claim("ass00001", "assess-1", 40, "lisbon", "normal", input_hash))


def test_a_claim_sends_the_seat_its_type_the_cap_and_the_hash():
    board = Calls({"status": "claimed", "token": TOKEN, "item": {"id": "ass00001"}})
    assert isinstance(claim(board, "a" * 64), Claimed)
    assert board.calls == [(
        "claim",
        {"item_id": "ass00001", "run_id": "assess-1", "cap_minutes": 40, "seat": "lisbon", "seat_type": "normal", "input_hash": "a" * 64},
    )]


def test_a_claim_answers_the_run_and_its_token_as_a_secret():
    outcome = claim(Calls({"status": "claimed", "token": TOKEN, "item": {"id": "ass00001"}}))
    assert isinstance(outcome, Claimed) and outcome.run_id == "assess-1" and outcome.token.reveal() == TOKEN
    assert TOKEN not in repr(outcome)


def test_a_claim_answers_the_run_s_gateway_token_as_a_secret_when_the_board_mints_one():
    gateway = "gateway-token-s3cret-0123456789"
    outcome = claim(Calls({"status": "claimed", "token": TOKEN, "gateway_token": gateway}))
    assert isinstance(outcome, Claimed) and outcome.gateway_token is not None
    assert (outcome.token.reveal(), outcome.gateway_token.reveal()) == (TOKEN, gateway)
    assert gateway not in repr(outcome)
    # A board that mints none (before homelab#3991), or answers something that is no token.
    for answer in ({}, {"gateway_token": None}, {"gateway_token": ""}, {"gateway_token": 7}):
        outcome = claim(Calls({"status": "claimed", "token": TOKEN} | answer))
        assert isinstance(outcome, Claimed) and outcome.gateway_token is None


def test_a_claim_without_a_hash_sends_none():
    board = Calls({"status": "claimed", "token": TOKEN})
    claim(board)
    assert "input_hash" not in board.calls[0][1]


def test_a_stale_work_item_is_not_claimed():
    assert claim(Calls({"status": "stale", "item": {"id": "ass00001"}})) == NotClaimed("stale")


# The board's own messages, as claim_item raises them.
@pytest.mark.parametrize(
    ("message", "why"),
    [
        ("seat lisbon is taken by run assess-0", "seat-taken"),
        ("the factory is paused: only a health or a digest item is claimed, not a assess item", "paused"),
        ("item ass00001 is not claimable: it is held by run:x, deferred, waiting, or not a stage's item", "not-claimable"),
        ("no item ass00001 to claim", "not-claimable"),
        ("item ass00001 is closed and cannot be changed", "closed"),
    ],
)
def test_the_boards_ordinary_refusals_are_told_apart(message, why):
    assert refusal(message) == why
    outcome = claim(Calls(RuntimeError(f"Error calling tool 'claim': {message}")))
    assert isinstance(outcome, NotClaimed) and outcome.why == why and message in outcome.message


@pytest.mark.parametrize(
    "message",
    [
        "seat vienna is for an urgent item, and item ass00001 is not urgent",
        "run assess-1 has claimed before; a run claims once",
        "an assess item on an issue is claimed with the issue's hash",
        "claim is not a tool of this caller's tier",
        "Server returned an error response",
    ],
)
def test_any_other_refusal_is_an_error(message):
    assert refusal(message) is None
    with pytest.raises(RuntimeError, match="claim|seat|run|assess|Server"):
        claim(Calls(RuntimeError(message)))


def test_a_claimed_answer_without_a_token_is_an_error():
    with pytest.raises(RuntimeError, match="no token"):
        claim(Calls({"status": "claimed"}))


def test_a_release_sends_the_reason():
    board = Calls({"status": "released"})
    assert asyncio.run(board.release("ass00001", "start-failed")) == {"status": "released"}
    assert board.calls == [("release", {"item_id": "ass00001", "reason": "start-failed"})]


def test_a_run_s_record_is_sent_as_the_tool_s_one_argument():
    # factory-board's `report_run(record: RunRecord)` (homelab#3979).
    record = {"run": "work-20261126T120000Z-def456", "outcome": "closed", "minutes": 12, "cost_usd": 1.25}
    board = Calls({"status": "recorded", "run": record["run"]}, RuntimeError("run x has a record already, and it differs"))
    assert asyncio.run(board.report_run(record)) == {"status": "recorded", "run": record["run"]}
    assert board.calls == [("report_run", {"record": record})]
    with pytest.raises(RuntimeError, match="differs"):
        asyncio.run(board.report_run(record))


def test_the_ticks_status_is_sent_as_the_tool_s_one_argument():
    # factory-board's `report_status(status: TickStatus)` (homelab#4121).
    status = {"at": "2026-11-24T12:00:00+00:00", "decision": {"action": "none", "gate": "empty"}}
    answer = {"status": "stored", "gate_since": "2026-11-24T11:00:00+00:00", "received_at": "2026-11-24T12:00:01+00:00"}
    board = Calls(answer, RuntimeError("1 validation error for report_status"))
    assert asyncio.run(board.report_status(status)) == answer
    assert board.calls == [("report_status", {"status": status})]
    with pytest.raises(RuntimeError, match="validation error"):
        asyncio.run(board.report_status(status))


class DyingTokenClient:
    """The MCP client as it behaves against the board: a tool's answer is checked against
    the tool's output schema, and a session that has not listed the tools lists them after
    the call. A close or a release kills the run's token, so that listing is refused."""

    def __init__(self):
        self.requests, self.listed, self.dead = [], False, False

    async def list_tools(self):
        self.requests.append("tools/list")
        if self.dead:
            raise RuntimeError("Server returned an error response")
        self.listed = True
        return []

    async def call_tool(self, tool, arguments, timeout=None):
        self.requests.append(tool)
        if self.dead:
            raise RuntimeError("Server returned an error response")
        self.dead = tool in ("close_my_item", "release_my_item")
        if not self.listed:
            await self.list_tools()
        return type("Answer", (), {"data": {"status": "ok", "arguments": arguments}})()


def run_board():
    board = McpRunBoard("https://board.invalid/mcp", Secret(TOKEN))
    board._client = DyingTokenClient()
    return board


def test_a_close_that_worked_does_not_raise_on_the_dead_token():
    board = run_board()
    answer = asyncio.run(board.close_my_item({"outcome": "healthy"}))
    assert answer["arguments"] == {"result": {"outcome": "healthy"}}
    assert board._client.requests == ["tools/list", "close_my_item"]


def test_a_release_that_worked_does_not_raise_on_the_dead_token():
    board = run_board()
    answer = asyncio.run(board.release_my_item("not-live", "2026-01-31T08:00:00+00:00"))
    assert answer["arguments"] == {"reason": "not-live", "not_before": "2026-01-31T08:00:00+00:00"}
    assert board._client.requests == ["tools/list", "release_my_item"]


def test_a_call_that_leaves_the_token_alive_lists_nothing_first():
    board = run_board()
    asyncio.run(board.my_item())
    assert board._client.requests == ["my_item", "tools/list"]


def test_an_incident_s_pause_is_asked_with_the_merge_and_the_reason():
    # factory-board#106's `pause_for_incident(repo, number, reason)`: the token names the item.
    board = run_board()
    answer = asyncio.run(board.pause_for_incident("sometimeskind/homelab", 101, "made up"))
    assert answer["arguments"] == {"repo": "sometimeskind/homelab", "number": 101, "reason": "made up"}
    assert board._client.requests[0] == "pause_for_incident"


class ReconcilerCalls(McpBoard):
    """The reconciler's client with its MCP call replaced: it records each call."""

    def __init__(self, answer=None):
        super().__init__("https://board.invalid/mcp", TokenCache("op://v/i/f", None, read=lambda ref: "t"))
        self.calls, self.answer = [], answer

    async def _call(self, tool, arguments):
        self.calls.append((tool, arguments))
        return {"status": "created"} if self.answer is None else self.answer


def test_the_issues_are_sent_as_the_tool_s_two_arguments():
    # factory-board's `report_issues(repos: SnapshotRepos, issues: SnapshotIssues)` (homelab#4122).
    entry = {
        "repo": "sometimeskind/homelab", "number": 101, "title": "made up", "created_at": "2026-11-21T12:00:00+00:00",
        "state": "queue", "reason": "nothing claims it", "labels": ["bug"], "parent": 100,
    }
    answer = {"status": "stored", "received_at": "2026-11-24T12:00:01+00:00"}
    board = ReconcilerCalls(answer)
    assert asyncio.run(board.report_issues(["sometimeskind/homelab"], [entry])) == answer
    assert board.calls == [("report_issues", {"repos": ["sometimeskind/homelab"], "issues": [entry]})]


def test_the_lift_of_an_incident_s_pause_is_asked_with_no_argument():
    # factory-board#110's `lift_incident_pause()`: the board judges the checks itself (homelab#4673).
    answer = {"status": "waiting", "incidents": [{"incident": "inc00001", "failing": ["fix-live"]}]}
    board = ReconcilerCalls(answer)
    assert asyncio.run(board.lift_incident_pause()) == answer
    assert board.calls == [("lift_incident_pause", {})]


ANSWERED = {"id": "dec00001", "kind": "decision", "open": False, "resolution": "answered", "result": {"option": "As built"}}


@pytest.mark.parametrize("answer", [{"item": ANSWERED}, ANSWERED], ids=["wrapped", "bare"])
def test_get_item_reads_one_item_by_its_id(answer):
    # #3746: the decision a review run wrote, which list_pipeline_items leaves out once closed.
    board = ReconcilerCalls(answer)
    assert asyncio.run(board.get_item("dec00001")) == ANSWERED
    assert board.calls == [("get_item", {"item_id": "dec00001"})]


def test_a_close_sends_a_comment_s_link_only_when_it_has_one():
    # homelab#4506: the board refuses `comment` with every cause but `commented`.
    link = "https://github.com/sometimeskind/homelab/issues/101#issuecomment-1"
    board = ReconcilerCalls()
    asyncio.run(board.close_for_fact("sess0001", "commented", superseded=False, comment=link))
    asyncio.run(board.close_for_fact("sess0001", "merged", superseded=False))
    assert board.calls == [
        ("close_for_fact", {"item_id": "sess0001", "cause": "commented", "superseded": False, "comment": link}),
        ("close_for_fact", {"item_id": "sess0001", "cause": "merged", "superseded": False}),
    ]


def test_a_stage_item_is_sent_urgent_only_when_it_is():
    # #3460: the board's write_stage_item takes `urgent` (factory-board#11); an ordinary
    # write sends the arguments it always did.
    board = ReconcilerCalls()
    review = {"kind": "review", "repo": "sometimeskind/homelab", "number": 12, "head_sha": "a" * 40}
    asyncio.run(board.write_stage_item(review, None, [], urgent=True))
    asyncio.run(board.write_stage_item(review, None, []))
    assert board.calls == [
        ("write_stage_item", {"item": review, "not_before": None, "reasons": [], "urgent": True}),
        ("write_stage_item", {"item": review, "not_before": None, "reasons": []}),
    ]


def test_a_days_item_is_sent_with_its_key():
    # homelab#3975: factory-board#85's `key`, required for these two kinds and refused for the rest.
    board = ReconcilerCalls()
    asyncio.run(board.write_stage_item({"kind": "health"}, None, [], key="health:2026-11-24"))
    assert board.calls == [
        ("write_stage_item", {"item": {"kind": "health"}, "not_before": None, "reasons": [], "key": "health:2026-11-24"}),
    ]
