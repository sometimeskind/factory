"""The review stage's model for dependency PRs (#3411): a review of a Renovate or Dependabot
PR starts on the stage's `dependency_model`, every other review on the role's own model; the
fallback works on the dependency model as it does on the role's."""

import asyncio
import dataclasses
import json
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from helpers_factory import HOMELAB, STAGES, config
from test_factory_runner import GH_TOKEN, RUN_TOKEN, FakeRunBoard, FakeSudo, untar

from factory.orchestrator.config import ConfigError, Seat, _stage
from factory.orchestrator.github import pr_author
from factory.orchestrator.runner import Run, SystemdRunner
from factory.orchestrator.secret import Secret
from factory.orchestrator.tokens import GitHubToken

FACTORY = Path(__file__).resolve().parents[2]
OWN, DEPENDENCY, FALLBACK = "claude-fable-5-2", "claude-sonnet-5-5", "claude-opus-5-5"
RUN_ID = "review-20261202T130000Z-abc123"
ITEM = {
    "id": "rvw00001",
    "kind": "review",
    "urgent": False,
    "subject": f"pr {HOMELAB}#88",
    "fields": {"kind": "review", "repo": HOMELAB, "number": 88, "head_sha": "a" * 40},
}


@pytest.fixture
def definition(tmp_path):
    """A review role whose settings name Fable."""
    root = tmp_path / "factory"
    role = root / "roles" / "review"
    role.mkdir(parents=True)
    (role / "AGENTS.md").write_text("You review a pull request.\n")
    (role / "settings.json").write_text(json.dumps({"model": OWN}))
    (root / "results").mkdir()
    shutil.copy(FACTORY / "results" / "review.json", root / "results" / "review.json")
    return root


class World:
    def __init__(self, tmp_path, definition, author, dependency_model=DEPENDENCY):
        stages = {**STAGES, "review": dataclasses.replace(STAGES["review"], fallback_model=FALLBACK, dependency_model=dependency_model)}
        self.sudo, self.asked = FakeSudo(), []
        self.runner = SystemdRunner(
            config(stages=stages),
            state_dir=tmp_path / "state",
            runtime_dir=tmp_path / "runtime",
            definition_dir=definition,
            open_board=lambda token: FakeRunBoard([], ITEM),
            sudo=self.sudo,
            sha="abc1234",
            pr_author=lambda repo, number: self.asked.append((repo, number)) or author,
        )

    def start(self):
        """The model the run starts on (`--model`, None for the role's own) and the manifest's."""
        token = GitHubToken(Secret(GH_TOKEN), "2026-12-02T14:00:00Z", (HOMELAB,), {"pull_requests": "write"})
        asyncio.run(self.runner.start(Run(ITEM, RUN_ID, Secret(RUN_TOKEN), Seat("dublin", "normal"), token, 40)))
        packed = untar(self.sudo.calls[-1][1])
        argv = json.loads(packed["agent.json"])["argv"]
        return argv[argv.index("--model") + 1] if "--model" in argv else None, json.loads(packed["manifest.json"])["model"]


@pytest.mark.parametrize("author", ["app/renovate", "app/dependabot"])
def test_a_dependency_prs_review_starts_on_the_dependency_model(tmp_path, definition, author):
    world = World(tmp_path, definition, author)
    assert world.start() == (DEPENDENCY, DEPENDENCY)
    assert world.asked == [(HOMELAB, 88)]


@pytest.mark.parametrize("author", ["sometimeskind", "app/sometimeskind-pilot", "app/renovate-fork", None], ids=["operator", "pilot-app", "lookalike", "unread"])
def test_any_other_review_starts_on_the_roles_own_model(tmp_path, definition, author):
    # A PR whose author could not be read gets the role's model: the stronger reviewer.
    assert World(tmp_path, definition, author).start() == (None, OWN)


def test_without_a_dependency_model_the_author_is_not_asked(tmp_path, definition):
    world = World(tmp_path, definition, "app/renovate", dependency_model=None)
    assert world.start() == (None, OWN)
    assert world.asked == []


def test_a_dependency_model_past_its_limit_moves_to_the_fallback_not_the_role(tmp_path, definition):
    world = World(tmp_path, definition, "app/renovate")
    world.runner.models_backing_off = lambda now: {DEPENDENCY: now}
    assert world.start() == (FALLBACK, FALLBACK)


@pytest.mark.parametrize("model", ["sonnet", "gpt-5", ""])
def test_a_dependency_model_is_a_model_id(model):
    table = {"cap_minutes": 40, "seats": [{"name": "dublin", "type": "normal"}], "dependency_model": model}
    with pytest.raises(ConfigError, match="dependency_model"):
        _stage("review", table)


def test_only_the_review_stage_takes_a_dependency_model():
    table = {"cap_minutes": 30, "seats": [{"name": "nairobi", "type": "normal"}], "dependency_model": DEPENDENCY}
    with pytest.raises(ConfigError, match="dependency_model"):
        _stage("deploy-check", table)


def test_the_review_stage_reviews_dependency_prs_on_sonnet():
    table = tomllib.loads((FACTORY / "stages" / "review" / "stage.toml").read_text())
    assert _stage("review", table).dependency_model == DEPENDENCY
    # The role's own model: Opus since #3701.
    assert json.loads((FACTORY / "roles" / "review" / "settings.json").read_text())["model"] == "claude-opus-5-5"


def answered(code, out):
    return lambda args: subprocess.CompletedProcess(args, code, out, "" if code == 0 else "gh: HTTP 502")


@pytest.mark.parametrize(
    ("code", "out", "author"),
    [
        (0, json.dumps({"author": {"is_bot": True, "login": "app/renovate"}}), "app/renovate"),
        (0, json.dumps({"author": {"login": "sometimeskind"}}), "sometimeskind"),
        (0, json.dumps({"author": None}), None),
        (0, "not json", None),
        (1, "", None),
    ],
    ids=["app", "user", "ghost", "garbled", "failed"],
)
def test_the_author_is_read_as_gh_names_it(code, out, author):
    assert pr_author(HOMELAB, 88, answered(code, out)) == author
