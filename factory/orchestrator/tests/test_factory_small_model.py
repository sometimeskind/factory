"""The review stage's model for small PRs (#3429): a code review of a PR of at most the stage's
`small_lines` changed lines (additions + deletions) starts on its `small_model`, a larger one
on the role's own model, and a dependency PR on `dependency_model` whatever its size; the
fallback works on the small model as it does on the role's."""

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
from factory.orchestrator.github import pr_lines
from factory.orchestrator.runner import Run, SystemdRunner
from factory.orchestrator.secret import Secret
from factory.orchestrator.tokens import GitHubToken

FACTORY = Path(__file__).resolve().parents[2]
OWN, DEPENDENCY, SMALL, FALLBACK = "claude-fable-5-2", "claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"
SMALL_LINES = 100
RUN_ID = "review-20261203T070000Z-abc123"
ITEM = {
    "id": "rvw00002",
    "kind": "review",
    "urgent": False,
    "subject": f"pr {HOMELAB}#89",
    "fields": {"kind": "review", "repo": HOMELAB, "number": 89, "head_sha": "b" * 40},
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
    def __init__(self, tmp_path, definition, lines, author="sometimeskind", small_model=SMALL, small_lines=SMALL_LINES):
        review = dataclasses.replace(
            STAGES["review"], fallback_model=FALLBACK, dependency_model=DEPENDENCY, small_model=small_model, small_lines=small_lines,
        )
        self.sudo, self.asked = FakeSudo(), []
        self.runner = SystemdRunner(
            config(stages={**STAGES, "review": review}),
            state_dir=tmp_path / "state",
            runtime_dir=tmp_path / "runtime",
            definition_dir=definition,
            open_board=lambda token: FakeRunBoard([], ITEM),
            sudo=self.sudo,
            sha="abc1234",
            pr_author=lambda repo, number: author,
            pr_lines=lambda repo, number: self.asked.append((repo, number)) or lines,
        )

    def start(self):
        """The model the run starts on (`--model`, None for the role's own) and the manifest's."""
        token = GitHubToken(Secret(GH_TOKEN), "2026-12-03T08:00:00Z", (HOMELAB,), {"pull_requests": "write"})
        asyncio.run(self.runner.start(Run(ITEM, RUN_ID, Secret(RUN_TOKEN), Seat("dublin", "normal"), token, 40)))
        packed = untar(self.sudo.calls[-1][1])
        argv = json.loads(packed["agent.json"])["argv"]
        return argv[argv.index("--model") + 1] if "--model" in argv else None, json.loads(packed["manifest.json"])["model"]


@pytest.mark.parametrize("lines", [0, 40, SMALL_LINES])
def test_a_small_code_prs_review_starts_on_the_small_model(tmp_path, definition, lines):
    world = World(tmp_path, definition, lines)
    assert world.start() == (SMALL, SMALL)
    assert world.asked == [(HOMELAB, 89)]


@pytest.mark.parametrize("lines", [SMALL_LINES + 1, 2000, None], ids=["101", "large", "unread"])
def test_a_larger_code_prs_review_starts_on_the_roles_own_model(tmp_path, definition, lines):
    # A PR whose size could not be read gets the role's model: the stronger reviewer.
    assert World(tmp_path, definition, lines).start() == (None, OWN)


@pytest.mark.parametrize("lines", [1, 40, 101, 5000])
@pytest.mark.parametrize("author", ["app/renovate", "app/dependabot"])
def test_a_dependency_prs_review_starts_on_the_dependency_model_whatever_its_size(tmp_path, definition, author, lines):
    world = World(tmp_path, definition, lines, author=author)
    assert world.start() == (DEPENDENCY, DEPENDENCY)
    # The size is not asked: the dependency model is chosen first.
    assert world.asked == []


def test_without_a_small_model_the_size_is_not_asked(tmp_path, definition):
    world = World(tmp_path, definition, 40, small_model=None, small_lines=None)
    assert world.start() == (None, OWN)
    assert world.asked == []


def test_a_small_model_past_its_limit_moves_to_the_fallback_not_the_role(tmp_path, definition):
    world = World(tmp_path, definition, 40)
    world.runner.models_backing_off = lambda now: {SMALL: now}
    assert world.start() == (FALLBACK, FALLBACK)


def review_table(**keys):
    return {"cap_minutes": 40, "seats": [{"name": "dublin", "type": "normal"}], **keys}


@pytest.mark.parametrize("model", ["opus", "gpt-5", ""])
def test_a_small_model_is_a_model_id(model):
    with pytest.raises(ConfigError, match="small_model"):
        _stage("review", review_table(small_model=model, small_lines=SMALL_LINES))


def test_a_small_model_without_small_lines_is_refused():
    with pytest.raises(ConfigError, match="small_lines"):
        _stage("review", review_table(small_model=SMALL))


def test_small_lines_without_a_small_model_is_refused():
    with pytest.raises(ConfigError, match="small_model"):
        _stage("review", review_table(small_lines=SMALL_LINES))


@pytest.mark.parametrize("lines", [0, -5])
def test_small_lines_is_one_or_more(lines):
    with pytest.raises(ConfigError, match="small_lines"):
        _stage("review", review_table(small_model=SMALL, small_lines=lines))


@pytest.mark.parametrize("lines", ["100", 100.0, True])
def test_small_lines_is_a_whole_number(lines):
    with pytest.raises(ConfigError, match="small_lines"):
        _stage("review", review_table(small_model=SMALL, small_lines=lines))


@pytest.mark.parametrize("stage", ["assess", "work", "deploy-check"])
def test_only_the_review_stage_takes_a_small_model(stage):
    table = {"cap_minutes": 30, "seats": [{"name": "nairobi", "type": "normal"}], "small_model": SMALL, "small_lines": SMALL_LINES}
    with pytest.raises(ConfigError, match="review stage"):
        _stage(stage, table)


def test_the_review_stage_reviews_every_code_pr_on_its_own_model():
    # Since #3701 the role's own model is Opus, the small model's, so there is none (#3429).
    table = tomllib.loads((FACTORY / "stages" / "review" / "stage.toml").read_text())
    stage = _stage("review", table)
    assert (stage.small_model, stage.small_lines) == (None, None)
    assert stage.dependency_model == DEPENDENCY
    assert json.loads((FACTORY / "roles" / "review" / "settings.json").read_text())["model"] == "claude-opus-5-5"


def answered(code, out):
    return lambda args: subprocess.CompletedProcess(args, code, out, "" if code == 0 else "gh: HTTP 502")


@pytest.mark.parametrize(
    ("code", "out", "lines"),
    [
        (0, json.dumps({"additions": 70, "deletions": 4}), 74),
        (0, json.dumps({"additions": 0, "deletions": 0}), 0),
        (0, json.dumps({"additions": 70}), None),
        (0, json.dumps({"additions": "70", "deletions": 4}), None),
        (0, json.dumps({"additions": -1, "deletions": 4}), None),
        (0, json.dumps({"additions": True, "deletions": 4}), None),
        (0, "not json", None),
        (0, json.dumps([]), None),
        (1, "", None),
    ],
    ids=["counted", "empty", "partial", "text", "negative", "flag", "garbled", "list", "failed"],
)
def test_the_size_is_read_as_gh_counts_it(code, out, lines):
    calls = []
    run = answered(code, out)
    assert pr_lines(HOMELAB, 89, lambda args: calls.append(args) or run(args)) == lines
    assert calls == [["pr", "view", "89", "--repo", HOMELAB, "--json", "additions,deletions"]]
