"""The postmortem stage (homelab#4726) from the board's item to its close: the dispatcher's
decision, the run's kit with the incident it looks back at, the issue its script files and what
the runner writes on the board, with the golden cases of factory/golden/postmortem/ as the runs.
The board, the wrapper and gh are fakes; the definition is the committed one."""

import asyncio
import importlib.util
import json
import re
import tomllib

import pytest
from helpers_factory import HOMELAB, RESULTS, FakeSchemas, result_schema
from test_factory_dispatcher import Gates, item
from test_factory_runner import (
    EXITED,
    FakeDispatcher,
    FakeRunBoard,
    harness_tail,
    run_line,
    untar,
)
from test_factory_runner_gateway import GATEWAY_TOKEN, SeeingSudo

from factory.orchestrator import config, postmortems, result_check
from factory.orchestrator import runner as runner_module
from factory.orchestrator.board import McpRunBoard
from factory.orchestrator.config import Seat
from factory.orchestrator.dispatcher import decide
from factory.orchestrator.runner import Run, RunnerError, SystemdRunner
from factory.orchestrator.secret import Secret
from factory.orchestrator.tokens import GitHubToken, body

DEFINITION = config.DEFAULT_PATH.parent
ROOT = DEFINITION.parent
RUN_ID = "postmortem-20261229T120000Z-abc123"
RUN_TOKEN = "made-up-run-token-0123456789"
GH_TOKEN = "ghs_made-up-token-0123456789"
GOLDEN = {path.stem: path for path in sorted((DEFINITION / "golden" / "postmortem").glob("*.md"))}
SCRIPT = "python3 kit/role/issue.py file --title-file title.txt --file issue.md"

spec = importlib.util.spec_from_file_location("postmortem_issue", DEFINITION / "roles" / "postmortem" / "issue.py")
issue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(issue)


def block(name, kind):
    """A golden case's one fenced block of a kind, as text, or None when it has none."""
    found = re.findall(rf"^```{re.escape(kind)}\n(.*?)^```$", GOLDEN[name].read_text(), re.MULTILINE | re.DOTALL)
    assert len(found) <= 1
    return found[0] if found else None


def data(name, kind):
    return json.loads(block(name, kind))


class PostmortemBoard(FakeRunBoard):
    """A run's board with the postmortem run's own read: the incident item its item names, and
    no other (factory-board#115)."""

    def __init__(self, log, held, incident, **kwargs):
        super().__init__(log, held, **kwargs)
        self.incident = incident

    async def get_item(self, item_id):
        self._call("get_item", item_id)
        if item_id != self.item["fields"].get("incident"):
            raise RuntimeError(f"Error calling tool 'get_item': a postmortem run reads the incident item its own item names, not {item_id}")
        return self.incident


def made(tmp_path, held, incident, **board):
    """The committed stage's runner over a fake board, and the board's calls."""
    log, sudo = [], SeeingSudo(tmp_path / "runtime" / "runs" / RUN_ID)
    runner = SystemdRunner(
        config.load(),
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=DEFINITION,
        open_board=lambda token: PostmortemBoard(log, held, incident, **board) if token == Secret(RUN_TOKEN) else pytest.fail("wrong token"),
        sudo=sudo,
        show=lambda run_id: EXITED,
        result_schemas=FakeSchemas(),
    )
    return runner, sudo, log


def start(runner, held):
    """Dispatch `held` with the committed definition and start its run, on a claim that came with
    a token for the tool gateway, as every claim's answer may."""
    decision = decide([held], [], [], {}, Gates(), config.load())
    assert (decision.does, decision.gate, decision.item["id"]) == ("start", None, held["id"])
    token = GitHubToken(Secret(GH_TOKEN), "2026-12-29T13:00:00Z", (HOMELAB,), {"issues": "write"})
    asyncio.run(runner.start(Run(held, RUN_ID, Secret(RUN_TOKEN), decision.seat, token, decision.cap_minutes, gateway_token=Secret(GATEWAY_TOKEN))))


def play(tmp_path, name, **board):
    """A golden case's run, started and not finished: its kit, and what `made` gives."""
    runner, sudo, log = made(tmp_path, data(name, "item.json"), data(name, "incident.json"), **board)
    start(runner, data(name, "item.json"))
    return untar(sudo.calls[0][1]), runner, sudo, log


# --- the issue script, against a fake gh ---


def file(tmp_path, held, title, text, follow_ups=None, *, number=9402, no_close=False):
    """The script's exit status and the gh calls it made, on the files a run wrote."""
    calls = []
    files = {"item.json": json.dumps(held), "title.txt": title, "issue.md": text} | ({} if follow_ups is None else {"follow-ups.md": follow_ups})
    for name, content in files.items():
        (tmp_path / name).write_text(content)

    def gh(args):
        calls.append(args)
        if args[1] == "close" and no_close:
            raise issue.Refused("gh issue close failed: made up")
        return f"https://github.com/{HOMELAB}/issues/{number}\n" if args[1] == "create" else ""

    argv = ["file", "--title-file", str(tmp_path / "title.txt"), "--file", str(tmp_path / "issue.md")]
    if follow_ups is not None:
        argv += ["--follow-ups", str(tmp_path / "follow-ups.md")]
    return issue.main(argv, gh=gh, item_path=tmp_path / "item.json"), calls


ITEM = {
    "id": "pmt00001", "kind": "postmortem", "key": "postmortem:inc00001", "urgent": False, "open": True, "subject": None,
    "fields": {"kind": "postmortem", "incident": "inc00001"},
}
TITLE = "Postmortem: MadeUp, 2026-12-27"
TEXT = "## What happened\n\nIt broke.\n"
FOLLOW_UPS = "- [ ] Find out why; done when it is written here.\n"
LINE = "Filed by the factory's postmortem stage for the incident inc00001."
CLOSE_CALL = ["issue", "close", "9402", "--repo", HOMELAB, "--reason", "completed"]


def test_a_postmortem_with_no_follow_ups_is_filed_as_an_incident_and_closed(tmp_path, capsys):
    status, calls = file(tmp_path, ITEM, TITLE, TEXT)
    assert status == 0 and capsys.readouterr().out == "issue 9402 closed\n"
    text = f"## What happened\n\nIt broke.\n\n## Follow-ups\n\nNone.\n\n{LINE}\n"
    assert calls == [["issue", "create", "--repo", HOMELAB, "--title", TITLE, "--label", "incident", "--body", text], CLOSE_CALL]


def test_a_postmortem_with_follow_ups_is_filed_as_an_incident_and_stays_open(tmp_path, capsys):
    status, calls = file(tmp_path, ITEM, TITLE, TEXT, FOLLOW_UPS)
    assert status == 0 and capsys.readouterr().out == "issue 9402 open\n"
    text = f"## What happened\n\nIt broke.\n\n## Follow-ups\n\n{FOLLOW_UPS}\n{LINE}\n"
    assert calls == [["issue", "create", "--repo", HOMELAB, "--title", TITLE, "--label", "incident", "--body", text]]


@pytest.mark.parametrize(
    "text",
    ["x\n\n- [ ] Look again.", "x\n\n  1. [ ] Look again.", "x\n\n## Follow-ups\n\nLook again.", "x\n\n### Follow up\n\nLook again."],
)
@pytest.mark.parametrize("follow_ups", [None, FOLLOW_UPS])
def test_a_follow_up_in_the_text_is_refused_so_none_is_closed_with_the_issue(tmp_path, capsys, text, follow_ups):
    status, calls = file(tmp_path, ITEM, TITLE, text, follow_ups)
    assert status == 1 and calls == [] and "holds a follow-up" in capsys.readouterr().err


def test_an_issue_that_can_t_be_closed_is_still_named(tmp_path, capsys):
    status, calls = file(tmp_path, ITEM, TITLE, TEXT, no_close=True)
    assert status == 1 and [call[1] for call in calls] == ["create", "close"]
    said = capsys.readouterr()
    assert said.out == "" and "issue 9402 is filed and still open" in said.err


@pytest.mark.parametrize(
    "given",
    [
        {"title": "two\nlines"},
        {"title": " "},
        {"title": "x" * 201},
        {"text": ""},
        {"follow_ups": " "},
        # Nothing to do is no follow-up: without a box there is nothing to keep the issue open for.
        {"follow_ups": "None.\n"},
        {"follow_ups": "- [x] Done already.\n"},
        # The assess stage's line can hold a repository's bumps (dependencies.py).
        {"text": f"x\n\nFiled by the factory's assess stage for {HOMELAB}#1, a dependency bump"},
        {"follow_ups": f"{FOLLOW_UPS}\nFiled by the factory's assess stage for {HOMELAB}#1, a dependency bump"},
        {"held": {**ITEM, "kind": "incident"}},
        {"held": {**ITEM, "fields": {"kind": "postmortem"}}},
        {"held": {**ITEM, "fields": {"kind": "postmortem", "incident": "x) evil"}}},
    ],
)
def test_the_script_refuses_what_it_can_t_write(tmp_path, capsys, given):
    status, calls = file(tmp_path, **({"held": ITEM, "title": TITLE, "text": TEXT} | given))
    assert status == 1 and calls == [] and capsys.readouterr().err.startswith("refused: ")


@pytest.mark.parametrize("where", ["text", "follow_ups"])
def test_the_script_refuses_a_credential_of_the_unit_s(tmp_path, capsys, monkeypatch, where):
    held = tmp_path / "credentials"
    held.mkdir()
    (held / "github-token").write_text(f"{GH_TOKEN}\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(held))
    given = {"text": TEXT, "follow_ups": FOLLOW_UPS}
    given[where] += f"It is {GH_TOKEN}."
    status, calls = file(tmp_path, ITEM, TITLE, **given)
    assert status == 1 and calls == [] and "credential" in capsys.readouterr().err


# --- the golden cases ---


def test_the_golden_cases_are_the_ones_the_role_has_to_tell_apart():
    assert set(GOLDEN) == {"adds-up", "unsupported-grant", "ungranted-action"}


@pytest.mark.parametrize("name", GOLDEN)
def test_a_golden_case_is_dispatched_filed_and_closed_with_its_issue(tmp_path, name, capsys):
    """The item is claimed in its seat and its run ID taken, the kit has the incident, the script
    files the case's postmortem, and the board gets the close that names that issue."""
    held, incident, result = (data(name, f"{kind}.json") for kind in ("item", "incident", "result"))
    kit, runner, sudo, log = play(tmp_path, name)
    assert sudo.calls[0][0][:3] == ["start", RUN_ID, "40"]
    assert json.loads(kit["item.json"]) == held and json.loads(kit[postmortems.KIT_FILE]) == incident
    # The issue, by the script the kit carries: open exactly when the case has follow-ups.
    assert kit["role/issue.py"] == (DEFINITION / "roles" / "postmortem" / "issue.py").read_bytes()
    capsys.readouterr()
    number, follow_ups = result["close"]["issue"]["number"], block(name, "follow-ups.md")
    status, calls = file(tmp_path, held, block(name, "title.txt"), block(name, "issue.md"), follow_ups, number=number)
    assert (status, capsys.readouterr().out) == (0, f"issue {number} {'closed' if follow_ups is None else 'open'}\n")
    assert calls[0][calls[0].index("--label") + 1] == "incident" and calls[0][calls[0].index("--repo") + 1] == HOMELAB
    assert [call[1] for call in calls] == (["create", "close"] if follow_ups is None else ["create"])
    # The result, by the schema in the kit, and what reaches the board.
    (tmp_path / "schema.json").write_bytes(kit["check/result.schema.json"])
    assert result_check.check(result, result_check.load_schema(tmp_path / "schema.json")) == []
    sudo.collected = {"result.json": result, "harness.tail": harness_tail()}
    queue = FakeDispatcher()
    asyncio.run(runner.finish(queue))
    assert log == [("my_item",), ("get_item", incident["id"]), ("close_my_item", result["close"])]
    assert queue.releases == [] and run_line(capsys.readouterr().out)["outcome"] == "closed"


@pytest.mark.parametrize("name", GOLDEN)
def test_a_golden_case_s_audit_names_every_grant_and_quotes_no_justification(name):
    text = block(name, "issue.md")
    audit = text.split("## Audit\n", 1)[1]
    grants = [grant for claim in data(name, "incident.json")["claims"] for grant in claim.get("grants", [])]
    assert all(f"- {grant['grant']}, " in audit for grant in grants)
    written = text + (block(name, "follow-ups.md") or "")
    assert not [grant["grant"] for grant in grants if grant["justification"] in written]
    assert not [entry["text"] for entry in data(name, "incident.json")["timeline"] if entry["text"] in written]


def test_a_grant_its_justification_does_not_support_gets_an_open_issue():
    """The issue's own case: the finding is a follow-up, so the script leaves the issue open."""
    (claim,) = data("unsupported-grant", "incident.json")["claims"]
    (grant,) = claim["grants"]
    assert f"- {grant['grant']}, " in block("unsupported-grant", "issue.md") and "not supported" in block("unsupported-grant", "issue.md")
    assert f"- [ ] Grant {grant['grant']} " in block("unsupported-grant", "follow-ups.md")
    assert ": supported." in block("adds-up", "issue.md") and block("adds-up", "follow-ups.md") is None


def test_an_action_with_no_grant_a_wrong_timeline_and_a_lesson_are_each_a_follow_up():
    (claim,) = data("ungranted-action", "incident.json")["claims"]
    assert "grants" not in claim and [refused["capability"] for refused in claim["wanted"]] == ["create-job"]
    unmet = [line for line in block("ungranted-action", "follow-ups.md").splitlines() if line.startswith("- [ ] ")]
    assert len(unmet) == 3
    assert "no grant" in unmet[0] and "alert" in unmet[1] and "docs/sprockets/README.md" in unmet[2]


# --- the dispatch ---


def test_a_postmortem_item_is_started_in_its_seat_with_a_run_id_the_runner_and_the_proxy_take():
    assert "postmortem" in config.load().switched_on
    decision = decide([ITEM], [], [], {}, Gates(), config.load())
    assert (decision.does, decision.item["id"], decision.input_hash) == ("start", ITEM["id"], None)
    assert (decision.seat, decision.cap_minutes) == (Seat("yaounde", "normal"), 40)
    assert runner_module.RUN_ID.fullmatch(RUN_ID)
    proxy = (ROOT / "images" / "factory-egress-proxy" / "factory-egress-proxy.py").read_text()
    (pattern,) = re.findall(r'^RUN_ID_RE = re\.compile\(r"(.+)"\)$', proxy, re.MULTILINE)
    assert re.fullmatch(pattern, RUN_ID)


def test_a_postmortem_waits_behind_what_the_board_ranks_before_it():
    decision = decide([item("assess", "ass00001"), ITEM], [], [], {(HOMELAB, 101): "a" * 64}, Gates(), config.load())
    assert decision.item["id"] == "ass00001"


# --- the token and the tool gateway ---


def test_the_run_s_token_writes_issues_and_nothing_else_in_every_repo():
    cfg = config.load()
    request = body(cfg.stages["postmortem"], ITEM, cfg)
    assert request["repositories"] == sorted(repo.name.split("/")[1] for repo in cfg.repos)
    assert [name for name, level in request["permissions"].items() if level != "read"] == ["issues"]
    assert request["permissions"]["issues"] == "write"
    # What an incident run may read, so the run can check what one wrote.
    assert request["permissions"] == dict(cfg.stages["incident"].token.permissions)


def test_the_run_gets_no_tool_gateway_though_its_claim_came_with_a_token(tmp_path):
    assert config.load().stages["postmortem"].gateway is False
    kit, _, sudo, _ = play(tmp_path, "adds-up")
    assert set(json.loads(kit["mcp.json"])["mcpServers"]) == {"grafana"}
    assert json.loads(kit["manifest.json"])["gateway"] is False
    assert sudo.seen == {"board-token": RUN_TOKEN, "github-token": GH_TOKEN}
    assert all(GATEWAY_TOKEN.encode() not in (content or b"") for content in kit.values())
    permissions = json.loads(kit["role/settings.json"])["permissions"]
    assert not [rule for rule in permissions["allow"] if "gateway" in rule]


# --- the kit ---


def test_the_kit_has_the_incident_s_timeline_result_grants_and_refused_requests(tmp_path):
    kit, _, _, log = play(tmp_path, "adds-up")
    incident = json.loads(kit["incident.json"])
    # Read with the run's own token (`made` fails on any other), before the agent starts.
    assert log == [("my_item",), ("get_item", "inc09401")]
    assert [entry["kind"] for entry in incident["timeline"]] == ["note", "action", "severity"]
    assert incident["result"]["outcome"] == "resolved"
    (claim,) = incident["claims"]
    (grant,), (refused,) = claim["grants"], claim["wanted"]
    assert (grant["grant"], grant["state"], grant["capability"], grant["target"]) == ("g-94a1", "claim-ended", "rollout-restart", "gadgets/deployment/consumer")
    assert grant["justification"].startswith("The consumer has processed nothing")
    assert (refused["capability"], refused["reason"]) == ("web-fetch", "Whether the hang is known upstream.")
    # The agent never sees the board: neither its token nor another way to it is in the kit.
    assert all(RUN_TOKEN.encode() not in (content or b"") for content in kit.values())


@pytest.mark.parametrize(
    ("held", "incident", "board", "said"),
    [
        ({**ITEM, "fields": {"kind": "postmortem"}}, {"id": "inc00001"}, {}, "names no incident"),
        (ITEM, {"id": "inc00002"}, {}, "not inc00001"),
        (ITEM, {"id": "inc00001"}, {"refuse": "get_item"}, "get_item"),
    ],
    ids=["no-incident", "another-item", "the-board-refuses"],
)
def test_a_run_with_no_incident_to_read_is_not_started(tmp_path, held, incident, board, said):
    runner, sudo, _ = made(tmp_path, held, incident, **board)
    with pytest.raises((RunnerError, RuntimeError), match=said):
        start(runner, held)
    assert sudo.calls == [] and runner.records() == []


@pytest.mark.parametrize("answer", [{"id": "inc00001", "claims": []}, {"item": {"id": "inc00001", "claims": []}}], ids=["the-item", "under-item"])
def test_the_run_s_board_reads_the_incident_by_its_id(answer):
    board, asked = McpRunBoard("https://board.invalid/mcp", Secret(RUN_TOKEN)), []

    async def call(tool, arguments):
        asked.append((tool, arguments))
        return answer

    board._call = call
    assert asyncio.run(board.get_item("inc00001")) == {"id": "inc00001", "claims": []}
    assert asked == [("get_item", {"item_id": "inc00001"})]


# --- the result ---


@pytest.mark.parametrize(
    ("result", "said"),
    [
        ({"close": {"summary": "x"}}, "/close/issue: required"),
        ({"close": {"summary": "x", "issue": {"repo": HOMELAB}}}, "/close/issue/number: required"),
        ({"close": {"summary": "x", "issue": {"repo": HOMELAB, "number": 1}, "outcome": "resolved"}}, "/close/outcome: unknown field"),
        ({"release": {"reason": "not-live"}}, "releases with nothing: it closes"),
        ({"close": {"summary": "x", "issue": {"repo": HOMELAB, "number": 1}}, "work": {}}, "a postmortem run writes no work item"),
        ({"close": {"summary": "x", "issue": {"repo": HOMELAB, "number": 1}}, "timeline": []}, "/timeline: unknown field"),
    ],
)
def test_a_postmortem_result_is_checked(result, said):
    assert any(said in problem for problem in result_check.check(result, result_schema("postmortem")))


# --- the role ---


def role():
    return (DEFINITION / "roles" / "postmortem" / "AGENTS.md").read_text()


def test_the_role_reads_and_writes_one_issue_and_its_result():
    """No push, no pull request, no gh write and no subagent: one script, whose two command lines
    are written out."""
    permissions = json.loads((DEFINITION / "roles" / "postmortem" / "settings.json").read_text())["permissions"]
    bash = [rule.removeprefix("Bash(").removesuffix(")") for rule in permissions["allow"] if rule.startswith("Bash(")]
    assert [rule for rule in bash if rule.startswith("kubectl")] == ["kubectl get *", "kubectl describe *", "kubectl top *", "kubectl events *"]
    reads = ("gh issue view ", "gh issue list ", "gh pr view ", "gh pr diff ", "gh pr list ", "gh run list ", "gh run view ")
    assert all(rule.startswith(reads) for rule in bash if rule.startswith("gh"))
    assert [rule for rule in bash if not rule.startswith(("kubectl", "gh"))] == [
        "python3 kit/check/git_read.py *", "jq *", "date *", SCRIPT, f"{SCRIPT} --follow-ups follow-ups.md",
        "python3 kit/check/result_check.py kit/check/result.schema.json result.json",
    ]
    files = {rule for rule in permissions["allow"] if rule.startswith(("Write(", "Edit("))}
    assert files == {f"{tool}({name})" for tool in ("Write", "Edit") for name in ("title.txt", "issue.md", "follow-ups.md", "result.json")}
    assert {"Agent", "Task", "WebSearch", "WebFetch", "Bash(git *)"} <= set(permissions["deny"])


def test_the_role_audits_from_the_records_and_says_what_becomes_of_a_finding():
    text = " ".join(role().split())
    for rule in (
        "**Both are the board's copy of the gateway's own records**",
        "**Read the records before the story.**",
        "Work from the grants, never from the timeline",
        "Does its justification support it?",
        "something was done on the cluster with no grant for it",
        "the timeline or the result says what the records contradict",
        "Each thing that does not add up is a follow-up, so the issue stays open.",
        "Ask for the gotcha note or the runbook in `docs/<domain>/`",
        "You write no code and no doc yourself, and the postmortem is no document in a repository",
        "**Cite, never quote.**",
        "Never quote a log line read in Loki, an event's message or an alert's annotation",
    ):
        assert rule in text
    # The commands as the settings allow them, and the kit's file by the name the runner gives it.
    assert f"    {SCRIPT}\n" in role() and f"    {SCRIPT} --follow-ups follow-ups.md\n" in role()
    assert f"`kit/{postmortems.KIT_FILE}`" in text


def test_the_role_s_example_checks():
    example = json.loads(role().split("\n## The result\n", 1)[1].split("```json\n", 1)[1].split("```", 1)[0])
    assert result_check.check(example, result_check.load_schema(RESULTS / "postmortem.json")) == []


# --- on silhouette ---


def test_silhouette_s_gate_policy_lists_the_stage():
    """homelab's copy, the dev box's, lists it since homelab#4589."""
    policy = tomllib.loads((ROOT / "deploy" / "silhouette" / "grafana-gate" / "grafana-gate-policy.toml").read_text())
    assert "postmortem" in policy["stages"] and config.load().stages["postmortem"].grafana is True


def test_the_stage_s_allowlist_leaves_the_tool_gateway_out():
    text = (ROOT / "deploy" / "silhouette" / "factory-runs" / "stages" / "postmortem" / "allowlist.txt").read_text()
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    assert lines == [
        "api.anthropic.com:443", "github.com:443", "api.github.com:443", "*.actions.githubusercontent.com:443",
        "*.blob.core.windows.net:443", "[fd00:0:0:11::32]:6443",
    ]
