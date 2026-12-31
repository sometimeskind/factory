"""A run's GitHub token: the body per stage, the check of GitHub's answer, and that the token
shows nowhere. The token call is a fake; `gh-app-token` is a fake script."""

import dataclasses
import stat

import pytest
from helpers_factory import (
    HEAD,
    HOMELAB,
    MERGE,
    MUSIC,
    STAGES,
    assess_item,
    config,
    pr_assess_item,
    pr_item,
    work_item,
)

from factory.orchestrator import tokens
from factory.orchestrator.config import Repo
from factory.orchestrator.secret import Secret

CFG = config()
TOKEN = "ghs_s3cretGitHubToken0123456789"


def granted(request, *, extra=None, repos=None):
    """GitHub's answer, narrowed as asked unless told otherwise."""
    return {
        "token": TOKEN,
        "expires_at": "2026-11-24T13:00:00Z",
        "permissions": {**request["permissions"], "metadata": "read", **(extra or {})},
        "repositories": [{"full_name": f"sometimeskind/{name}"} for name in (request["repositories"] if repos is None else repos)],
    }


def body(stage, item):
    return tokens.body(STAGES[stage], item, CFG)


def test_assess_reaches_every_configured_repo_with_issues_write():
    assert body("assess", assess_item(101)) == {
        "repositories": ["homelab", "music-pipeline"],
        "permissions": {"issues": "write", "contents": "read", "pull_requests": "read", "actions": "read"},
    }


def test_an_assess_item_on_a_pr_gets_the_same_token():
    assert body("assess", pr_assess_item(202, repo=MUSIC)) == body("assess", assess_item(101))


def test_work_reaches_its_items_repo_only():
    item = pr_item("work", repo=MUSIC, cause="conflict")
    assert body("work", item) == {
        "repositories": ["music-pipeline"],
        "permissions": {"contents": "write", "pull_requests": "write", "actions": "read"},
    }


def test_review_reaches_its_prs_repo_only():
    assert body("review", pr_item("review"))["repositories"] == ["homelab"]
    assert body("review", pr_item("review", repo=MUSIC, head_sha=HEAD))["repositories"] == ["music-pipeline"]


def test_a_deploy_check_reaches_its_prs_repo_and_homelab():
    satellite = pr_item("deploy-check", repo=MUSIC, merge_sha=MERGE)
    assert body("deploy-check", satellite) == {
        "repositories": ["homelab", "music-pipeline"],
        "permissions": {"contents": "read", "pull_requests": "read", "actions": "read"},
    }
    assert body("deploy-check", pr_item("deploy-check", merge_sha=MERGE))["repositories"] == ["homelab"]


def carrying(kind="deploy-check", carries=None):
    """The item of a digest PR in homelab that names the merges it puts live (homelab#4654)."""
    return pr_item(kind, 30, carries=[{"repo": MUSIC, "number": 7}, {"repo": MUSIC, "number": 8}] if carries is None else carries)


def test_a_digest_pr_s_deploy_check_reads_the_repos_whose_merges_it_carries():
    # homelab#4787: the change it puts live is in those repos, and homelab has a digest alone.
    assert body("deploy-check", carrying()) == {
        "repositories": ["homelab", "music-pipeline"],
        "permissions": {"contents": "read", "pull_requests": "read", "actions": "read"},
    }
    # No other reach reads the names.
    beside = dataclasses.replace(STAGES["review"], token=dataclasses.replace(STAGES["review"].token, repos="item-and-homelab"))
    assert tokens.body(beside, carrying("review"), CFG)["repositories"] == ["homelab"]


@pytest.mark.parametrize(
    "carries",
    [[{"repo": "sometimeskind/unknown", "number": 7}], [{"repo": "someone-else/notes", "number": 7}], [{"number": 7}], [{"repo": None}], [MUSIC], MUSIC, []],
    ids=["not-configured", "another-owner", "no-repo", "a-null-repo", "a-bare-name", "not-a-list", "none"],
)
def test_a_carried_repo_the_factory_does_not_know_is_left_out(carries):
    # Board data must not widen a token, and the check of the digest PR itself goes on.
    cfg = dataclasses.replace(CFG, repos=(*CFG.repos, Repo("someone-else/notes")))
    assert tokens.body(STAGES["deploy-check"], carrying(carries=carries), cfg)["repositories"] == ["homelab"]


# --- a push under .github/workflows/ (homelab#4109) ---

PUSHING = dataclasses.replace(STAGES["work"], token=dataclasses.replace(STAGES["work"].token, workflows="listed-repos"))
LISTED = dataclasses.replace(CFG, repos=tuple(dataclasses.replace(repo, workflows=repo.name == HOMELAB) for repo in CFG.repos))


def test_a_work_item_in_a_listed_repo_may_push_a_workflow():
    for item in (work_item(), pr_item("work", cause="conflict")):
        assert tokens.body(PUSHING, item, LISTED) == {
            "repositories": ["homelab"],
            "permissions": {**STAGES["work"].token.permissions, "workflows": "write"},
        }


def test_no_other_item_gets_the_workflows_permission():
    # A repo that is not listed, an issue in a listed one notwithstanding.
    assert "workflows" not in tokens.body(PUSHING, work_item(repo=MUSIC), LISTED)["permissions"]
    # No repo listed.
    assert "workflows" not in tokens.body(PUSHING, work_item(), CFG)["permissions"]
    # A stage that does not opt in.
    assert "workflows" not in tokens.body(STAGES["work"], work_item(), LISTED)["permissions"]
    assert "workflows" not in tokens.body(STAGES["assess"], assess_item(101), LISTED)["permissions"]


def test_a_token_that_reaches_an_unlisted_repo_too_gets_no_workflows_permission():
    # The config refuses such a stage; the body does not rely on it.
    wide = dataclasses.replace(PUSHING, token=dataclasses.replace(PUSHING.token, repos="item-and-homelab"))
    asked = tokens.body(wide, work_item(repo=MUSIC), LISTED)
    assert asked["repositories"] == ["homelab", "music-pipeline"] and "workflows" not in asked["permissions"]


def test_a_renewal_keeps_the_workflows_permission():
    requests = []

    def call(request):
        requests.append(request)
        return granted(request)

    token = tokens.renew([HOMELAB], {"contents": "write", "workflows": "write", "metadata": "read"}, call)
    assert requests[0]["permissions"]["workflows"] == "write" and token.permissions["workflows"] == "write"


# --- a repo the run only reads (homelab#4306) ---

READING = dataclasses.replace(STAGES["work"], token=dataclasses.replace(STAGES["work"].token, reads="issue-repo"))


def read_calls(stage, item, cfg=CFG, **answer):
    requests = []

    def call(request):
        requests.append(request)
        return granted(request, **answer)

    return tokens.mint_read(stage, item, cfg, call), requests


def test_a_work_item_on_another_repo_s_issue_gets_a_read_token_for_that_repo_alone():
    # The item changes music-pipeline; its issue is in homelab.
    token, requests = read_calls(READING, work_item(repo=MUSIC))
    assert requests == [{"repositories": ["homelab"], "permissions": {"contents": "read"}}]
    assert token.repositories == (HOMELAB,) and dict(token.permissions) == {"contents": "read", "metadata": "read"}
    assert tokens.read_repo(READING, work_item(repo=MUSIC), CFG) == HOMELAB


def test_the_run_s_own_token_is_what_it_was():
    item = work_item(repo=MUSIC)
    assert tokens.body(READING, item, CFG) == tokens.body(STAGES["work"], item, CFG)
    assert tokens.body(READING, item, CFG)["repositories"] == ["music-pipeline"]


def test_an_item_in_its_issue_s_own_repo_gets_no_read_token():
    assert read_calls(READING, work_item()) == (None, [])
    # A continuation item names a pull request and no issue.
    assert read_calls(READING, pr_item("work", repo=MUSIC, cause="conflict")) == (None, [])


def test_a_stage_that_reads_no_other_repo_gets_no_read_token():
    assert read_calls(STAGES["work"], work_item(repo=MUSIC)) == (None, [])
    assert read_calls(dataclasses.replace(READING, token=None), work_item(repo=MUSIC)) == (None, [])


def test_a_token_that_reaches_the_issue_s_repo_already_gets_no_second_one():
    reaching = dataclasses.replace(READING, token=dataclasses.replace(READING.token, repos="item-and-homelab"))
    assert read_calls(reaching, work_item(repo=MUSIC)) == (None, [])


@pytest.mark.parametrize("issue", [{"repo": "sometimeskind/unknown", "number": 1}, {"repo": "someone-else/homelab", "number": 1}, {"number": 1}, "sometimeskind/homelab", None])
def test_an_issue_in_a_repo_the_factory_does_not_know_is_never_read(issue):
    # The issue is board data: it must not make a token for a repo that is not configured.
    item = work_item(repo=MUSIC)
    item["fields"]["issue"] = issue
    assert read_calls(READING, item) == (None, [])


def test_a_configured_repo_of_another_owner_is_not_read():
    cfg = dataclasses.replace(CFG, repos=(*CFG.repos, Repo("someone-else/notes")))
    item = work_item(repo=MUSIC)
    item["fields"]["issue"] = {"repo": "someone-else/notes", "number": 1}
    assert read_calls(READING, item, cfg) == (None, [])


@pytest.mark.parametrize(
    "answer",
    [{"extra": {"contents": "write"}}, {"extra": {"issues": "read"}}, {"repos": ["homelab", "music-pipeline"]}, {"repos": ["music-pipeline"]}, {"repos": []}],
    ids=["contents-write", "issues-too", "a-second-repo", "another-repo", "no-repo"],
)
def test_a_read_token_wider_than_contents_read_on_the_one_repo_is_refused(answer):
    with pytest.raises(tokens.TokenError) as raised:
        read_calls(READING, work_item(repo=MUSIC), **answer)
    assert TOKEN not in str(raised.value)


def test_an_item_about_a_repo_the_factory_does_not_know_gets_no_token():
    item = pr_item("work", repo="someone/else", cause="conflict")
    with pytest.raises(tokens.TokenError, match="not in"):
        body("work", item)
    with pytest.raises(tokens.TokenError, match="names no repo"):
        body("work", {"id": "wrk00001", "kind": "work", "fields": {"kind": "work"}})


def test_a_token_never_reaches_two_owners():
    cfg = dataclasses.replace(CFG, repos=(*CFG.repos, Repo("someone/else", deploys_through=HOMELAB)))
    with pytest.raises(tokens.TokenError, match="one owner"):
        tokens.body(STAGES["assess"], assess_item(101), cfg)


def test_a_stage_without_a_token_gets_none_and_no_call_is_made():
    calls = []
    stage = dataclasses.replace(STAGES["deploy-check"], token=None)
    assert tokens.mint(stage, pr_item("deploy-check", merge_sha=MERGE), CFG, calls.append) is None
    assert calls == []


def test_a_minted_token_is_a_secret():
    minted = tokens.mint(STAGES["work"], pr_item("work", cause="conflict"), CFG, granted)
    assert minted.token == Secret(TOKEN) and minted.token.reveal() == TOKEN
    assert minted.repositories == (HOMELAB,) and minted.permissions["metadata"] == "read"
    assert TOKEN not in repr(minted) and TOKEN not in str(minted.token)


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (lambda request: granted(request, extra={"workflows": "write"}), "more than was asked"),
        (lambda request: granted(request, extra={"contents": "admin"}), "more than was asked"),
        (lambda request: granted(request, extra={"metadata": "write"}), "more than was asked"),
        (lambda request: granted(request, repos=["homelab", "factory-board"]), "other repositories"),
        (lambda request: granted(request, repos=[]), "other repositories"),
        (lambda request: {**granted(request), "token": ""}, "without a token"),
        (lambda request: {k: v for k, v in granted(request).items() if k != "repositories"}, "without its permissions"),
        (lambda request: [], "without a token"),
    ],
)
def test_an_answer_wider_than_the_body_or_without_a_token_is_refused(answer, says):
    with pytest.raises(tokens.TokenError, match=says) as raised:
        tokens.mint(STAGES["work"], pr_item("work", cause="conflict"), CFG, answer)
    assert TOKEN not in str(raised.value)


def fake_gh_app_token(tmp_path, monkeypatch, script):
    path = tmp_path / "gh-app-token"
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(tokens, "GH_APP_TOKEN", path)
    return path


def test_gh_app_token_narrow_gets_the_body_on_stdin(tmp_path, monkeypatch):
    seen = tmp_path / "seen"
    fake_gh_app_token(tmp_path, monkeypatch, f'[ "$1" = narrow ] || exit 9\ncat > {seen}\necho \'{{"token": "t"}}\'\n')
    assert tokens.gh_app_token({"repositories": ["homelab"], "permissions": {"contents": "read"}}) == {"token": "t"}
    assert seen.read_text() == '{"repositories": ["homelab"], "permissions": {"contents": "read"}}'


def test_a_failed_gh_app_token_says_its_stderr_and_never_its_stdout(tmp_path, monkeypatch):
    fake_gh_app_token(tmp_path, monkeypatch, f"echo '{TOKEN}'\necho 'gh-app-token: narrowed token request failed' >&2\nexit 1\n")
    with pytest.raises(tokens.TokenError, match="narrowed token request failed") as raised:
        tokens.gh_app_token({"repositories": ["homelab"], "permissions": {"contents": "read"}})
    assert TOKEN not in str(raised.value)


def test_gh_app_token_output_that_is_not_json_is_not_quoted(tmp_path, monkeypatch):
    fake_gh_app_token(tmp_path, monkeypatch, f"echo 'token: {TOKEN}'\n")
    with pytest.raises(tokens.TokenError, match="no JSON") as raised:
        tokens.gh_app_token({"repositories": ["homelab"], "permissions": {"contents": "read"}})
    assert TOKEN not in str(raised.value) and raised.value.__cause__ is None


# --- a live run's renewal (homelab#3482) ---

HELD = {"repositories": ["sometimeskind/homelab", "sometimeskind/music-pipeline"], "permissions": {"contents": "read", "metadata": "read"}}


def test_a_renewal_asks_for_what_the_first_token_had_and_never_shows_the_token():
    requests = []

    def call(request):
        requests.append(request)
        return granted(request)

    token = tokens.renew(HELD["repositories"], HELD["permissions"], call)
    assert requests == [{"repositories": ["homelab", "music-pipeline"], "permissions": {"contents": "read", "metadata": "read"}}]
    assert token.token == Secret(TOKEN) and token.repositories == tuple(HELD["repositories"])
    assert TOKEN not in repr(token) and TOKEN not in str(tokens.held(token))
    assert tokens.held(token) == {"expires_at": "2026-11-24T13:00:00Z", **HELD}


@pytest.mark.parametrize("answer", [{"extra": {"contents": "write"}}, {"extra": {"issues": "read"}}, {"repos": ["homelab", "factory"]}, {"repos": []}])
def test_a_renewal_s_answer_is_checked_as_the_first_one_was(answer):
    with pytest.raises(tokens.TokenError) as raised:
        tokens.renew(HELD["repositories"], HELD["permissions"], lambda request: granted(request, **answer))
    assert TOKEN not in str(raised.value)


@pytest.mark.parametrize(
    ("repositories", "permissions"),
    [
        ([], HELD["permissions"]),
        (None, HELD["permissions"]),
        ("sometimeskind/homelab", HELD["permissions"]),
        (["homelab"], HELD["permissions"]),
        (["sometimeskind/homelab", "another-owner/homelab"], HELD["permissions"]),
        (HELD["repositories"], {}),
        (HELD["repositories"], None),
        (HELD["repositories"], {"contents": "all"}),
    ],
)
def test_a_renewal_from_a_damaged_record_makes_no_token_call(repositories, permissions):
    with pytest.raises(tokens.TokenError):
        tokens.renew(repositories, permissions, lambda request: pytest.fail("the token call was made"))
