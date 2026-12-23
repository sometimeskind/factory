"""The renewal of a live run's GitHub token (homelab#3482, runner.py's `renew_tokens`): which
runs get one, that it is minted for what the run's record says its first token had, that it
goes to the wrapper's stdin and nowhere else, and that a failure changes nothing for the run.
The token call, the wrapper and the unit's state are fakes; every token here is made up."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from helpers_factory import HOMELAB, MUSIC
from test_factory_runner import (
    EXITED,
    FAILED,
    GH_TOKEN,
    GONE,
    ITEM,
    RUN_ID,
    RUN_TOKEN,
    RUNNING,
    FakeSudo,
    a_run,
    definition,  # noqa: F401 - the fixture role
    make,
)

from factory.orchestrator.runner import RENEW_RETRY, Run, RunnerError, UnitState
from factory.orchestrator.secret import Secret
from factory.orchestrator.tokens import GitHubToken

NEW_TOKEN = "ghs_r3newedGitHubToken9876543210"
# a_run's token ends at 13:00.
ENDS = datetime(2026, 11, 26, 13, 0, tzinfo=UTC)
OTHER_RUN = "deploy-check-20261126T120100Z-def456"
ACTIVATING = UnitState("loaded", "activating", "start-pre")


def minting(requests, *, fail=None, token=NEW_TOKEN, expires="2026-11-26T13:50:00Z", extra=None, repos=None):
    """GitHub's answer to the token call, narrowed as asked unless told otherwise."""

    def mint(request):
        requests.append(request)
        if fail:
            raise RuntimeError(fail)
        return {
            "token": token,
            "expires_at": expires,
            "permissions": {**request["permissions"], "metadata": "read", **(extra or {})},
            "repositories": [{"full_name": name} for name in (repos or [f"sometimeskind/{n}" for n in request["repositories"]])],
        }

    return mint


def live(tmp_path, definition, **kwargs):  # noqa: F811 - the fixture's value
    """A started run whose unit is running, with the wrapper's calls of the start dropped."""
    sudo = kwargs.pop("sudo", None) or FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo, state=kwargs.pop("state", RUNNING), **kwargs)
    asyncio.run(runner.start(a_run()))
    sudo.calls.clear()
    return runner, sudo


def record_of(tmp_path, run_id=RUN_ID):
    return json.loads((tmp_path / "state" / "runs" / f"{run_id}.json").read_text())


def token_lines(out):
    return [line for line in out.splitlines() if line.startswith("event=token ")]


def test_the_record_keeps_what_the_token_is_and_never_the_token(tmp_path, definition):  # noqa: F811
    live(tmp_path, definition)
    raw = (tmp_path / "state" / "runs" / f"{RUN_ID}.json").read_text()
    assert json.loads(raw)["github_token"] == {
        "expires_at": "2026-11-26T13:00:00Z",
        "repositories": [HOMELAB],
        "permissions": {"contents": "read"},
    }
    assert GH_TOKEN not in raw


def test_a_run_of_a_stage_without_a_token_has_none_to_renew(tmp_path, definition, capsys):  # noqa: F811
    sudo = FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo, state=RUNNING)
    asyncio.run(runner.start(a_run(github=False)))
    sudo.calls.clear()
    requests = []
    asyncio.run(runner.renew_tokens(minting(requests), ENDS + timedelta(hours=1)))
    assert "github_token" not in record_of(tmp_path) and requests == [] and sudo.calls == []
    assert token_lines(capsys.readouterr().out) == []


def test_a_token_that_ends_in_ten_minutes_is_renewed_with_the_same_repos_and_permissions(tmp_path, definition, capsys):  # noqa: F811
    # Done-when 1 of homelab#3482.
    runner, sudo = live(tmp_path, definition)
    requests = []
    asyncio.run(runner.renew_tokens(minting(requests), ENDS - timedelta(minutes=10)))
    assert requests == [{"repositories": ["homelab"], "permissions": {"contents": "read"}}]
    # Where the run reads it: the wrapper's `token` verb, the token on its stdin alone.
    assert sudo.calls == [(["token", RUN_ID], NEW_TOKEN.encode())]
    kept = record_of(tmp_path)["github_token"]
    assert kept["expires_at"] == "2026-11-26T13:50:00Z" and kept["repositories"] == [HOMELAB]
    (line,) = token_lines(capsys.readouterr().out)
    assert line == f"event=token run={RUN_ID} outcome=renewed expires=2026-11-26T13:50:00Z"


def test_a_token_that_ends_in_forty_minutes_is_left_alone(tmp_path, definition, capsys):  # noqa: F811
    # Done-when 1 of homelab#3482.
    runner, sudo = live(tmp_path, definition)
    before = record_of(tmp_path)
    requests = []
    asyncio.run(runner.renew_tokens(minting(requests), ENDS - timedelta(minutes=40)))
    assert requests == [] and sudo.calls == [] and record_of(tmp_path) == before
    assert token_lines(capsys.readouterr().out) == []


def test_a_token_that_has_ended_is_still_renewed_for_a_run_that_is_going(tmp_path, definition):  # noqa: F811
    # The ticks stood still past the token's end (a pilot under load): the run may still finish.
    runner, sudo = live(tmp_path, definition)
    asyncio.run(runner.renew_tokens(minting([]), ENDS + timedelta(minutes=20)))
    assert sudo.commands() == ["token"]


def test_the_renewed_token_is_renewed_again_before_its_own_end(tmp_path, definition):  # noqa: F811
    runner, sudo = live(tmp_path, definition)
    asyncio.run(runner.renew_tokens(minting([]), ENDS - timedelta(minutes=10)))
    # The new one ends at 13:50: nothing at 13:20, the next at 13:40.
    asyncio.run(runner.renew_tokens(minting([]), ENDS + timedelta(minutes=20)))
    assert sudo.commands() == ["token"]
    asyncio.run(runner.renew_tokens(minting([], token="ghs_thirdGitHubToken00112233445566", expires="2026-11-26T14:40:00Z"), ENDS + timedelta(minutes=40)))
    assert sudo.commands() == ["token", "token"] and record_of(tmp_path)["github_token"]["expires_at"] == "2026-11-26T14:40:00Z"


@pytest.mark.parametrize("state", [EXITED, FAILED, GONE, ACTIVATING])
def test_a_run_that_is_not_running_gets_no_token(tmp_path, definition, capsys, state):  # noqa: F811
    # Finished, failed, stopped or still in its setup: no token is minted for it, let alone sent.
    runner, sudo = live(tmp_path, definition, state=state)
    requests = []
    asyncio.run(runner.renew_tokens(minting(requests), ENDS - timedelta(minutes=10)))
    assert requests == [] and sudo.calls == [] and token_lines(capsys.readouterr().out) == []


def test_a_handled_run_gets_no_token(tmp_path, definition):  # noqa: F811
    # Collected, with a cleanup still to do: its unit may read as anything.
    runner, sudo = live(tmp_path, definition)
    path = tmp_path / "state" / "runs" / f"{RUN_ID}.json"
    path.write_text(json.dumps(record_of(tmp_path) | {"handled": "closed"}))
    requests = []
    asyncio.run(runner.renew_tokens(minting(requests), ENDS - timedelta(minutes=10)))
    assert requests == [] and sudo.calls == []


def test_a_record_from_before_the_field_is_left_alone(tmp_path, definition, capsys):  # noqa: F811
    # A run an older tick started: what its token reaches is not on record, so none is minted.
    runner, sudo = live(tmp_path, definition)
    record = record_of(tmp_path)
    del record["github_token"]
    (tmp_path / "state" / "runs" / f"{RUN_ID}.json").write_text(json.dumps(record))
    requests = []
    asyncio.run(runner.renew_tokens(minting(requests), ENDS + timedelta(hours=1)))
    assert requests == [] and sudo.calls == [] and token_lines(capsys.readouterr().out) == []


def test_each_run_gets_a_token_for_its_own_repos_and_no_other_run_s(tmp_path, definition):  # noqa: F811
    sudo = FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo, state=RUNNING)
    asyncio.run(runner.start(a_run()))
    other = GitHubToken(Secret("ghs_otherRunsFirstToken0123456789"), "2026-11-26T13:01:00Z", (MUSIC,), {"contents": "write", "metadata": "read"})
    asyncio.run(runner.start(Run(ITEM, OTHER_RUN, Secret(RUN_TOKEN), a_run().seat, other, 30)))
    sudo.calls.clear()
    requests = []

    def mint(request):
        requests.append(request)
        name = request["repositories"][0]
        return {
            "token": f"ghs_madeUpTokenFor_{name}_0123456789",
            "expires_at": "2026-11-26T13:50:00Z",
            "permissions": dict(request["permissions"]),
            "repositories": [{"full_name": f"sometimeskind/{name}"}],
        }

    asyncio.run(runner.renew_tokens(mint, ENDS - timedelta(minutes=5)))
    assert requests == [
        {"repositories": ["homelab"], "permissions": {"contents": "read"}},
        {"repositories": ["music-pipeline"], "permissions": {"contents": "write", "metadata": "read"}},
    ]
    assert sudo.calls == [
        (["token", RUN_ID], b"ghs_madeUpTokenFor_homelab_0123456789"),
        (["token", OTHER_RUN], b"ghs_madeUpTokenFor_music-pipeline_0123456789"),
    ]


def test_the_stage_s_config_changing_under_a_run_does_not_change_its_token(tmp_path, definition):  # noqa: F811
    # The record's repos and permissions are asked for, not the stage's as the config has them
    # now: a run's reach never grows after its start.
    runner, _ = live(tmp_path, definition)
    record = record_of(tmp_path)
    assert runner._cfg.stages["deploy-check"].token.permissions != record["github_token"]["permissions"]
    requests = []
    asyncio.run(runner.renew_tokens(minting(requests), ENDS - timedelta(minutes=10)))
    assert requests == [{"repositories": ["homelab"], "permissions": {"contents": "read"}}]


@pytest.mark.parametrize(
    "answer",
    [{"extra": {"contents": "write"}}, {"extra": {"issues": "read"}}, {"repos": [HOMELAB, MUSIC]}, {"repos": [MUSIC]}],
)
def test_a_wider_answer_is_not_handed_to_the_run(tmp_path, definition, capsys, answer):  # noqa: F811
    runner, sudo = live(tmp_path, definition)
    before = record_of(tmp_path)["github_token"]
    asyncio.run(runner.renew_tokens(minting([], **answer), ENDS - timedelta(minutes=10)))
    assert sudo.calls == []
    kept = record_of(tmp_path)["github_token"]
    assert {key: kept[key] for key in before} == before
    out = capsys.readouterr().out
    (line,) = token_lines(out)
    assert f"run={RUN_ID} outcome=failed" in line and NEW_TOKEN not in out


@pytest.mark.parametrize(
    "damage",
    [
        {"repositories": []},
        {"repositories": "sometimeskind/homelab"},
        {"repositories": ["homelab"]},
        {"repositories": [HOMELAB, "another-owner/homelab"]},
        {"permissions": {}},
        {"permissions": {"contents": "everything"}},
        {"permissions": ["contents"]},
    ],
)
def test_a_damaged_record_mints_nothing(tmp_path, definition, capsys, damage):  # noqa: F811
    # gh-app-token reads a call without repositories or permissions as "everything the App has".
    runner, sudo = live(tmp_path, definition)
    record = record_of(tmp_path)
    record["github_token"] |= damage
    (tmp_path / "state" / "runs" / f"{RUN_ID}.json").write_text(json.dumps(record))
    requests = []
    asyncio.run(runner.renew_tokens(minting(requests), ENDS - timedelta(minutes=10)))
    assert requests == [] and sudo.calls == []
    (line,) = token_lines(capsys.readouterr().out)
    assert "outcome=failed" in line


def test_a_failed_token_call_is_logged_and_tried_again_and_the_run_goes_on(tmp_path, definition, capsys):  # noqa: F811
    runner, sudo = live(tmp_path, definition)
    at = ENDS - timedelta(minutes=14)
    asyncio.run(runner.renew_tokens(minting([], fail="gh-app-token narrow failed: token request failed"), at))
    (line,) = token_lines(capsys.readouterr().out)
    assert line.startswith(f"event=token run={RUN_ID} outcome=failed error=") and "token request failed" in line
    # Nothing was sent, nothing was stopped or removed, and the record still names the old end.
    assert sudo.calls == [] and record_of(tmp_path)["github_token"]["expires_at"] == "2026-11-26T13:00:00Z"
    # Not in the next tick (each try is a 1Password read), and then again, within the time left.
    requests = []
    asyncio.run(runner.renew_tokens(minting(requests), at + timedelta(minutes=1)))
    assert requests == [] and sudo.calls == []
    asyncio.run(runner.renew_tokens(minting(requests), at + RENEW_RETRY))
    assert len(requests) == 1 and sudo.calls == [(["token", RUN_ID], NEW_TOKEN.encode())]
    assert at + RENEW_RETRY < ENDS
    (line,) = token_lines(capsys.readouterr().out)
    assert "outcome=renewed" in line


def test_a_wrapper_from_before_the_verb_fails_the_renewal_and_nothing_else(tmp_path, definition, capsys):  # noqa: F811
    # The tick is live before the bootstrap installs the new wrapper: the old one answers
    # "unknown command", the run keeps its first token, and the tick's other work goes on.
    class Old(FakeSudo):
        def __call__(self, args, stdin):
            if args[0] == "token":
                self.calls.append((args, stdin))
                raise RunnerError("factory-run token failed (2): factory-run: unknown command: token")
            return super().__call__(args, stdin)

    runner, sudo = live(tmp_path, definition, sudo=Old())
    asyncio.run(runner.renew_tokens(minting([]), ENDS - timedelta(minutes=10)))
    out = capsys.readouterr().out
    (line,) = token_lines(out)
    assert "outcome=failed" in line and "unknown command" in line and NEW_TOKEN not in out
    assert sudo.commands() == ["token"] and record_of(tmp_path)["github_token"]["expires_at"] == "2026-11-26T13:00:00Z"
    # And an old wrapper still starts a run from this tick: the start's arguments are unchanged.
    sudo.calls.clear()
    asyncio.run(runner.start(Run(ITEM, OTHER_RUN, Secret(RUN_TOKEN), a_run().seat, a_run().github_token, 30)))
    ((args, _),) = sudo.calls
    assert args == ["start", OTHER_RUN, "30", "yes"]


def test_a_unit_whose_state_can_t_be_read_fails_one_renewal_and_not_the_others(tmp_path, definition, capsys):  # noqa: F811
    def show(run_id):
        if run_id == RUN_ID:
            raise OSError("systemctl timed out")
        return RUNNING

    sudo = FakeSudo()
    runner, _ = make(tmp_path, definition, sudo=sudo, show=show)
    asyncio.run(runner.start(a_run()))
    asyncio.run(runner.start(Run(ITEM, OTHER_RUN, Secret(RUN_TOKEN), a_run().seat, a_run().github_token, 30)))
    sudo.calls.clear()
    asyncio.run(runner.renew_tokens(minting([]), ENDS - timedelta(minutes=10)))
    first, second = token_lines(capsys.readouterr().out)
    assert f"run={RUN_ID} outcome=failed" in first and f"run={OTHER_RUN} outcome=renewed" in second
    assert sudo.calls == [(["token", OTHER_RUN], NEW_TOKEN.encode())]


def test_no_token_is_in_a_log_line_the_record_or_the_wrapper_s_arguments(tmp_path, definition, capsys):  # noqa: F811
    class Echoing(FakeSudo):
        def __call__(self, args, stdin):
            if args[0] != "token":
                return super().__call__(args, stdin)
            self.calls.append((args, stdin))
            # A wrapper that (wrongly) said the token back in its error.
            raise RunnerError(f"factory-run token failed (2): not a token: {stdin.decode()}")

    runner, sudo = live(tmp_path, definition, sudo=Echoing())
    asyncio.run(runner.renew_tokens(minting([]), ENDS - timedelta(minutes=10)))
    out = capsys.readouterr()
    ((args, _),) = sudo.calls
    assert NEW_TOKEN not in out.out and NEW_TOKEN not in out.err and "***" in out.out
    assert NEW_TOKEN not in " ".join(args) and NEW_TOKEN not in (tmp_path / "state" / "runs" / f"{RUN_ID}.json").read_text()
    # core keeps no file of it either: the start's token file is gone and no new one is made.
    assert sorted(p.name for p in (tmp_path / "runtime" / "runs" / RUN_ID).iterdir()) == ["board-token"]


def test_an_end_the_record_can_t_read_counts_an_hour_from_the_start(tmp_path, definition):  # noqa: F811
    runner, sudo = live(tmp_path, definition)
    record = record_of(tmp_path)
    record["github_token"]["expires_at"] = "None"
    (tmp_path / "state" / "runs" / f"{RUN_ID}.json").write_text(json.dumps(record))
    started = datetime.fromisoformat(record["started_at"])
    asyncio.run(runner.renew_tokens(minting([]), started + timedelta(minutes=30)))
    assert sudo.calls == []
    asyncio.run(runner.renew_tokens(minting([]), started + timedelta(minutes=50)))
    assert sudo.commands() == ["token"]
