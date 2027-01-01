"""The runner (runner.py): a run's start (the kit, the tokens, the record, the wrapper's call)
and its end (collect, check, create, close or release, clean up), against fakes for the
wrapper, the unit's state and the board. Nothing here calls sudo, systemd or the board."""

import asyncio
import copy
import dataclasses
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
from datetime import UTC, datetime, timedelta

import pytest
from helpers_factory import (
    HOMELAB,
    STAGES,
    FakeBoard,
    FakeSchemas,
    config,
    result_schema,
)

from factory.orchestrator import (
    agy,
    dispatcher,
    github,
    pull_requests,
    result_check,
    usage,
)
from factory.orchestrator import runner as runner_module
from factory.orchestrator.config import Seat, Stage, load
from factory.orchestrator.runner import (
    CollectRefused,
    Run,
    RunnerError,
    SystemdRunner,
    UnitState,
)
from factory.orchestrator.secret import Secret
from factory.orchestrator.tokens import GitHubToken

RUN_ID = "deploy-check-20261126T120000Z-abc123"
RUN_TOKEN = "run-token-s3cret-0123456789"
GH_TOKEN = "ghs_s3cretGitHubToken0123456789"
ITEM = {
    "id": "dck00001",
    "kind": "deploy-check",
    "urgent": False,
    "subject": f"pr {HOMELAB}#77",
    "fields": {"kind": "deploy-check", "repo": HOMELAB, "number": 77, "merge_sha": "c" * 40},
}
HEALTHY = {
    "close": {
        "outcome": "healthy",
        "live": {"by": "revision", "on": "homelab", "value": "c" * 40},
        "summary": "Synced at the merge commit, pods ready.",
        "evidence": ["kubectl get application homelab -n argocd"],
    }
}
STUCK = {
    "create": [
        {
            "item": {
                "kind": "decision",
                "ticket": {"repo": HOMELAB, "number": 3001},
                "summary": "Not live a day after the merge.",
                "options": ["Sync it by hand", "Close the deploy check"],
            },
            "as": "decision",
        }
    ],
    "close": {"outcome": "stuck", "summary": "Not live after a day.", "evidence": ["the Application's history"]},
}
RUNNING = UnitState("loaded", "active", "running")
EXITED = UnitState("loaded", "active", "exited", "success", "0")
FAILED = UnitState("loaded", "failed", "failed", "exit-code", "1")
TIMEOUT = UnitState("loaded", "failed", "failed", "timeout", "15")
GONE = UnitState("not-found", "inactive", "dead")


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


def harness_tail(**fields):
    end = {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.31, **fields}
    return (json.dumps({"type": "assistant"}) + "\n" + json.dumps(end) + "\n").encode()


def tool_stream(*calls):
    """The whole stream of a `-p` run, in Claude Code's shape: each call a (tool, failed) pair,
    asked in an assistant message and answered in a user one."""
    lines = [{"type": "system", "subtype": "init"}]
    for number, (tool, failed) in enumerate(calls):
        lines.append({"type": "assistant", "message": {"id": f"m{number}", "content": [{"type": "tool_use", "id": f"t{number}", "name": tool, "input": {}}]}})
        answer = {"type": "tool_result", "tool_use_id": f"t{number}", "content": "made up", **({"is_error": True} if failed else {})}
        lines.append({"type": "user", "message": {"content": [answer]}})
    return "".join(json.dumps(line) + "\n" for line in lines).encode() + harness_tail()


class FakeSudo:
    """factory-run as the wrapper answers: `collect` sends `collected` (a dict of files, or
    the bytes themselves), or refuses what the run left when `refuse_collect` is set; `out`
    sends `stream`, the run's whole harness.out."""

    def __init__(self, collected=None, fail=(), refuse_collect=False, stream=b""):
        self.calls, self.collected, self.fail, self.refuse_collect = [], collected or {}, set(fail), refuse_collect
        self.stream = stream

    def __call__(self, args, stdin):
        self.calls.append((args, stdin))
        if args[0] in self.fail:
            raise RunnerError(f"factory-run {args[0]} failed (2): refused")
        if args[0] == "collect" and self.refuse_collect:
            raise CollectRefused("factory-run collect failed (3): left result.json that is not a regular file")
        if args[0] == "collect":
            return self.collected if isinstance(self.collected, bytes) else tar(self.collected)
        if args[0] == "out":
            assert args[2:] == ["harness.out"]
            return self.stream
        return b""

    def commands(self):
        return [args[0] for args, _ in self.calls]


class FakeRunBoard:
    """A run's tools as the board answers them; `refuse` names a tool that raises, with
    `said` as the board's message when it is given."""

    def __init__(self, log, item=ITEM, refuse=None, work_note=None, said=None, issue_items=None):
        self.log, self.item, self.refuse, self.work_note, self.said = log, item, refuse, work_note, said
        self.issue_items = issue_items

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    def _call(self, name, *args):
        self.log.append((name, *args))
        if name == self.refuse:
            raise RuntimeError(self.said or f"Error calling tool '{name}': item dck00001 is closed and cannot be changed")

    async def my_item(self):
        self._call("my_item")
        return self.item

    async def create_item(self, item, key, after=None, closes_on=None):
        # Only an item that waits or closes on a fact says so in the log.
        self._call("create_item", item["kind"], key, *([after, closes_on] if after or closes_on else []))
        # factory-board's rules for a run's operator item (`server.py`, `_new_item`; the
        # unique index `items_open_key`): a ticket or a key, and one open item per key over
        # the whole board, so a create under the held item's key answers with that item.
        if item.get("ticket") is None and key is None:
            raise RuntimeError("Error calling tool 'create_item': an item needs a ticket or a key")
        if key is not None and key == self.item.get("key"):
            return {"status": "exists", "item": {"id": self.item["id"]}}
        made = sum(1 for call in self.log if call[0] == "create_item")
        return {"status": "created", "item": {"id": f"dec0000{made}"}}

    async def my_issue_items(self):
        self._call("my_issue_items")
        # factory-board's rule (`server.py`, `my_issue_items`): an item with no subject, such
        # as one about a bug seen in passing, has no issue to read (homelab#4143).
        if self.item.get("subject") is None:
            raise RuntimeError(f"Error calling tool 'my_issue_items': item {self.item['id']} has no subject")
        return ISSUE_ITEMS if self.issue_items is None else self.issue_items

    async def write_work_item(self, work):
        self._call("write_work_item", work)
        return {"status": "created", "item": {"id": "wrk00001"}, **({"note": self.work_note} if self.work_note else {})}

    async def write_continuation_item(self, continuation):
        self._call("write_continuation_item", continuation)
        return {"status": "created", "item": {"id": "wrk00001"}, **({"note": self.work_note} if self.work_note else {})}

    async def close_my_item(self, result):
        self._call("close_my_item", result)
        return {"status": "closed"}

    async def release_my_item(self, reason, not_before):
        self._call("release_my_item", reason, not_before)
        return {"status": "released"}


ASSESS_RUN = "assess-20261126T120000Z-abc123"
ASSESS_ITEM = {
    "id": "ass00001",
    "kind": "assess",
    "urgent": False,
    "subject": f"issue {HOMELAB}#3001",
    "input_hash": "a" * 64,
    "fields": {"kind": "assess", "issue": {"repo": HOMELAB, "number": 3001}},
}
ISSUE_ITEMS = {"subject": f"issue {HOMELAB}#3001", "items": [{"id": "dec00009", "kind": "decision", "open": False}], "more": False}
RUBRIC = [{"check": name, "outcome": "pass"} for name in ("verifiable", "one-behaviour", "prs-alone", "located")]
ASSESS_CLOSE = {"summary": "Why.", "done_when": [{"item": "1", "state": "unmet", "evidence": "the PR"}], "rubric": RUBRIC}
WORK = {"repo": HOMELAB, "files": ["factory/factory.toml"]}
DECISION = {"kind": "decision", "ticket": {"repo": HOMELAB, "number": 3001}, "summary": "Which?", "options": ["a", "b"]}


class FakeDispatcher:
    """The dispatcher's tools as the board answers them. `report_run` keeps one record a run,
    as factory-board's store does (homelab#3979): the same one again is `already-recorded`, a
    different one is refused; `report_fails` raises for every call."""

    def __init__(self, fail=False, report_fails=False):
        self.releases, self.fail = [], fail
        self.reports, self.recorded, self.report_fails = [], {}, report_fails
        # The stages `result_schemas` was asked for (homelab#4166).
        self.schemas_asked = []

    async def result_schemas(self, stage):
        self.schemas_asked.append(stage)
        return result_schema(stage)

    async def release(self, item_id, reason):
        if self.fail:
            raise RuntimeError("Error calling tool 'release': the claim on dck00001 has run out")
        self.releases.append((item_id, reason))
        return {"status": "released"}

    async def report_run(self, record):
        self.reports.append(record)
        if self.report_fails:
            raise RuntimeError("Error calling tool 'report_run': Server returned an error response")
        held = self.recorded.setdefault(record["run"], record)
        if held != record:
            raise RuntimeError(f"Error calling tool 'report_run': run {record['run']} has a record already, and it differs from this one")
        return {"status": "recorded" if held is record else "already-recorded", "run": record["run"]}


@pytest.fixture
def definition(tmp_path):
    """A fixture role for deploy-check, so these tests don't depend on the committed one."""
    root = tmp_path / "factory"
    role = root / "roles" / "deploy-check"
    (role / "skills" / "look").mkdir(parents=True)
    (role / "AGENTS.md").write_text("You check that a merged change is live and healthy.\n")
    (role / "settings.json").write_text(json.dumps({"model": "sonnet", "permissions": {"deny": ["WebFetch"]}}))
    (role / "skills" / "look" / "SKILL.md").write_text("---\nname: look\n---\nLook.\n")
    return root


def make(tmp_path, definition, *, sudo=None, state=EXITED, show=None, board_log=None, refuse=None, item=ITEM, issue_files=None, usage_probe=None, pr_merge=None, schemas=None, **changes):
    log = [] if board_log is None else board_log
    cfg = config(stages={**STAGES, "deploy-check": dataclasses.replace(STAGES["deploy-check"], kubectl=True)}, **changes)
    runner = SystemdRunner(
        cfg,
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=definition,
        open_board=lambda token: FakeRunBoard(log, item, refuse) if token == Secret(RUN_TOKEN) else pytest.fail("wrong token"),
        sudo=sudo or FakeSudo(),
        show=show or (lambda run_id: state),
        sha="abc1234",
        usage_probe=usage_probe,
        result_schemas=FakeSchemas() if schemas is None else schemas,
        **({} if issue_files is None else {"issue_files": issue_files}),
        **({} if pr_merge is None else {"pr_merge": pr_merge}),
    )
    return runner, log


def a_run(github=True):
    token = GitHubToken(Secret(GH_TOKEN), "2026-11-26T13:00:00Z", (HOMELAB,), {"contents": "read"}) if github else None
    return Run(ITEM, RUN_ID, Secret(RUN_TOKEN), Seat("nairobi", "normal"), token, 30)


def started(tmp_path, definition, **kwargs):
    sudo = kwargs.pop("sudo", None) or FakeSudo()
    runner, log = make(tmp_path, definition, sudo=sudo, **kwargs)
    asyncio.run(runner.start(a_run()))
    return runner, sudo, log


# --- the start ---

READ_TOKEN = "ghs_madeUpReadOnlyToken0123456789"


def a_reading_run():
    """A run whose issue is in another repo than its item's (homelab#4306)."""
    own = GitHubToken(Secret(GH_TOKEN), "2026-11-26T13:00:00Z", ("sometimeskind/factory",), {"contents": "write"})
    read = GitHubToken(Secret(READ_TOKEN), "2026-11-26T13:00:00Z", (HOMELAB,), {"contents": "read"})
    return Run(ITEM, RUN_ID, Secret(RUN_TOKEN), Seat("nairobi", "normal"), own, 30, read_token=read)


def test_a_run_that_reads_another_repo_asks_the_wrapper_for_the_read_credential(tmp_path, definition):
    seen = {}

    class Looking(FakeSudo):
        def __call__(self, args, stdin):
            # The files as PID 1 reads them, while the wrapper runs.
            secrets = tmp_path / "runtime" / "runs" / RUN_ID
            seen.update({path.name: (path.read_text(), path.stat().st_mode & 0o777) for path in secrets.iterdir()} if secrets.is_dir() else {})
            return super().__call__(args, stdin)

    sudo = Looking()
    runner, _ = make(tmp_path, definition, sudo=sudo)
    asyncio.run(runner.start(a_reading_run()))
    ((args, stdin),) = sudo.calls
    assert args == ["start", RUN_ID, "30", "yes+read"]
    manifest = json.loads(untar(stdin)["manifest.json"])
    # Each repo under the token that clones it: the run's own never names the read one.
    assert manifest["clone"] == ["sometimeskind/factory"] and manifest["clone_read"] == [HOMELAB]
    assert seen["github-token"] == (GH_TOKEN, 0o600) and seen["github-read-token"] == (READ_TOKEN, 0o600)
    # Gone once the start returned, and in nothing that is kept or handed over.
    secrets = tmp_path / "runtime" / "runs" / RUN_ID
    assert sorted(path.name for path in secrets.iterdir()) == ["board-token"]
    record = (tmp_path / "state" / "runs" / f"{RUN_ID}.json").read_text()
    assert READ_TOKEN not in record and READ_TOKEN.encode() not in stdin and READ_TOKEN not in " ".join(args)
    # The renewal is of the run's own token alone: the read token is used once, at the setup.
    assert json.loads(record)["github_token"]["repositories"] == ["sometimeskind/factory"]


def test_a_run_without_a_read_token_starts_as_it_did(tmp_path, definition):
    _, sudo, _ = started(tmp_path, definition)
    ((args, stdin),) = sudo.calls
    assert args[3] == "yes" and "clone_read" not in json.loads(untar(stdin)["manifest.json"])


@pytest.mark.parametrize(
    ("permissions", "allowed"),
    [({"contents": "write", "workflows": "write"}, True), ({"contents": "write"}, None), ({"contents": "write", "workflows": "read"}, None)],
    ids=["granted", "not-granted", "read-only"],
)
def test_the_manifest_allows_workflows_only_when_github_granted_them(tmp_path, definition, permissions, allowed):
    """homelab#4109: git_work.py withholds .github/workflows/ without the key."""
    sudo = FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo)
    token = GitHubToken(Secret(GH_TOKEN), "2026-11-26T13:00:00Z", (HOMELAB,), permissions)
    asyncio.run(runner.start(Run(ITEM, RUN_ID, Secret(RUN_TOKEN), Seat("nairobi", "normal"), token, 30)))
    ((_, stdin),) = sudo.calls
    manifest = json.loads(untar(stdin)["manifest.json"])
    assert manifest.get("workflows") is allowed and ("workflows" in manifest) == bool(allowed)


def test_a_start_the_wrapper_refuses_leaves_no_read_token_behind(tmp_path, definition):
    runner, _ = make(tmp_path, definition, sudo=FakeSudo(fail={"start"}))
    with pytest.raises(RunnerError):
        asyncio.run(runner.start(a_reading_run()))
    secrets = tmp_path / "runtime" / "runs" / RUN_ID
    assert not (secrets / "github-read-token").exists() and not (secrets / "github-token").exists()


def test_a_start_hands_the_wrapper_the_run_the_cap_and_the_kit_on_stdin(tmp_path, definition):
    _, sudo, log = started(tmp_path, definition)
    ((args, stdin),) = sudo.calls
    assert args == ["start", RUN_ID, "30", "yes"]
    assert log == [("my_item",)]
    kit = untar(stdin)
    assert json.loads(kit["item.json"]) == ITEM
    assert kit["system-prompt.md"].startswith(b"You check that a merged change is live and healthy.\n\n## This run's limits\n")
    assert {"role/settings.json", "role/skills/look/SKILL.md", "check/result_check.py", "check/git_read.py", "check/result.schema.json"} <= set(kit)
    manifest = json.loads(kit["manifest.json"])
    assert {k: manifest[k] for k in ("run_id", "item_id", "stage", "seat", "seat_type", "cap_minutes", "kubectl", "clone", "definition")} == {
        "run_id": RUN_ID, "item_id": "dck00001", "stage": "deploy-check", "seat": "nairobi", "seat_type": "normal",
        "cap_minutes": 30, "kubectl": True, "clone": [HOMELAB], "definition": "abc1234",
    }
    agent = json.loads(kit["agent.json"])
    assert agent["harness"] == "claude" and agent["argv"][0] == "claude"
    run_dir = f"/var/home/factory/runs/{RUN_ID}"
    assert f"{run_dir}/kit/role" in agent["argv"] and manifest["session_id"] in agent["argv"]


def test_the_system_prompt_ends_with_the_run_s_start_and_time_cap_as_the_manifest_has_them(tmp_path, definition):
    # #3859: a run is told the limits it works under, from the manifest the launcher reads.
    _, sudo, _ = started(tmp_path, definition)
    kit = untar(sudo.calls[0][1])
    manifest = json.loads(kit["manifest.json"])
    role, block = kit["system-prompt.md"].decode().split("\n\n## This run's limits\n", 1)
    assert role == "You check that a merged change is live and healthy."
    assert manifest["cap_minutes"] == 30
    stops = (datetime.fromisoformat(manifest["started_at"]) + timedelta(minutes=30)).isoformat(timespec="seconds")
    assert f"\n- Started: {manifest['started_at']}\n" in block
    assert f"\n- Time cap: 30 minutes. The run is stopped at {stops} at the earliest" in block
    assert "`date -u`" in block and "Ticket points" not in block


def test_the_limits_need_a_start_and_a_cap_and_follow_the_role_after_one_blank_line():
    assert runner_module.limits({"run_id": RUN_ID}) == ""
    assert runner_module.limits({"started_at": "not a time", "cap_minutes": 30}) == ""
    assert runner_module.system_prompt(b"Role.\n", {"run_id": RUN_ID}) == b"Role.\n"
    manifest = {"started_at": "2026-12-16T04:00:00+00:00", "cap_minutes": 180, "ticket_points_cap": 30, "ticket_points_used": 12}
    text = runner_module.system_prompt(b"Role.", manifest).decode()
    assert text.startswith("Role.\n\n## This run's limits\n\n") and text.endswith("\n")
    assert "\n- Started: 2026-12-16T04:00:00+00:00\n" in text
    assert "\n- Time cap: 180 minutes. The run is stopped at 2026-12-16T07:00:00+00:00 at the earliest" in text
    assert "\n- Ticket points cap: 30 points of the 5-hour usage window" in text
    assert "\n- Ticket points used: 12, by this ticket's earlier runs." in text


def test_a_deploy_check_gets_the_bumps_it_names_beside_its_own_in_its_item(tmp_path, definition):
    # #3413: the earlier bumps whose check is still open, from the tick's read.
    earlier = ({"repo": HOMELAB, "number": 70, "merge_sha": "d" * 40},)
    sudo = FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo)
    asyncio.run(runner.start(dataclasses.replace(a_run(), alongside=earlier)))
    item = json.loads(untar(sudo.calls[0][1])["item.json"])
    assert item == {**ITEM, "alongside": [{"repo": HOMELAB, "number": 70, "merge_sha": "d" * 40}]}


def waited_on(item_id, kind, key, closed_at):
    """An operator item of the reconciler's that a deploy check waited on, marked Done."""
    return {"id": item_id, "kind": kind, "key": key, "open": False, "resolution": "done", "closed_at": closed_at, "fields": {"kind": kind}}


def test_a_deploy_check_gets_the_time_each_operator_item_it_waited_on_was_marked_done(tmp_path, definition):
    # homelab#4833: a part live by the operator's Done is dated from it, not from the run's start.
    item = {**ITEM, "fields": {**ITEM["fields"], "hand_applied": ["hetzner"]}}
    waited = [
        waited_on("man00001", "manual", "bootstrap:homelab:77", "2026-11-26T10:30:00+00:00"),
        waited_on("tfa00001", "terraform-apply", "apply:homelab:77:hetzner", "2026-11-26T09:00:00+00:00"),
    ]
    dones = asyncio.run(pull_requests.operator_dones(FakeBoard(), waited, item))
    sudo = FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo, item=item)
    asyncio.run(runner.start(dataclasses.replace(a_run(), item=item, operator_done=tuple(dones))))
    assert json.loads(untar(sudo.calls[0][1])["item.json"]) == {
        **item,
        "operator_done": [
            {"part": "hetzner", "done_at": "2026-11-26T09:00:00+00:00"},
            {"part": "pilot", "done_at": "2026-11-26T10:30:00+00:00"},
        ],
    }


def test_the_board_token_stays_with_core_and_the_github_token_file_is_gone_after_the_start(tmp_path, definition):
    seen = {}

    class Watching(FakeSudo):
        def __call__(self, args, stdin):
            # What PID 1 reads as the unit starts: the file is there during the call.
            seen["github"] = (tmp_path / "runtime" / "runs" / RUN_ID / "github-token").read_text()
            return super().__call__(args, stdin)

    started(tmp_path, definition, sudo=Watching())
    secrets = tmp_path / "runtime" / "runs" / RUN_ID
    assert seen["github"] == GH_TOKEN and not (secrets / "github-token").exists()
    token = secrets / "board-token"
    assert token.read_text() == RUN_TOKEN and stat.S_IMODE(token.stat().st_mode) == 0o600
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o700


def test_no_token_is_in_the_kit_the_wrapper_s_arguments_or_the_record(tmp_path, definition):
    _, sudo, _ = started(tmp_path, definition)
    ((args, stdin),) = sudo.calls
    record = (tmp_path / "state" / "runs" / f"{RUN_ID}.json").read_bytes()
    for token in (RUN_TOKEN, GH_TOKEN):
        assert token.encode() not in stdin and token not in " ".join(args) and token.encode() not in record


def test_the_record_is_the_manifest_a_cleanup_reads(tmp_path, definition):
    started(tmp_path, definition)
    record = json.loads((tmp_path / "state" / "runs" / f"{RUN_ID}.json").read_text())
    assert (record["run_id"], record["item_id"], record["seat"], record["stage"]) == (RUN_ID, "dck00001", "nairobi", "deploy-check")
    assert datetime.fromisoformat(record["started_at"]).tzinfo is not None and "handled" not in record


def test_a_stage_that_gets_no_issue_files_has_no_issues_directory(tmp_path, definition):
    _, sudo, _ = started(tmp_path, definition)
    assert not [name for name in untar(sudo.calls[0][1]) if name.startswith("issues")]


def test_the_issue_files_are_read_for_the_listed_item_and_packed(tmp_path, definition):
    asked = []

    def issue_files(item):
        asked.append(item)
        return {"issues/3001.md": b"# the issue\n"}

    _, sudo, _ = started(tmp_path, definition, issue_files=issue_files)
    assert asked == [ITEM]
    assert untar(sudo.calls[0][1])["issues/3001.md"] == b"# the issue\n"


def test_no_issue_is_an_empty_directory_not_a_missing_one(tmp_path, definition):
    _, sudo, _ = started(tmp_path, definition, issue_files=lambda item: {})
    with tarfile.open(fileobj=io.BytesIO(sudo.calls[0][1])) as archive:
        assert [member.isdir() for member in archive.getmembers() if member.name == "issues"] == [True]


@pytest.mark.parametrize("name", ["issues/../item.json", "item.json", "issues/x.md", "issues/1.md/x"])
def test_an_issue_file_can_t_replace_another_file_of_the_kit(tmp_path, definition, name):
    with pytest.raises(RunnerError, match="is not an issue's file"):
        started(tmp_path, definition, issue_files=lambda item: {name: b"x"})


def test_issue_files_that_can_t_be_read_fail_the_start_before_anything_is_kept(tmp_path, definition):
    def issue_files(item):
        raise RuntimeError("gh issue view 7: no such issue")

    sudo = FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo, issue_files=issue_files)
    with pytest.raises(RuntimeError, match="gh issue view 7"):
        asyncio.run(runner.start(a_run()))
    assert sudo.calls == [] and not runner.has_runs()
    assert not (tmp_path / "runtime" / "runs" / RUN_ID).exists()


def test_a_stage_without_a_github_token_starts_without_a_credential(tmp_path, definition):
    sudo = FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo)
    asyncio.run(runner.start(a_run(github=False)))
    assert sudo.calls[0][0] == ["start", RUN_ID, "30", "no"]
    assert json.loads(untar(sudo.calls[0][1])["manifest.json"])["clone"] == []


def test_a_wrapper_that_refuses_leaves_no_record_and_no_token(tmp_path, definition):
    runner, _ = make(tmp_path, definition, sudo=FakeSudo(fail={"start"}))
    with pytest.raises(RunnerError, match="refused"):
        asyncio.run(runner.start(a_run()))
    assert runner.records() == [] and not (tmp_path / "runtime" / "runs" / RUN_ID).exists()


def test_a_stage_without_a_role_is_not_started(tmp_path, definition):
    shutil.rmtree(definition / "roles")
    sudo = FakeSudo()
    runner, log = make(tmp_path, definition, sudo=sudo)
    with pytest.raises(RunnerError, match="AGENTS.md"):
        asyncio.run(runner.start(a_run()))
    assert sudo.calls == [] and log == []


def test_a_role_with_a_symlink_is_not_packed(tmp_path, definition):
    (definition / "roles" / "deploy-check" / "leak").symlink_to("/etc/hostname")
    runner, _ = make(tmp_path, definition)
    with pytest.raises(RunnerError, match="symlink"):
        asyncio.run(runner.start(a_run()))


def test_my_item_must_answer_the_claimed_item(tmp_path, definition):
    sudo = FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo, item={**ITEM, "id": "other001"})
    with pytest.raises(RunnerError, match="other001"):
        asyncio.run(runner.start(a_run()))
    assert sudo.calls == []


def test_a_run_id_of_another_stage_is_refused(tmp_path, definition):
    runner, _ = make(tmp_path, definition)
    with pytest.raises(RunnerError, match="not a run ID"):
        asyncio.run(runner.start(dataclasses.replace(a_run(), run_id="assess-20261126T120000Z-abc123")))


# --- the result schema, from the board at the start (homelab#4166) ---


def served_schema(**board):
    """The deploy-check schema as a board at another commit serves it."""
    schema = copy.deepcopy(result_schema("deploy-check"))
    schema["board"] |= board
    return schema


def test_the_kit_s_schema_is_the_one_the_board_served_for_the_run_s_stage_and_the_record_keeps_it(tmp_path, definition):
    served = served_schema(commit="d" * 40)
    schemas = FakeSchemas(served={"deploy-check": served})
    _, sudo, _ = started(tmp_path, definition, schemas=schemas)
    assert schemas.asked == ["deploy-check"]
    kit = untar(sudo.calls[0][1])
    assert json.loads(kit["check/result.schema.json"]) == served
    # The run's own check reads it as it reads any schema file.
    (tmp_path / "result.schema.json").write_bytes(kit["check/result.schema.json"])
    assert result_check.check(HEALTHY, result_check.load_schema(tmp_path / "result.schema.json")) == []
    record = json.loads((tmp_path / "state" / "runs" / f"{RUN_ID}.json").read_text())
    assert record["result_schema"] == served
    # The run reads the kit's copy, not the record: the manifest has no schema.
    assert "result_schema" not in json.loads(kit["manifest.json"])


def test_a_board_that_refuses_the_schema_stops_the_start_before_anything_is_kept(tmp_path, definition):
    sudo = FakeSudo()
    schemas = FakeSchemas(refuse="Error calling tool 'result_schemas': Server returned an error response")
    runner, _ = make(tmp_path, definition, sudo=sudo, schemas=schemas)
    with pytest.raises(RuntimeError, match="result_schemas"):
        asyncio.run(runner.start(a_run()))
    # The dispatcher releases the claim as start-failed, as for any failed start.
    assert schemas.asked == ["deploy-check"] and sudo.calls == [] and not runner.has_runs()
    assert not (tmp_path / "runtime" / "runs" / RUN_ID).exists()


@pytest.mark.parametrize(
    ("served", "said"),
    [
        (result_schema("review"), "the review stage's schema, not the deploy-check stage's"),
        ({"close": None}, "not a stage's schema"),
        ([], "not a stage's schema"),
    ],
    ids=["another-stage", "no-stage", "not-an-object"],
)
def test_an_answer_that_is_not_the_stage_s_schema_stops_the_start(tmp_path, definition, served, said):
    sudo = FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo, schemas=FakeSchemas(served={"deploy-check": served}))
    with pytest.raises(result_check.SchemaError, match=said):
        asyncio.run(runner.start(a_run()))
    assert sudo.calls == [] and not runner.has_runs()


def test_a_schema_with_a_keyword_the_check_does_not_know_stops_the_start(tmp_path, definition):
    served = served_schema()
    served["close"]["properties"]["summary"]["if"] = {}
    sudo = FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo, schemas=FakeSchemas(served={"deploy-check": served}))
    with pytest.raises(result_check.SchemaError, match="if"):
        asyncio.run(runner.start(a_run()))
    assert sudo.calls == []


def test_a_runner_with_no_board_for_the_schema_starts_nothing(tmp_path, definition):
    sudo = FakeSudo()
    runner = SystemdRunner(
        config(), state_dir=tmp_path / "state", runtime_dir=tmp_path / "runtime", definition_dir=definition,
        open_board=lambda token: FakeRunBoard([], ITEM), sudo=sudo, show=lambda run_id: RUNNING,
    )
    with pytest.raises(RunnerError, match="no board to read the deploy-check stage's result schema"):
        asyncio.run(runner.start(a_run()))
    assert sudo.calls == []


def test_the_check_before_the_submit_uses_the_recorded_schema_and_fetches_none(tmp_path, definition, capsys):
    # The schema the run was given allows no summary over five characters; the board's now
    # (the fixture) would take HEALTHY. The run is held to the copy in its kit.
    tight = served_schema()
    tight["close"]["properties"]["summary"]["maxLength"] = 5
    schemas = FakeSchemas(served={"deploy-check": tight})
    sudo = FakeSudo({"result.json": HEALTHY, "harness.tail": harness_tail()})
    runner, log = make(tmp_path, definition, sudo=sudo, schemas=schemas)
    asyncio.run(runner.start(a_run()))
    queue = FakeDispatcher()
    assert asyncio.run(runner.finish(queue)) == 0
    out = capsys.readouterr().out
    assert run_line(out)["outcome"] == "invalid" and "/close/summary: at most 5 characters" in out
    assert log == [("my_item",)] and queue.releases == [("dck00001", "result-refused")]
    # Asked once, at the start: neither the runner nor the dispatcher's board was asked again.
    assert schemas.asked == ["deploy-check"] and queue.schemas_asked == []


def test_a_record_with_no_schema_fails_its_check_and_the_board_is_not_asked(tmp_path, definition, capsys):
    # As any bad record: the check raises before the submit, and the record is kept.
    sudo = FakeSudo({"result.json": HEALTHY, "harness.tail": harness_tail()})
    schemas = FakeSchemas()
    runner, log = make(tmp_path, definition, sudo=sudo, schemas=schemas)
    asyncio.run(runner.start(a_run()))
    path = tmp_path / "state" / "runs" / f"{RUN_ID}.json"
    record = json.loads(path.read_text())
    del record["result_schema"]
    path.write_text(json.dumps(record))
    queue = FakeDispatcher()
    assert asyncio.run(runner.finish(queue)) == 1
    out = capsys.readouterr().out
    assert f"SchemaError: the result schema of {RUN_ID}: not a stage's schema" in out and "event=run " not in out
    assert log == [("my_item",)] and queue.releases == [] and len(runner.records()) == 1
    # Asked once, at the start: neither the runner nor the dispatcher's board was asked again.
    assert schemas.asked == ["deploy-check"] and queue.schemas_asked == []


# --- the end ---


def finished(tmp_path, definition, collected, *, state=EXITED, refuse=None, release_fails=False, remove_fails=False, refuse_collect=False):
    """Start a run, then one tick's finish with the unit in `state`."""
    sudo = FakeSudo(collected, fail={"remove"} if remove_fails else (), refuse_collect=refuse_collect)
    runner, _, log = started(tmp_path, definition, sudo=sudo, state=state, refuse=refuse)
    queue = FakeDispatcher(fail=release_fails)
    status = asyncio.run(runner.finish(queue))
    return status, runner, sudo, log, queue


def run_line(out):
    (line,) = [line for line in out.splitlines() if line.startswith("event=run ")]
    return dict(part.split("=", 1) for part in line.split())


def test_what_a_run_wanted_is_on_its_run_line_without_the_why(tmp_path, definition, capsys):
    wants = [
        {"capability": "metrics", "effect": "blocked", "why": "the alert's history"},
        {"capability": "web", "effect": "slower", "why": "the upstream changelog"},
    ]
    result = {"close": HEALTHY["close"] | {"wanted": wants}}
    status, _, _, log, _ = finished(tmp_path, definition, {"result.json": result, "harness.tail": harness_tail()})
    assert status == 0 and log[1:] == [("close_my_item", result["close"])]
    out = capsys.readouterr().out
    assert run_line(out)["wanted"] == "metrics:blocked,web:slower" and "history" not in out
    # A run that lacked nothing has no such field.
    assert runner_module._wanted(HEALTHY) == "" and runner_module._wanted({"release": {"reason": "not-live"}}) == ""


def test_what_cost_a_run_is_on_its_run_line_without_where_or_why(tmp_path, definition, capsys):
    """homelab#3907: `friction=<kind>:<cost>,…`, words off the board's lists only. `where`
    and `why` are free text and the line is unquoted, so they stay on the board."""
    friction = [
        {"kind": "flaky", "where": "the ci workflow, its test job", "cost": "minutes", "why": "one test passed on a second push"},
        {"kind": "misleading", "where": "docs/how-it-works.md, the runner section", "cost": "wrong-turn", "why": "it named a path that moved"},
    ]
    result = {"close": HEALTHY["close"] | {"friction": friction}}
    status, _, _, log, _ = finished(tmp_path, definition, {"result.json": result, "harness.tail": harness_tail()})
    assert status == 0 and log[1:] == [("close_my_item", result["close"])]
    out = capsys.readouterr().out
    assert run_line(out)["friction"] == "flaky:minutes,misleading:wrong-turn"
    assert not [said for said in ("its test job", "how-it-works.md", "second push", "path that moved") if said in out]


def test_a_close_with_no_friction_has_no_friction_on_its_run_line(tmp_path, definition, capsys):
    status, _, _, _, _ = finished(tmp_path, definition, {"result.json": HEALTHY, "harness.tail": harness_tail()})
    assert status == 0 and "friction" not in run_line(capsys.readouterr().out)
    empty = {"close": HEALTHY["close"] | {"friction": []}}
    assert runner_module._friction(HEALTHY) == "" and runner_module._friction(empty) == ""
    assert runner_module._friction({"release": {"reason": "not-live"}}) == ""


def test_a_running_unit_is_left_alone(tmp_path, definition):
    status, runner, sudo, log, _ = finished(tmp_path, definition, {}, state=RUNNING)
    assert status == 0 and sudo.commands() == ["start"] and log == [("my_item",)] and len(runner.records()) == 1


def test_a_close_is_submitted_with_the_run_s_token_then_cleaned_up(tmp_path, definition, capsys):
    tail = harness_tail()
    status, runner, sudo, log, queue = finished(tmp_path, definition, {"result.json": HEALTHY, "harness.tail": tail})
    assert status == 0 and log[1:] == [("close_my_item", HEALTHY["close"])] and queue.releases == []
    assert sudo.commands() == ["start", "collect", "out", "remove"]
    assert runner.records() == [] and not runner.has_runs() and not (tmp_path / "runtime" / "runs" / RUN_ID).exists()
    fields = run_line(capsys.readouterr().out)
    assert (fields["outcome"], fields["item"], fields["seat"], fields["harness"], fields["cost_usd"]) == ("closed", "dck00001", "nairobi", "finished", "0.31")


def test_the_run_line_carries_the_token_split_and_a_dash_for_a_count_not_said(tmp_path, definition, capsys):
    usage = {"input_tokens": 120, "output_tokens": 3400, "cache_read_input_tokens": 98000}
    tail = harness_tail(usage=usage)
    status, *_ = finished(tmp_path, definition, {"result.json": HEALTHY, "harness.tail": tail})
    assert status == 0
    fields = run_line(capsys.readouterr().out)
    assert (fields["tokens_in"], fields["tokens_out"], fields["cache_read"], fields["cache_write"]) == ("120", "3400", "98000", "-")
    # Not a ticket's run: no ticket totals.
    assert "ticket_tokens_in" not in fields


def test_the_run_line_carries_the_windows_before_the_start_and_at_the_end(tmp_path, definition, capsys):
    at = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    asked = []

    def probe(now):
        asked.append(now)
        return usage.Reading(0.36, 0.31, None, now)

    sudo = FakeSudo({"result.json": HEALTHY, "harness.tail": harness_tail()})
    runner, _ = make(tmp_path, definition, sudo=sudo, usage_probe=probe)
    asyncio.run(runner.start(dataclasses.replace(a_run(), usage=usage.Reading(0.33, 0.3, None, at))))
    # The reading is in the runner's record and not in the kit the run reads.
    with tarfile.open(fileobj=io.BytesIO(sudo.calls[0][1])) as archive:
        manifest = json.load(archive.extractfile("manifest.json"))
    assert "usage_start" in runner.records()[0] and "usage_start" not in manifest
    assert asyncio.run(runner.finish(FakeDispatcher())) == 0
    fields = run_line(capsys.readouterr().out)
    assert (fields["w5_start"], fields["w5_end"], fields["w7_start"], fields["w7_end"]) == ("33", "36", "30", "31")
    # The end's reading is stored: it is what a closed gate rests on for the next minutes.
    assert len(asked) == 1 and usage.load(tmp_path / "state" / "usage.json").five_hour == 0.36


FIVE_HOUR_RESETS = datetime(2099, 1, 1, 12, 0, tzinfo=UTC)
WEEK_RESETS = datetime(2099, 1, 5, 0, 0, tzinfo=UTC)


def run_with_windows(tmp_path, definition):
    """A run started at 33 and 30 points and collected at 36 and 31, in windows that reset
    long after the test."""
    sudo = FakeSudo({"result.json": HEALTHY, "harness.tail": harness_tail()})

    def probe(now):
        return usage.Reading(0.36, 0.31, FIVE_HOUR_RESETS, now, WEEK_RESETS)

    runner, _ = make(tmp_path, definition, sudo=sudo, usage_probe=probe)
    start = usage.Reading(0.33, 0.3, FIVE_HOUR_RESETS, datetime(2026, 11, 26, 12, 0, tzinfo=UTC), WEEK_RESETS)
    asyncio.run(runner.start(dataclasses.replace(a_run(), usage=start)))
    return runner


def test_a_collected_run_adds_its_points_to_the_factory_s_own_ledger(tmp_path, definition, capsys):
    # #3753: the run's deltas, in the windows of the end reading, for the own-share gate.
    path = tmp_path / "state" / "own-usage.json"
    usage.store_own(path, usage.Own(usage.Spent(10, FIVE_HOUR_RESETS), usage.Spent(20, WEEK_RESETS)))
    runner = run_with_windows(tmp_path, definition)
    assert asyncio.run(runner.finish(FakeDispatcher())) == 0
    assert usage.load_own(path) == usage.Own(usage.Spent(13, FIVE_HOUR_RESETS), usage.Spent(21, WEEK_RESETS))
    fields = run_line(capsys.readouterr().out)
    assert (fields["own_w5"], fields["own_w7"]) == ("13", "21")


def test_a_ledger_that_can_t_be_read_is_not_written_over_and_the_run_is_handled(tmp_path, definition, capsys):
    path = tmp_path / "state" / "own-usage.json"
    path.parent.mkdir(parents=True)
    path.write_text("{")
    runner = run_with_windows(tmp_path, definition)
    assert asyncio.run(runner.finish(FakeDispatcher())) == 0
    out = capsys.readouterr().out
    assert path.read_text() == "{" and "own-usage.json not written" in out and runner.records() == []
    assert run_line(out)["w5_end"] == "36" and "own_w5" not in run_line(out)


@pytest.mark.parametrize(
    ("end", "five_hour", "seven_day"),
    [((0.02, 0.13), 2, 13), ((0.36, 0.80), 10, 75), (None, 10, 75)],
    ids=["below-the-ledger", "above-the-ledger", "no-reading"],
)
def test_the_reading_at_a_run_s_end_lowers_a_ledger_above_it(tmp_path, definition, end, five_hour, seven_day):
    # homelab#4281: after an early usage reset, also for a run with no reading before its start.
    path = tmp_path / "state" / "own-usage.json"
    usage.store_own(path, usage.Own(usage.Spent(10, FIVE_HOUR_RESETS), usage.Spent(75, WEEK_RESETS)))

    def probe(now):
        return None if end is None else usage.Reading(end[0], end[1], FIVE_HOUR_RESETS, now, WEEK_RESETS)

    sudo = FakeSudo({"result.json": HEALTHY, "harness.tail": harness_tail()})
    runner, _ = make(tmp_path, definition, sudo=sudo, usage_probe=probe)
    asyncio.run(runner.start(a_run()))
    assert asyncio.run(runner.finish(FakeDispatcher())) == 0
    assert usage.load_own(path) == usage.Own(usage.Spent(five_hour, FIVE_HOUR_RESETS), usage.Spent(seven_day, WEEK_RESETS))


def test_a_reading_that_can_t_be_stored_never_leaves_the_run_unhandled(tmp_path, definition, capsys, monkeypatch):
    sudo = FakeSudo({"result.json": HEALTHY, "harness.tail": harness_tail()})
    runner, _ = make(tmp_path, definition, sudo=sudo, usage_probe=lambda now: usage.Reading(0.36, 0.31, None, now))
    asyncio.run(runner.start(a_run()))

    def full(path, reading):
        raise OSError("No space left on device")

    monkeypatch.setattr(usage, "store", full)
    assert asyncio.run(runner.finish(FakeDispatcher())) == 0
    out = capsys.readouterr().out
    assert run_line(out)["w5_end"] == "36" and "usage.json not written" in out and runner.records() == []


def test_a_run_line_without_readings_has_no_window_fields(tmp_path, definition, capsys):
    finished(tmp_path, definition, {"result.json": HEALTHY, "harness.tail": harness_tail()})
    assert not [name for name in run_line(capsys.readouterr().out) if name.startswith("w")]
    sudo = FakeSudo({"result.json": HEALTHY, "harness.tail": harness_tail()})
    runner, _ = make(tmp_path, definition, sudo=sudo, usage_probe=lambda now: None)
    asyncio.run(runner.start(a_run()))
    asyncio.run(runner.finish(FakeDispatcher()))
    assert not [name for name in run_line(capsys.readouterr().out) if name.startswith("w")]
    assert not (tmp_path / "state" / "usage.json").exists()


def test_the_items_are_created_first_and_a_stuck_close_names_its_decision(tmp_path, definition, capsys):
    status, _, _, log, _ = finished(tmp_path, definition, {"result.json": STUCK, "harness.tail": harness_tail()})
    assert status == 0
    assert log[1:] == [("create_item", "decision", None), ("close_my_item", {**STUCK["close"], "decision": "dec00001"})]
    assert run_line(capsys.readouterr().out)["created"] == "dec00001"


def test_a_release_in_the_result_is_the_run_s_own(tmp_path, definition, capsys):
    release = {"release": {"reason": "not-live", "not_before": "2026-11-26T12:30:00+00:00"}}
    _, _, _, log, queue = finished(tmp_path, definition, {"result.json": release})
    assert log[1:] == [("release_my_item", "not-live", "2026-11-26T12:30:00+00:00")] and queue.releases == []
    assert run_line(capsys.readouterr().out)["outcome"] == "released:not-live"


# --- a deploy check's release the runner refuses (#3657) ---

# homelab as factory.toml has it: two of its hand-applied modules beside the cluster's paths.
HAND_APPLIED_HOMELAB = dataclasses.replace(
    config().repos[0],
    deploy_paths=("kubernetes/", "talos/", "backblaze/", "hetzner/"),
    hand_applied=(("backblaze/", "backblaze"), ("hetzner/", "hetzner")),
)
NOT_LIVE = {"release": {"reason": "not-live", "not_before": "2026-11-26T12:30:00+00:00"}}


def hand_applied_item(*modules):
    """The deploy check the reconciler writes after a hand-applied change's apply items."""
    return {**ITEM, "fields": {**ITEM["fields"], "hand_applied": list(modules)}}


def merge_read(hours, *files, complete=True):
    """GitHub's answer for the PR: merged `hours` before now, changing `files`."""
    merged_at = datetime.now(UTC) - timedelta(hours=hours)
    return lambda repo, number: github.Merge(merged_at, tuple(files), complete)


def release_checked(tmp_path, definition, merge, *, item=ITEM, result=NOT_LIVE, homelab=HAND_APPLIED_HOMELAB):
    """Start a deploy check with `merge` as the PR's read, then finish it with `result`.
    Returns the finish's status, the kit's refusals, the board's calls and the releases."""
    sudo = FakeSudo({"result.json": result, "harness.tail": harness_tail()})
    runner, log = make(tmp_path, definition, sudo=sudo, item=item, pr_merge=merge, repos=(homelab, *config().repos[1:]))
    asyncio.run(runner.start(dataclasses.replace(a_run(), item=item)))
    refused = json.loads(untar(sudo.calls[0][1])["check/release.json"])["refused"]
    queue = FakeDispatcher()
    status = asyncio.run(runner.finish(queue))
    return status, refused, log, queue


def test_a_hand_applied_change_s_release_is_refused_and_never_submitted(tmp_path, definition, capsys):
    # #3657: the six Renovate bumps under backblaze/, hetzner/ and tailscale/ released not-live
    # at every claim after the operator's apply, against the role's step 4.
    merge = merge_read(2, "backblaze/main.tf", "backblaze/.terraform.lock.hcl", "backblaze/README.md")
    status, refused, log, queue = release_checked(tmp_path, definition, merge, item=hand_applied_item("backblaze"))
    assert len(refused) == 1 and "backblaze" in refused[0] and "step 4" in refused[0]
    assert status == 0 and log == [("my_item",)] and queue.releases == [("dck00001", "result-refused")]
    out = capsys.readouterr().out
    assert run_line(out)["outcome"] == "release-refused" and "/release: refused" in out


def test_a_hand_applied_change_s_close_is_still_submitted(tmp_path, definition):
    merge = merge_read(2, "hetzner/main.tf")
    status, refused, log, queue = release_checked(tmp_path, definition, merge, item=hand_applied_item("hetzner"), result=HEALTHY)
    assert refused and status == 0 and log[1:] == [("close_my_item", HEALTHY["close"])] and queue.releases == []


@pytest.mark.parametrize(
    "merge",
    [
        merge_read(2, "backblaze/main.tf", "kubernetes/apps/backblaze-exporter/deployment.yaml"),
        merge_read(2, "backblaze/main.tf", complete=False),
        lambda repo, number: None,
    ],
    ids=["mixed", "over-100-files", "github-did-not-answer"],
)
def test_a_change_with_a_cluster_part_or_unknown_paths_may_still_be_released(tmp_path, definition, capsys, merge):
    # The cluster part is live only once the cluster shows it: that is still released for.
    status, refused, log, queue = release_checked(tmp_path, definition, merge, item=hand_applied_item("backblaze"))
    assert refused == [] and status == 0 and queue.releases == []
    assert log[1:] == [("release_my_item", "not-live", "2026-11-26T12:30:00+00:00")]
    assert run_line(capsys.readouterr().out)["outcome"] == "released:not-live"


# What pilot runs from an installed copy (homelab#4818), by homelab's committed entry.
COMMITTED_HOMELAB = load().repos[0]


@pytest.mark.parametrize(
    ("files", "modules", "said"),
    [
        (("ucore/gh-app-token.sh", "ucore/README.md", "docs/a-note.md"), (), ["pilot"]),
        (("ucore/rooms/room-session.py", "hetzner/main.tf"), ("hetzner",), ["pilot", "hetzner"]),
    ],
    ids=["installed-alone", "beside-a-hand-applied-module"],
)
def test_an_installed_change_s_release_is_refused_and_never_submitted(tmp_path, definition, capsys, files, modules, said):
    item = hand_applied_item(*modules) if modules else ITEM
    status, refused, log, queue = release_checked(tmp_path, definition, merge_read(2, *files), item=item, homelab=COMMITTED_HOMELAB)
    assert len(refused) == 1 and "step 4" in refused[0] and all(name in refused[0] for name in said)
    assert status == 0 and log == [("my_item",)] and queue.releases == [("dck00001", "result-refused")]
    assert run_line(capsys.readouterr().out)["outcome"] == "release-refused"


@pytest.mark.parametrize(
    "merge",
    [
        merge_read(2, "ucore/gh-app-token.sh", "kubernetes/apps/x/deployment.yaml"),
        # Its item did not name the module, so no apply item's Done stands behind that part.
        merge_read(2, "ucore/gh-app-token.sh", "talos/variables.tf"),
        merge_read(2, "ucore/gh-app-token.sh", complete=False),
        merge_read(2, "ucore/README.md", "kubernetes/apps/x/deployment.yaml"),
    ],
    ids=["mixed", "beside-talos", "over-100-files", "markdown-alone"],
)
def test_an_installed_change_with_another_part_may_still_be_released(tmp_path, definition, merge):
    status, refused, log, queue = release_checked(tmp_path, definition, merge, homelab=COMMITTED_HOMELAB)
    assert refused == [] and status == 0 and queue.releases == []
    assert log[1:] == [("release_my_item", "not-live", "2026-11-26T12:30:00+00:00")]


@pytest.mark.parametrize(("hours", "released"), [(23, True), (25, False)], ids=["under-24h", "over-24h"])
def test_a_release_a_day_after_the_merge_is_refused(tmp_path, definition, capsys, hours, released):
    status, refused, log, queue = release_checked(tmp_path, definition, merge_read(hours, "kubernetes/apps/x/deployment.yaml"))
    assert status == 0 and bool(refused) is not released
    if released:
        assert log[1:] == [("release_my_item", "not-live", "2026-11-26T12:30:00+00:00")] and queue.releases == []
    else:
        assert "24 hours" in refused[0] and "stuck" in refused[0]
        assert log == [("my_item",)] and queue.releases == [("dck00001", "result-refused")]
        assert run_line(capsys.readouterr().out)["outcome"] == "release-refused"


def test_only_a_deploy_check_s_kit_has_the_release_refusals(tmp_path, definition):
    _, sudo, _ = started(tmp_path / "check", definition)
    assert json.loads(untar(sudo.calls[0][1])["check/release.json"]) == {"refused": []}
    sudo, _, _ = assess(tmp_path / "assess", definition)
    assert "check/release.json" not in untar(sudo.calls[0][1])


def test_a_result_that_does_not_check_is_not_submitted_and_the_claim_is_released(tmp_path, definition, capsys):
    bad = {"close": {**HEALTHY["close"], "verdict": "fine"}}
    status, _, _, log, queue = finished(tmp_path, definition, {"result.json": bad})
    out = capsys.readouterr().out
    assert log == [("my_item",)] and queue.releases == [("dck00001", "result-refused")]
    assert run_line(out)["outcome"] == "invalid" and "/close/verdict: unknown field" in out
    assert finished_cleanly(tmp_path, status)


def finished_cleanly(tmp_path, status):
    return status == 0 and not list((tmp_path / "state" / "runs").glob("*.json"))


def test_a_result_the_board_refuses_ends_the_run_and_the_claim_is_released(tmp_path, definition, capsys):
    status, _, _, log, queue = finished(tmp_path, definition, {"result.json": STUCK}, refuse="close_my_item")
    out = capsys.readouterr().out
    assert [call[0] for call in log] == ["my_item", "create_item", "close_my_item"]
    assert queue.releases == [("dck00001", "result-refused")]
    fields = run_line(out)
    # The decision item made before the refused close is named, so it can be found.
    assert (fields["outcome"], fields["released"], fields["created"]) == ("refused", "result-refused", "dec00001")
    assert "the board refused the result" in out and "closed and cannot be changed" in out
    assert finished_cleanly(tmp_path, status)


REVIEW_RUN = "review-20261126T120000Z-abc123"
REVIEW_ITEM = {
    "id": "rvw00001",
    "kind": "review",
    "urgent": False,
    "subject": f"pr {HOMELAB}#88",
    "fields": {"kind": "review", "repo": HOMELAB, "number": 88, "head_sha": "a" * 40},
}
REVIEW_CLOSE = {
    "verdict": "block",
    "block": "escalate",
    "summary": "The change has no test.",
    "checks": [{"check": name, "outcome": "pass"} for name in ("scope", "done-when", "test", "quoted-data")],
    "comment": 4242,
}


def pydantic_error(loc, msg, kind):
    return [f"result.{loc}", f"  {msg} [type={kind}, input_value=..., input_type=dict]", f"    For further information visit https://errors.pydantic.dev/2.14/v/{kind}"]


# The board checks a close against the union of every stage's result, and pydantic lists the
# errors branch by branch, deploy-check's first, whatever the run's stage (#3396).
UNION_REFUSAL = "\n".join(
    [
        "Error calling tool 'close_my_item': 9 validation errors for call[close_my_item]",
        *pydantic_error("DeployCheckResult.outcome", "Field required", "missing"),
        *pydantic_error("DeployCheckResult.evidence", "Field required", "missing"),
        *pydantic_error("DeployCheckResult.verdict", "Extra inputs are not permitted", "extra_forbidden"),
        *pydantic_error("DeployCheckResult.checks", "Extra inputs are not permitted", "extra_forbidden"),
        *pydantic_error("DeployCheckResult.comment", "Extra inputs are not permitted", "extra_forbidden"),
        *pydantic_error("ReviewResult", "Value error, an escalate block needs a decision", "value_error"),
        *pydantic_error("WorkResult.outcome", "Field required", "missing"),
        *pydantic_error("WorkResult.verdict", "Extra inputs are not permitted", "extra_forbidden"),
        *pydantic_error("AssessResult.rubric", "Field required", "missing"),
    ]
)


def refused_error(out, run_id):
    """The text of the run's `the board refused the result` line."""
    (error,) = [json.loads(line.split(" error=", 1)[1]) for line in out.splitlines() if line.startswith("event=error ") and "the board refused the result" in line]
    assert error.startswith(f"run {run_id}: the board refused the result: ")
    return error


def review_role(definition):
    """A fixture role for review, beside the deploy-check one."""
    role = definition / "roles" / "review"
    role.mkdir()
    (role / "AGENTS.md").write_text("You review a pull request.\n")
    (role / "settings.json").write_text(json.dumps({"model": "sonnet", "permissions": {"deny": ["WebFetch"]}}))


ANSWERED = {"id": "dec00001", "summary": "Which of two readings?", "options": ["As built", "As the issue words it"],
            "resolution": "answered", "result": {"option": "As built"}}


def test_a_review_after_an_answered_decision_gets_the_decision_in_its_item(tmp_path, definition):
    # #3746: the decision the head's escalate block wrote, as the tick read it at the start.
    review_role(definition)
    sudo = FakeSudo()
    runner = SystemdRunner(
        config(), state_dir=tmp_path / "state", runtime_dir=tmp_path / "runtime", definition_dir=definition,
        open_board=lambda token: FakeRunBoard([], REVIEW_ITEM), sudo=sudo, show=lambda run_id: RUNNING, sha="abc1234",
        result_schemas=FakeSchemas(),
    )
    run = Run(REVIEW_ITEM, REVIEW_RUN, Secret(RUN_TOKEN), Seat("dublin", "normal"), None, 40, decision=ANSWERED)
    asyncio.run(runner.start(run))
    assert json.loads(untar(sudo.calls[0][1])["item.json"]) == {**REVIEW_ITEM, "decision": ANSWERED}


def test_any_other_review_s_item_is_as_the_board_answered(tmp_path, definition):
    review_role(definition)
    sudo = FakeSudo()
    runner = SystemdRunner(
        config(), state_dir=tmp_path / "state", runtime_dir=tmp_path / "runtime", definition_dir=definition,
        open_board=lambda token: FakeRunBoard([], REVIEW_ITEM), sudo=sudo, show=lambda run_id: RUNNING, sha="abc1234",
        result_schemas=FakeSchemas(),
    )
    asyncio.run(runner.start(Run(REVIEW_ITEM, REVIEW_RUN, Secret(RUN_TOKEN), Seat("dublin", "normal"), None, 40)))
    assert json.loads(untar(sudo.calls[0][1])["item.json"]) == REVIEW_ITEM


def test_a_refused_review_close_logs_the_review_result_s_errors(tmp_path, definition, capsys):
    review_role(definition)
    log = []
    runner = SystemdRunner(
        config(),
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=definition,
        open_board=lambda token: FakeRunBoard(log, REVIEW_ITEM, "close_my_item", said=UNION_REFUSAL),
        sudo=FakeSudo({"result.json": {"close": REVIEW_CLOSE}, "harness.tail": harness_tail()}),
        show=lambda run_id: EXITED,
        sha="abc1234",
        result_schemas=FakeSchemas(),
    )
    asyncio.run(runner.start(Run(REVIEW_ITEM, REVIEW_RUN, Secret(RUN_TOKEN), Seat("dublin", "normal"), None, 40)))
    queue = FakeDispatcher()
    asyncio.run(runner.finish(queue))
    out = capsys.readouterr().out
    assert run_line(out)["outcome"] == "refused" and queue.releases == [("rvw00001", "result-refused")]
    error = refused_error(out, REVIEW_RUN)
    # The review's own branch says why; the other branches' errors are not the run's.
    assert "result.ReviewResult" in error and "an escalate block needs a decision" in error
    assert "DeployCheckResult" not in error and "WorkResult" not in error and "AssessResult" not in error
    # The message's first line stays: it names the tool and the count.
    assert "Error calling tool 'close_my_item': 9 validation errors" in error


def test_a_refusal_that_names_no_branch_of_the_stage_keeps_its_first_thousand_characters(tmp_path, definition, capsys):
    said = "Error calling tool 'close_my_item': " + "x" * 1500
    runner, _ = make(tmp_path, definition, sudo=FakeSudo({"result.json": STUCK}))
    runner._open_board = lambda token: FakeRunBoard([], ITEM, "close_my_item", said=said)
    asyncio.run(runner.start(a_run()))
    asyncio.run(runner.finish(FakeDispatcher()))
    error = refused_error(capsys.readouterr().out, RUN_ID)
    assert error.endswith("RuntimeError: " + said[: 1000 - len("RuntimeError: ")])


def test_a_long_refusal_of_the_stage_s_branch_is_cut_at_a_thousand_characters():
    said = "\n".join(["2 validation errors", *pydantic_error("ReviewResult.summary", "y" * 1200, "string_too_long")])
    kept = runner_module._refusal(said, "ReviewResult")
    assert len(kept) == 1000 and kept.startswith("2 validation errors\nresult.ReviewResult.summary\n")


def test_a_stopped_unit_is_released_as_stopped(tmp_path, definition, capsys):
    status, _, _, log, queue = finished(tmp_path, definition, {"result.json": HEALTHY}, state=GONE)
    assert queue.releases == [("dck00001", "stopped")] and log == [("my_item",)]
    assert run_line(capsys.readouterr().out)["outcome"] == "stopped" and finished_cleanly(tmp_path, status)


def test_a_run_that_hit_its_cap_is_left_to_expire(tmp_path, definition, capsys):
    status, _, sudo, log, queue = finished(tmp_path, definition, {}, state=TIMEOUT)
    assert queue.releases == [] and log == [("my_item",)]
    assert run_line(capsys.readouterr().out)["outcome"] == "cap" and finished_cleanly(tmp_path, status)
    # Decided by systemd's word alone: nothing the run left is read, so a run can't turn its
    # cap (an expiry, which counts) into a release.
    assert sudo.commands() == ["start", "remove"]


@pytest.mark.parametrize("state", [FAILED, EXITED])
def test_a_run_with_no_result_is_released_at_once_and_counts(tmp_path, definition, capsys, state):
    # 2026-11-27: a run that finished without a result held its seat for 40 minutes.
    status, _, _, log, queue = finished(tmp_path, definition, {"harness.tail": harness_tail()}, state=state)
    fields = run_line(capsys.readouterr().out)
    assert queue.releases == [("dck00001", "result-refused")]
    assert (fields["outcome"], fields["released"]) == ("no-result", "result-refused")
    # Nothing was submitted with the run's token.
    assert [call[0] for call in log] == ["my_item"]
    assert finished_cleanly(tmp_path, status)


DEAD_BASH = [("Bash", True)] * 3


def hollow_run(tmp_path, definition, stream, collected=None, fail=()):
    """A `-p` run whose whole stream is `stream`, through one tick's finish."""
    files = {"result.json": HEALTHY, "harness.tail": harness_tail()} if collected is None else collected
    sudo = FakeSudo(files, fail=fail, stream=stream)
    runner, _, log = started(tmp_path, definition, sudo=sudo)
    queue = FakeDispatcher()
    assert finished_cleanly(tmp_path, asyncio.run(runner.finish(queue)))
    return log, queue


@pytest.mark.parametrize("collected", [None, {"harness.tail": harness_tail()}], ids=["a-result", "no-result"])
def test_a_run_whose_every_tool_call_failed_is_hollow_and_nothing_is_submitted(tmp_path, definition, capsys, collected):
    # homelab#3483: a run with a dead Bash (2026-11-27) ended `success` and closed its item.
    log, queue = hollow_run(tmp_path, definition, tool_stream(*DEAD_BASH), collected)
    out = capsys.readouterr().out
    fields = run_line(out)
    assert (fields["outcome"], fields["released"], fields["dead_tools"]) == ("hollow", "result-refused", "Bash")
    assert (fields["tool_calls"], fields["tool_errors"]) == ("3", "3")
    assert log == [("my_item",)] and queue.releases == [("dck00001", "result-refused")]
    # The board's record says it too, and nothing of the stream's text is logged.
    assert queue.reports[0]["outcome"] == "hollow" and "made up" not in out


def test_one_dead_tool_makes_a_run_hollow_when_the_others_worked(tmp_path, definition, capsys):
    # The 2026-11-27 shape: Bash dead, and the result written with a Write that worked.
    log, queue = hollow_run(tmp_path, definition, tool_stream(("Read", False), *DEAD_BASH, ("Write", False)))
    fields = run_line(capsys.readouterr().out)
    assert (fields["outcome"], fields["dead_tools"]) == ("hollow", "Bash")
    assert (fields["tool_calls"], fields["tool_errors"]) == ("5", "3")
    assert log == [("my_item",)] and queue.releases == [("dck00001", "result-refused")]


@pytest.mark.parametrize(
    ("calls", "errors"),
    [
        # A single success among many failures: the tool works.
        ([("Bash", True)] * 9 + [("Bash", False)], "9"),
        # Two failures are a session's ordinary course, also when they are all there was.
        ([("Bash", True)] * 2, "2"),
        ([("Bash", False)] * 4 + [("Read", True)] * 2, "2"),
        # No tool failed three times, though three calls did.
        ([("Bash", True)] * 2 + [("Read", True), ("Write", False)], "3"),
    ],
)
def test_a_run_that_failed_some_calls_is_submitted(tmp_path, definition, capsys, calls, errors):
    log, queue = hollow_run(tmp_path, definition, tool_stream(*calls))
    fields = run_line(capsys.readouterr().out)
    assert (fields["outcome"], fields["tool_errors"], fields["tool_calls"]) == ("closed", errors, str(len(calls)))
    assert "dead_tools" not in fields and queue.releases == [] and log[1:] == [("close_my_item", HEALTHY["close"])]


@pytest.mark.parametrize("tool", ["mcp__gateway__request_action", "mcp__gateway__web-fetch"])
def test_a_run_whose_every_ask_at_the_tool_gateway_failed_is_submitted(tmp_path, definition, capsys, tool):
    # homelab#4576: a gateway that is down, or whose tools the run never got, costs no result.
    log, queue = hollow_run(tmp_path, definition, tool_stream(*[(tool, True)] * 4, ("Write", False)))
    fields = run_line(capsys.readouterr().out)
    assert (fields["outcome"], fields["tool_errors"], fields["tool_calls"]) == ("closed", "4", "5")
    assert "dead_tools" not in fields and queue.releases == [] and log[1:] == [("close_my_item", HEALTHY["close"])]


def test_a_dead_tool_beside_a_failing_gateway_still_makes_a_run_hollow(tmp_path, definition, capsys):
    calls = [("mcp__gateway__request_action", True)] * 3
    log, queue = hollow_run(tmp_path, definition, tool_stream(*calls, *DEAD_BASH, ("Write", False)))
    fields = run_line(capsys.readouterr().out)
    assert (fields["outcome"], fields["dead_tools"]) == ("hollow", "Bash")
    assert log == [("my_item",)] and queue.releases == [("dck00001", "result-refused")]


def test_the_calls_are_counted_over_the_whole_stream_not_its_tail(tmp_path, definition, capsys):
    # The last calls all failed, and an early one did not: only the whole stream shows it.
    stream = tool_stream(("Bash", False), *[("Bash", True)] * 400)
    assert len(stream) > 64 * 1024
    tail = {"result.json": HEALTHY, "harness.tail": stream[-64 * 1024:]}
    hollow_run(tmp_path, definition, stream, tail)
    fields = run_line(capsys.readouterr().out)
    assert (fields["outcome"], fields["tool_calls"], fields["tool_errors"]) == ("closed", "401", "400")


def test_a_run_whose_stream_can_t_be_read_is_submitted_without_the_counts(tmp_path, definition, capsys):
    log, queue = hollow_run(tmp_path, definition, b"", fail={"out"})
    out = capsys.readouterr().out
    fields = run_line(out)
    assert (fields["outcome"], fields["tool_calls"], fields["tool_errors"]) == ("closed", "-", "-")
    assert "its tool calls not counted" in out and queue.releases == [] and log[1:] == [("close_my_item", HEALTHY["close"])]


def test_a_usage_limit_end_with_no_result_is_that_and_not_hollow(tmp_path, definition, capsys):
    tail = harness_tail(is_error=True, result="Claude AI usage limit reached")
    _, queue = hollow_run(tmp_path, definition, tool_stream(*DEAD_BASH), {"harness.tail": tail})
    assert run_line(capsys.readouterr().out)["outcome"] == "usage-limit" and queue.releases == [("dck00001", "usage-limit")]


def test_a_setup_marker_the_run_wrote_is_not_believed(tmp_path, definition, capsys):
    # Finding 4: the runner read setup.json, which the agent could write, and released the
    # claim as start-failed (uncounted). A failed setup now fails the start itself.
    tail = harness_tail(is_error=True, result="API Error: 500", terminal_reason="api_error")
    status, _, _, _, queue = finished(tmp_path, definition, {"setup.json": {"failed": "kubeconfig"}, "harness.tail": tail}, state=FAILED)
    # No result either: released as a refused result, which counts.
    assert queue.releases == [("dck00001", "result-refused")] and run_line(capsys.readouterr().out)["outcome"] == "no-result"
    assert finished_cleanly(tmp_path, status)


@pytest.mark.parametrize("collected", ["refused", "oversized", "not-a-tar"])
def test_a_collect_that_can_t_be_taken_is_released_and_the_run_removed(tmp_path, definition, capsys, collected):
    # Finding 5: an oversized collect raised, and the run was never submitted or removed.
    if collected == "refused":
        status, _, sudo, _, queue = finished(tmp_path, definition, {}, refuse_collect=True)
    else:
        data = b"\0" * (runner_module.COLLECT_MAX_BYTES + 1) if collected == "oversized" else b"not a tar" * 100
        status, _, sudo, _, queue = finished(tmp_path, definition, data)
    out = capsys.readouterr().out
    fields = run_line(out)
    assert (fields["outcome"], fields["released"]) == ("collect-refused", "result-refused") and queue.releases == [("dck00001", "result-refused")]
    assert sudo.commands() == ["start", "collect", "remove"] and finished_cleanly(tmp_path, status)


def test_a_wrapper_that_refuses_what_the_run_left_is_told_apart_from_a_failure(monkeypatch):
    answers = {}

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, answers["rc"], b"", b"factory-run: it says why\n")

    monkeypatch.setattr(runner_module.subprocess, "run", run)
    answers["rc"] = 3
    with pytest.raises(CollectRefused, match="it says why"):
        runner_module.sudo_wrapper(["collect", RUN_ID], None)
    # Any other failure of collect, or exit 3 of another command, is tried again next tick.
    for args, rc in ((["collect", RUN_ID], 2), (["remove", RUN_ID], 3)):
        answers["rc"] = rc
        with pytest.raises(RunnerError) as raised:
            runner_module.sudo_wrapper(args, None)
        assert not isinstance(raised.value, CollectRefused)


def test_what_the_harness_printed_can_t_forge_a_log_line(tmp_path, definition, capsys):
    forged = "x\nevent=run run=other outcome=closed released=no"
    tail = harness_tail(is_error=True, result="API Error", terminal_reason=forged)
    finished(tmp_path, definition, {"harness.tail": tail}, state=FAILED)
    out = capsys.readouterr().out
    fields = run_line(out)
    assert fields["outcome"] == "no-result" and " " not in fields["harness"] and "outcome=closed" not in out


def test_a_usage_limit_writes_the_flag_the_dispatcher_backs_off_on(tmp_path, definition, capsys):
    tail = harness_tail(is_error=True, result="Claude AI usage limit reached|1764172800")
    _, _, _, _, queue = finished(tmp_path, definition, {"harness.tail": tail}, state=FAILED)
    assert queue.releases == [("dck00001", "usage-limit")]
    assert run_line(capsys.readouterr().out)["outcome"] == "usage-limit"
    now = datetime.now(UTC)
    gates = dispatcher.read_gates(config(), tmp_path / "state", tmp_path / "runtime", now)
    assert gates.usage_backoff
    later = dispatcher.read_gates(config(), tmp_path / "state", tmp_path / "runtime", now + timedelta(minutes=61))
    assert not later.usage_backoff


def test_one_item_can_close_the_usage_gate_once_a_day(tmp_path, definition, capsys):
    # A usage-limit end is the agent's own text. A second one of the same item is released
    # as `usage-limit-repeat` (the board counts it toward the decision, homelab#3272) and
    # does not pause the factory again.
    tail = harness_tail(is_error=True, result="Claude AI usage limit reached|1764172800")
    flag = tmp_path / "state" / dispatcher.USAGE_LIMIT_FLAG
    _, _, _, _, queue = finished(tmp_path, definition, {"harness.tail": tail}, state=FAILED)
    # The believed end is released as `usage-limit`, which the board counts nowhere; the
    # disbelieved one after it counts, so the item's next failure writes the decision (the
    # security property: a run can't keep the item going by claiming a limit).
    assert queue.releases == [("dck00001", "usage-limit")]
    written = flag.stat().st_mtime
    capsys.readouterr()
    _, _, _, _, queue = finished(tmp_path, definition, {"harness.tail": tail}, state=FAILED)
    fields = run_line(capsys.readouterr().out)
    assert (fields["outcome"], fields["released"]) == ("usage-limit-repeat", "usage-limit-repeat")
    assert queue.releases == [("dck00001", "usage-limit-repeat")]
    assert flag.stat().st_mtime == written
    # A day later it is believed again.
    ends = tmp_path / "state" / runner_module.USAGE_LIMIT_ENDS
    day_ago = (datetime.now(UTC) - timedelta(days=1, seconds=1)).isoformat()
    ends.write_text(json.dumps({"dck00001": day_ago}))
    _, _, _, _, queue = finished(tmp_path, definition, {"harness.tail": tail}, state=FAILED)
    assert queue.releases == [("dck00001", "usage-limit")]


def test_two_items_taking_turns_can_t_keep_the_usage_gate_closed(tmp_path, definition):
    # The flag held only the last item, so A, B, A, B were each believed every time.
    runner, _ = make(tmp_path, definition)
    assert [runner._usage_limit(item) for item in ("A", "B", "A", "B")] == [True, True, False, False]


def test_few_items_can_close_the_usage_gate_only_so_often_a_day(tmp_path, definition):
    runner, _ = make(tmp_path, definition)
    cap = runner_module.USAGE_LIMIT_DAILY_MAX
    flag = tmp_path / "state" / dispatcher.USAGE_LIMIT_FLAG
    assert all(runner._usage_limit(f"item{n:04d}") for n in range(cap))
    written = flag.stat().st_mtime_ns
    assert not runner._usage_limit("another1") and flag.stat().st_mtime_ns == written
    # The ends of a day ago no longer count, and are pruned from the history.
    ends = tmp_path / "state" / runner_module.USAGE_LIMIT_ENDS
    day_ago = (datetime.now(UTC) - timedelta(days=1, seconds=1)).isoformat()
    ends.write_text(json.dumps(dict.fromkeys(json.loads(ends.read_text()), day_ago)))
    assert runner._usage_limit("another1") and list(json.loads(ends.read_text())) == ["another1"]


@pytest.mark.parametrize("text", ["not json", "[1, 2]", '{"A": 5}', '{"A": "yesterday"}', '{"A": "2026-11-26T12:00:00"}'])
def test_a_usage_limit_history_that_can_t_be_read_is_none(tmp_path, definition, text):
    runner, _ = make(tmp_path, definition)
    ends = tmp_path / "state" / runner_module.USAGE_LIMIT_ENDS
    ends.parent.mkdir(parents=True)
    ends.write_text(text)
    assert runner._usage_limit("A")
    assert list(json.loads(ends.read_text())) == ["A"]
    assert dispatcher.read_gates(config(), tmp_path / "state", tmp_path / "runtime", datetime.now(UTC)).usage_backoff


def test_a_result_written_before_the_usage_limit_is_still_submitted(tmp_path, definition):
    tail = harness_tail(is_error=True, result="You've hit your limit")
    _, _, _, log, queue = finished(tmp_path, definition, {"result.json": HEALTHY, "harness.tail": tail})
    assert log[1][0] == "close_my_item" and queue.releases == []
    assert (tmp_path / "state" / dispatcher.USAGE_LIMIT_FLAG).exists()


def test_a_release_the_board_refuses_is_logged_and_the_run_still_cleaned_up(tmp_path, definition, capsys):
    status, _, _, _, _ = finished(tmp_path, definition, {}, state=GONE, release_fails=True)
    out = capsys.readouterr().out
    assert run_line(out)["released"] == "no" and "release dck00001: Error calling tool 'release'" in out
    assert finished_cleanly(tmp_path, status)


def test_a_cleanup_that_fails_is_tried_again_without_submitting_twice(tmp_path, definition, capsys):
    status, runner, sudo, log, _ = finished(tmp_path, definition, {"result.json": HEALTHY}, remove_fails=True)
    assert status == 1 and runner.records()[0]["handled"] == "closed"
    sudo.fail.clear()
    assert asyncio.run(runner.finish(FakeDispatcher())) == 0
    assert [call[0] for call in log].count("close_my_item") == 1 and sudo.commands()[-1] == "remove"
    assert runner.records() == []


def test_a_board_token_lost_to_a_reboot_releases_the_claim(tmp_path, definition, capsys):
    runner, _, _ = started(tmp_path, definition, sudo=FakeSudo({"result.json": HEALTHY}))
    shutil.rmtree(tmp_path / "runtime")
    queue = FakeDispatcher()
    assert asyncio.run(runner.finish(queue)) == 0
    out = capsys.readouterr().out
    # Not the result's fault: an interruption, released as `stopped`, which does not count.
    assert queue.releases == [("dck00001", "stopped")] and "board token is gone" in out
    assert run_line(out)["outcome"] == "token-gone"


def test_no_token_reaches_the_log(tmp_path, definition, capsys):
    finished(tmp_path, definition, {"result.json": STUCK}, refuse="close_my_item")
    out = capsys.readouterr().out
    assert RUN_TOKEN not in out and GH_TOKEN not in out


def test_a_record_that_is_not_a_run_s_is_reported_and_skipped(tmp_path, definition, capsys):
    runner, _ = make(tmp_path, definition)
    (tmp_path / "state" / "runs").mkdir(parents=True)
    (tmp_path / "state" / "runs" / "junk.json").write_text('{"run_id": "../../etc"}')
    assert runner.records() == [] and "junk.json is not a run's record" in capsys.readouterr().out


def test_the_kit_has_mode_600_files_so_factory_s_umask_keeps_them_private(tmp_path, definition):
    _, sudo, _ = started(tmp_path, definition)
    with tarfile.open(fileobj=io.BytesIO(sudo.calls[0][1])) as archive:
        modes = {m.mode for m in archive.getmembers() if m.isfile()}
    assert modes == {0o600}
    assert os.environ.get("GH_TOKEN") != GH_TOKEN


# --- an assess run: the board's two tools, reached through the runner ---


def assess(tmp_path, definition, collected=None, *, work_note=None, refuse=None, issue_items=None, pr_merge=None, item=ASSESS_ITEM):
    """Start an assess run and, with `collected`, finish it."""
    role = definition / "roles" / "assess"
    role.mkdir()
    (role / "AGENTS.md").write_text("You assess one issue.\n")
    (role / "settings.json").write_text(json.dumps({"model": "sonnet", "permissions": {"deny": ["WebFetch"]}}))
    log, sudo = [], FakeSudo(collected or {})
    runner = SystemdRunner(
        config(),
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=definition,
        open_board=lambda token: FakeRunBoard(log, item, refuse, work_note, issue_items=issue_items),
        sudo=sudo,
        show=lambda run_id: EXITED,
        sha="abc1234",
        result_schemas=FakeSchemas(),
        **({} if pr_merge is None else {"pr_merge": pr_merge}),
    )
    asyncio.run(runner.start(Run(item, ASSESS_RUN, Secret(RUN_TOKEN), Seat("lisbon", "normal"), None, 40)))
    queue = FakeDispatcher()
    if collected is not None:
        asyncio.run(runner.finish(queue))
    return sudo, log, queue


def test_an_assess_run_s_kit_has_the_items_about_its_issue_and_no_other_stage_s_has(tmp_path, definition):
    sudo, log, _ = assess(tmp_path, definition)
    assert log == [("my_item",), ("my_issue_items",)]
    assert json.loads(untar(sudo.calls[0][1])["issue-items.json"]) == ISSUE_ITEMS
    _, other, log = started(tmp_path / "other", definition)
    assert log == [("my_item",)] and "issue-items.json" not in untar(other.calls[0][1])


# --- an assess run's probes (#3680) ---

PROBE = {"source": "prometheus", "query": "up", "expect": {"type": "compare", "op": "==", "value": 1}}
LOKI_PROBE = {"source": "loki", "query": '{namespace="widgets"}', "reason": "the widgets' errors", "expect": {"type": "none"}}


def work_item(item_id, closed_at, rows, pr=None, is_open=False):
    item = {"id": item_id, "kind": "work", "open": is_open, "fields": {"kind": "work", "repo": HOMELAB, "done_when": rows}}
    if not is_open:
        item |= {"closed_at": closed_at, "result": {"outcome": "ready", **({"pr": pr} if pr else {})}}
    return item


def issue_items(*items):
    return {"subject": f"issue {HOMELAB}#3001", "items": [{"id": "dec00009", "kind": "decision", "open": False}, *items], "more": False}


def test_an_assess_run_s_kit_has_the_probes_of_the_latest_closed_work_item_with_its_merge(tmp_path, definition):
    older = work_item("wrk00001", "2026-12-01T10:00:00+00:00", [{"item": "1", "kind": "probe", "probe": LOKI_PROBE}], {"repo": HOMELAB, "number": 70})
    latest = work_item("wrk00002", "2026-12-08T10:00:00+00:00", [
        {"item": "1", "kind": "ci", "probe": None},
        {"item": "2", "kind": "probe", "probe": PROBE},
        {"item": "3", "kind": "probe", "probe": LOKI_PROBE},
        {"item": "4", "kind": "operator"},
    ], {"repo": HOMELAB, "number": 71})
    still_open = work_item("wrk00003", None, [{"item": "9", "kind": "probe", "probe": PROBE}], is_open=True)
    asked = []

    def merge(repo, number):
        asked.append((repo, number))
        return github.Merge(datetime(2026, 12, 8, 9, 30, tzinfo=UTC), ("factory/x.py",), True)

    # Listed out of closing order: the one closed last is taken.
    sudo, _, _ = assess(tmp_path, definition, issue_items=issue_items(latest, older, still_open), pr_merge=merge)
    kit = untar(sudo.calls[0][1])
    assert json.loads(kit["probes.json"]) == {
        "pr": {"repo": HOMELAB, "number": 71},
        "merged_at": "2026-12-08T09:30:00+00:00",
        "probes": [{"item": "2", "probe": PROBE}, {"item": "3", "probe": LOKI_PROBE}],
    }
    assert asked == [(HOMELAB, 71)]
    # The launcher's step writes the results; the kit never carries them.
    assert "probe-results.json" not in kit


@pytest.mark.parametrize(
    "items",
    [
        (),
        # The latest closed work item has no probe row: an older item's are not taken.
        (work_item("wrk00001", "2026-12-01T10:00:00+00:00", [{"item": "1", "kind": "probe", "probe": PROBE}]),
         work_item("wrk00002", "2026-12-08T10:00:00+00:00", [{"item": "1", "kind": "ci", "probe": None}])),
        # An open work item is not a closed one.
        (work_item("wrk00003", None, [{"item": "1", "kind": "probe", "probe": PROBE}], is_open=True),),
    ],
    ids=["no-work-item", "latest-has-no-probe", "only-open"],
)
def test_an_assess_run_without_probes_gets_no_probes_file(tmp_path, definition, items):
    sudo, _, _ = assess(tmp_path, definition, issue_items=issue_items(*items), pr_merge=lambda repo, number: pytest.fail("no read"))
    assert "probes.json" not in untar(sudo.calls[0][1])


@pytest.mark.parametrize("pr", [None, {"repo": HOMELAB, "number": 71}], ids=["no-pr", "not-merged"])
def test_a_merge_time_github_does_not_give_is_none_and_the_probes_still_go(tmp_path, definition, pr):
    latest = work_item("wrk00002", "2026-12-08T10:00:00+00:00", [{"item": "2", "kind": "probe", "probe": PROBE}], pr)
    sudo, _, _ = assess(tmp_path, definition, issue_items=issue_items(latest), pr_merge=lambda repo, number: None)
    probes = json.loads(untar(sudo.calls[0][1])["probes.json"])
    assert probes == {"pr": pr, "merged_at": None, "probes": [{"item": "2", "probe": PROBE}]}


# --- a plan run (homelab#4078): the items about its issue, and no probe ---

PLAN_RUN = "plan-20261218T120000Z-abc123"
PLAN_ITEM = {
    "id": "pln00001",
    "kind": "plan",
    "urgent": False,
    "subject": f"issue {HOMELAB}#3001",
    "input_hash": "a" * 64,
    "fields": {"kind": "plan", "issue": {"repo": HOMELAB, "number": 3001}},
}


def plan(tmp_path, definition, *, issue_items=None):
    """Start a plan run on a fixture role, so these tests don't depend on the committed one."""
    role = definition / "roles" / "plan"
    role.mkdir()
    (role / "AGENTS.md").write_text("You plan one issue.\n")
    (role / "settings.json").write_text(json.dumps({"model": "claude-opus-5-5", "permissions": {"deny": ["WebFetch"]}}))
    log, sudo = [], FakeSudo()
    stage = Stage("plan", 60, (Seat("bern", "normal"),), kubectl=True)
    runner = SystemdRunner(
        config(stages={**STAGES, "plan": stage}),
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=definition,
        open_board=lambda token: FakeRunBoard(log, PLAN_ITEM, issue_items=issue_items),
        sudo=sudo,
        show=lambda run_id: EXITED,
        sha="abc1234",
        pr_merge=lambda repo, number: pytest.fail("a plan run reads no merge: it runs no probe"),
        result_schemas=FakeSchemas(),
    )
    asyncio.run(runner.start(Run(PLAN_ITEM, PLAN_RUN, Secret(RUN_TOKEN), Seat("bern", "normal"), None, 60)))
    return sudo, log


def test_a_plan_run_s_kit_has_the_items_about_its_issue(tmp_path, definition):
    assert runner_module.RUN_ID.fullmatch(PLAN_RUN)
    sudo, log = plan(tmp_path, definition)
    assert log == [("my_item",), ("my_issue_items",)]
    kit = untar(sudo.calls[0][1])
    assert json.loads(kit["issue-items.json"]) == ISSUE_ITEMS
    assert json.loads(kit["manifest.json"])["stage"] == "plan"
    assert sudo.calls[0][0] == ["start", PLAN_RUN, "60", "no"]


def test_a_plan_run_gets_no_probes_whatever_its_issue_s_work_items_carry(tmp_path, definition):
    latest = work_item("wrk00002", "2026-12-08T10:00:00+00:00", [{"item": "2", "kind": "probe", "probe": PROBE}], {"repo": HOMELAB, "number": 71})
    sudo, _ = plan(tmp_path, definition, issue_items=issue_items(latest))
    kit = untar(sudo.calls[0][1])
    assert "probes.json" not in kit and json.loads(kit["issue-items.json"])["items"][-1]["id"] == "wrk00002"


def test_the_work_item_is_written_first_and_the_close_names_it(tmp_path, definition, capsys):
    result = {"close": {**ASSESS_CLOSE, "outcome": "work"}, "work": WORK}
    _, log, queue = assess(tmp_path, definition, {"result.json": result})
    # The work item takes the close's done-when rows, without where each stands.
    rows = [{"item": "1"}]
    assert log[2:] == [("write_work_item", {**WORK, "done_when": rows}), ("close_my_item", {**result["close"], "work": "wrk00001"})]
    fields = run_line(capsys.readouterr().out)
    assert (fields["outcome"], fields["created"]) == ("closed", "wrk00001") and queue.releases == []


# A pull request that nothing moves (homelab#3662).
ORPHANED_ITEM = {
    "id": "ass00001",
    "kind": "assess",
    "urgent": False,
    "subject": f"pr {HOMELAB}#3561",
    "reasons": ["orphaned"],
    "fields": {"kind": "assess", "issue": None, "pr": {"repo": HOMELAB, "number": 3561}, "note": "Nothing moves it."},
}
CONTINUATION = {"head_sha": "a" * 40, "cause": "conflict"}


def test_a_continuation_is_written_before_the_close_that_names_it(tmp_path, definition, capsys):
    result = {"close": {**ASSESS_CLOSE, "done_when": [], "outcome": "work"}, "continuation": CONTINUATION}
    _, log, queue = assess(tmp_path, definition, {"result.json": result}, item=ORPHANED_ITEM)
    assert log[-2:] == [("write_continuation_item", CONTINUATION), ("close_my_item", {**result["close"], "work": "wrk00001"})]
    fields = run_line(capsys.readouterr().out)
    assert (fields["outcome"], fields["created"]) == ("closed", "wrk00001") and queue.releases == []


def test_an_open_continuation_of_another_s_ends_the_run_before_the_close(tmp_path, definition, capsys):
    result = {"close": {**ASSESS_CLOSE, "done_when": [], "outcome": "work"}, "continuation": CONTINUATION}
    _, log, queue = assess(tmp_path, definition, {"result.json": result}, item=ORPHANED_ITEM, work_note="A work item is open for this PR already.")
    assert log[-1][0] == "write_continuation_item" and queue.releases == [("ass00001", "result-refused")]
    assert "is open for the pull request already" in capsys.readouterr().out


def test_the_work_item_carries_each_done_when_item_s_kind_and_probe(tmp_path, definition):
    probe = {"source": "prometheus", "query": "up", "expect": {"type": "compare", "op": "==", "value": 1}}
    done_when = [
        {"item": "1", "kind": "probe", "probe": probe, "state": "unmet", "evidence": "the PR"},
        {"item": "2", "kind": "ci", "probe": None, "state": "unmet", "evidence": "the PR"},
    ]
    result = {"close": {**ASSESS_CLOSE, "done_when": done_when, "outcome": "work"}, "work": WORK}
    _, log, _ = assess(tmp_path, definition, {"result.json": result})
    rows = [{"item": "1", "kind": "probe", "probe": probe}, {"item": "2", "kind": "ci", "probe": None}]
    assert log[2] == ("write_work_item", {**WORK, "done_when": rows})


def test_an_assess_close_lists_every_item_created_for_it(tmp_path, definition, capsys):
    creates = [{"item": DECISION, "as": "items"}, {"item": DECISION, "key": "second", "as": "items"}]
    result = {"close": {**ASSESS_CLOSE, "outcome": "operator"}, "create": creates}
    _, log, _ = assess(tmp_path, definition, {"result.json": result})
    assert log[2:] == [
        ("create_item", "decision", None),
        ("create_item", "decision", "second"),
        ("close_my_item", {**result["close"], "items": ["dec00001", "dec00002"]}),
    ]
    assert run_line(capsys.readouterr().out)["created"] == "dec00001,dec00002"


def test_a_session_is_created_after_the_step_it_waits_on(tmp_path, definition):
    step = {
        "kind": "manual", "ticket": DECISION["ticket"], "summary": "Make the key.", "machine": "browser",
        "steps": {"repo": "sometimeskind/homelab", "path": "docs/key.md", "heading": "Make the key"},
    }
    session = {"kind": "session", "ticket": DECISION["ticket"], "summary": "Use the key.", "prompt": "Go on with #3001."}
    fact = {"type": "comment-done"}
    creates = [{"item": step, "as": "items"}, {"item": step, "as": "items"}, {"item": session, "as": "items", "after": [1], "closes_on": fact}]
    result = {"close": {**ASSESS_CLOSE, "outcome": "plan"}, "create": creates}
    _, log, _ = assess(tmp_path, definition, {"result.json": result})
    assert log[2:] == [
        ("create_item", "manual", None),
        ("create_item", "manual", None),
        ("create_item", "session", None, ["dec00002"], fact),
        ("close_my_item", {**result["close"], "items": ["dec00001", "dec00002", "dec00003"]}),
    ]


# An alert-born item (#3700): the Alertmanager hook's key, no issue.
PAGE = "alert:ca2ed1b4e034fa33"
ALERT_ITEM = {
    "id": "ass00001",
    "kind": "assess",
    "urgent": True,
    "key": PAGE,
    "subject": "alert ca2ed1b4e034fa33",
    "fields": {"kind": "assess", "issue": None, "pr": None, "note": None,
               "alert": {"group_key": "{}:{}", "labels": {"alertname": "WallTabletChargerPlugUnavailable", "severity": "warning"}}},
}
# What the run writes for the operator on a page: no issue to name.
PAGE_DECISION = {**DECISION, "ticket": None}


def test_an_alert_born_run_s_operator_items_get_a_key_from_the_page_s(tmp_path, definition):
    # No ticket and no key was refused by the board twice a page (`nbndphjs`, `cpjskxmh`).
    # The page's own key is the held item's, open while the run holds it, so not that one.
    creates = [{"item": PAGE_DECISION, "as": "items"}, {"item": PAGE_DECISION, "key": PAGE, "as": "items"}]
    result = {"close": {**ASSESS_CLOSE, "outcome": "operator"}, "create": creates}
    _, log, queue = assess(tmp_path, definition, {"result.json": result}, item=ALERT_ITEM)
    assert log[2:] == [
        ("create_item", "decision", f"{PAGE}:operator"),
        ("create_item", "decision", f"{PAGE}:operator-2"),
        ("close_my_item", {**result["close"], "items": ["dec00001", "dec00002"]}),
    ]
    assert queue.releases == []


def test_an_alert_born_run_keeps_a_ticket_or_a_key_it_gave(tmp_path, definition):
    creates = [{"item": DECISION, "as": "items"}, {"item": PAGE_DECISION, "key": "finding:plug", "as": "items"}]
    result = {"close": {**ASSESS_CLOSE, "outcome": "operator"}, "create": creates}
    _, log, _ = assess(tmp_path, definition, {"result.json": result}, item=ALERT_ITEM)
    assert log[2:4] == [("create_item", "decision", None), ("create_item", "decision", "finding:plug")]


def test_an_issue_s_run_gets_no_key_from_a_page(tmp_path, definition):
    keyed = {**ASSESS_ITEM, "key": "some-key"}
    result = {"close": {**ASSESS_CLOSE, "outcome": "operator"}, "create": [{"item": DECISION, "as": "items"}]}
    _, log, _ = assess(tmp_path, definition, {"result.json": result}, item=keyed)
    assert log[2] == ("create_item", "decision", None)


# A bug a run saw in passing (homelab#3983): the closed item's friction entry, no issue, no
# pull request and no alert. Chunk 5 of homelab#3579 writes it; nothing does yet.
BUG_SEEN_ITEM = {
    "id": "ass00002",
    "kind": "assess",
    "urgent": False,
    # As the board shows it: an item about a bug seen has no subject, its key names it.
    "subject": None,
    "key": "bug-seen:wrk00042:1",
    "fields": {
        "kind": "assess", "issue": None, "pr": None, "alert": None, "note": None, "reasons": ["bug-seen"],
        "bug_seen": {
            "item": "wrk00042", "stage": "work", "subject": f"issue {HOMELAB}#3001",
            "kind": "bug-seen", "where": "factory/orchestrator/runner.py", "cost": "minutes", "why": "A pointer and a why.",
        },
    },
}
NOT_APPLICABLE = [{"check": check["check"], "outcome": "not-applicable"} for check in RUBRIC]


def test_a_bug_seen_item_reaches_the_role_s_kit_and_its_none_close_checks(tmp_path, definition, capsys):
    """homelab#3983: the item goes into `item.json` as the board gave it, and the close the
    role's section asks for (`none`, no done-when, every rubric check `not-applicable`) passes
    the kit's own result check and is closed on the board."""
    result = {"close": {"outcome": "none", "summary": "Filed #3300 for the bug wrk00042 saw.", "done_when": [], "rubric": NOT_APPLICABLE}}
    sudo, log, queue = assess(tmp_path, definition, {"result.json": result}, item=BUG_SEEN_ITEM)
    kit = untar(sudo.calls[0][1])
    assert json.loads(kit["item.json"]) == BUG_SEEN_ITEM and "issues" not in kit
    # The board refuses my_issue_items on an item with no subject (homelab#4143): not asked.
    assert "issue-items.json" not in kit
    (tmp_path / "result.schema.json").write_bytes(kit["check/result.schema.json"])
    assert result_check.check(result, result_check.load_schema(tmp_path / "result.schema.json")) == []
    assert log[:1] == [("my_item",)]
    assert log[1:] == [("close_my_item", result["close"])] and queue.releases == []
    assert run_line(capsys.readouterr().out)["outcome"] == "closed"


def test_a_bug_seen_run_s_operator_items_get_a_key_from_the_entry_s_item(tmp_path, definition):
    # No ticket and no key is refused by the board, as on a page: the closed item names it.
    creates = [{"item": PAGE_DECISION, "as": "items"}, {"item": PAGE_DECISION, "as": "items"}]
    result = {"close": {**ASSESS_CLOSE, "done_when": [], "rubric": NOT_APPLICABLE, "outcome": "operator"}, "create": creates}
    _, log, _ = assess(tmp_path, definition, {"result.json": result}, item=BUG_SEEN_ITEM)
    assert log[1:3] == [("create_item", "decision", "bug-seen:wrk00042:1:operator"), ("create_item", "decision", "bug-seen:wrk00042:1:operator-2")]
    # With no key from the board, the closed item names it.
    assert runner_module.page_key({**BUG_SEEN_ITEM, "key": None}) == "bug-seen:wrk00042"
    # A key the board gave the item is the one used.
    assert runner_module.page_key({**BUG_SEEN_ITEM, "key": "bug-seen:abc"}) == "bug-seen:abc"
    assert runner_module.page_key({**BUG_SEEN_ITEM, "key": None, "fields": {**BUG_SEEN_ITEM["fields"], "bug_seen": {"item": "not an id"}}}) is None
    assert runner_module.page_key(ASSESS_ITEM) is None and runner_module.page_key(ALERT_ITEM) == PAGE


def test_another_run_s_open_work_item_ends_the_run_before_anything_is_created(tmp_path, definition, capsys):
    result = {"close": {**ASSESS_CLOSE, "outcome": "work"}, "work": WORK, "create": [{"item": DECISION}]}
    _, log, queue = assess(tmp_path, definition, {"result.json": result}, work_note="A work item is open for this issue already.")
    out = capsys.readouterr().out
    assert [call[0] for call in log[2:]] == ["write_work_item"] and queue.releases == [("ass00001", "result-refused")]
    assert run_line(out)["outcome"] == "refused" and "is open for the issue already" in out


# --- a claim whose run never started (#3424) ---

LOST_RUN = "work-20261126T120000Z-def456"
# The time in LOST_RUN and RUN_ID: the tick that claimed.
CLAIMED_AT = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


def a_claim(run=LOST_RUN, item="wrk00001", stage="work", seat="oslo"):
    """A running claim as `list_claimable` lists it under `running`."""
    return {"run": run, "item": item, "stage": stage, "seat": seat, "seat_type": "normal", "urgent": False}


def lost(runner, running, after, *, release_fails=False):
    """One tick's look at the board's running claims, `after` past the claim's tick."""
    queue = FakeDispatcher(fail=release_fails)
    held = asyncio.run(runner.release_lost(queue, running, CLAIMED_AT + after))
    return held, queue


def test_a_claim_with_no_record_and_no_unit_past_two_minutes_is_released_as_start_failed(tmp_path, definition, capsys):
    runner, _ = make(tmp_path, definition, state=GONE)
    other = a_claim(run="r1", item="held0001", seat="dublin")
    held, queue = lost(runner, [a_claim(), other], timedelta(minutes=2, seconds=1))
    # The item goes back to the queue, and its seat is free for this tick's decision.
    assert queue.releases == [("wrk00001", "start-failed")] and held == [other]
    fields = run_line(capsys.readouterr().out)
    assert {key: fields[key] for key in ("run", "item", "stage", "seat", "outcome", "released")} == {
        "run": LOST_RUN, "item": "wrk00001", "stage": "work", "seat": "oslo", "outcome": "released", "released": "start-lost",
    }


def test_a_claim_younger_than_two_minutes_is_left_alone(tmp_path, definition, capsys):
    # A tick could still be starting it: the claim comes before the record.
    runner, _ = make(tmp_path, definition, state=GONE)
    held, queue = lost(runner, [a_claim()], timedelta(minutes=1, seconds=59))
    assert queue.releases == [] and held == [a_claim()] and "event=run" not in capsys.readouterr().out


def test_a_claim_with_a_record_is_left_to_finish(tmp_path, definition, capsys):
    runner, _, _ = started(tmp_path, definition, state=GONE)
    mine = a_claim(run=RUN_ID, item="dck00001", stage="deploy-check", seat="nairobi")
    held, queue = lost(runner, [mine], timedelta(minutes=5))
    assert queue.releases == [] and held == [mine] and len(runner.records()) == 1


@pytest.mark.parametrize("state", [RUNNING, EXITED, FAILED])
def test_a_claim_whose_unit_is_there_is_left_alone(tmp_path, definition, state):
    runner, _ = make(tmp_path, definition, state=state)
    held, queue = lost(runner, [a_claim()], timedelta(minutes=5))
    assert queue.releases == [] and held == [a_claim()]


def test_a_claim_past_its_stage_s_cap_is_left_to_expire(tmp_path, definition):
    # A run that hit its cap is removed with its record, and its claim is left to run out
    # and count: it is older than the cap by then, which a lost start of this tick is not.
    runner, _ = make(tmp_path, definition, state=GONE)
    held, queue = lost(runner, [a_claim()], timedelta(minutes=181))
    assert queue.releases == [] and held == [a_claim()]


def test_the_tick_that_collects_a_capped_run_leaves_its_claim_to_expire(tmp_path, definition, capsys):
    # The unit's cap counts from the end of its setup, a few seconds after the run ID's time,
    # so the tick that collects a capped run may have started just under the cap by the run
    # ID. Its `finish` removes the record and the unit, and the claim is still listed.
    units = {RUN_ID: TIMEOUT}
    runner, _ = make(tmp_path, definition, show=lambda run_id: units[run_id])
    asyncio.run(runner.start(a_run()))
    queue = FakeDispatcher()
    assert asyncio.run(runner.finish(queue)) == 0 and runner.records() == []
    # `factory-run remove` stopped and reset the unit.
    units[RUN_ID] = GONE
    mine = a_claim(run=RUN_ID, item="dck00001", stage="deploy-check", seat="nairobi")
    held = asyncio.run(runner.release_lost(queue, [mine], CLAIMED_AT + timedelta(minutes=29, seconds=59)))
    assert held == [mine] and queue.releases == []
    assert run_line(capsys.readouterr().out)["outcome"] == "cap"


@pytest.mark.parametrize("run", ["r1", "health-20261126T120000Z-abc123", "work-1", f"run:{LOST_RUN}x"])
def test_a_claim_of_a_run_this_runner_does_not_start_is_left_alone(tmp_path, definition, run):
    # A stage with no stage.toml (health, digest) runs from its own timer, with no record here.
    runner, _ = make(tmp_path, definition, state=GONE)
    held, queue = lost(runner, [a_claim(run=run)], timedelta(minutes=5))
    assert queue.releases == [] and held == [a_claim(run=run)]


def test_a_release_the_board_refuses_is_logged_and_the_claim_counted_as_held(tmp_path, definition, capsys):
    runner, _ = make(tmp_path, definition, state=GONE)
    held, _ = lost(runner, [a_claim()], timedelta(minutes=5), release_fails=True)
    out = capsys.readouterr().out
    assert held == [a_claim()] and "event=error" in out and "release wrk00001" in out
    fields = run_line(out)
    assert (fields["run"], fields["outcome"], fields["released"]) == (LOST_RUN, "start-lost", "no")


def test_an_agy_runner_requires_the_roles_agy_settings_and_kit_packs_it(tmp_path, definition):
    role = definition / "roles" / "deploy-check"
    runner = SystemdRunner(
        config(stages=STAGES),
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=definition,
        open_board=lambda token: FakeRunBoard([], ITEM),
        sudo=FakeSudo(),
        show=lambda run_id: EXITED,
        harness=agy,
    )
    with pytest.raises(RunnerError, match="agy-settings.json"):
        runner._role("deploy-check")
    raw = json.dumps({"permissions": {"allow": [], "deny": ["mcp(*)"]}}).encode()
    (role / agy.ROLE_SETTINGS).write_bytes(raw)
    got_role = runner._role("deploy-check")
    assert got_role == role
    schema = result_schema("deploy-check")
    packed = runner_module.kit({"run_id": RUN_ID}, ITEM, {"harness": "agy", "argv": ["agy", "-p", "hi"]}, got_role, schema)
    assert untar(packed)[f"role/{agy.ROLE_SETTINGS}"] == raw
