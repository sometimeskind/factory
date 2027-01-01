"""The GitHub reader against a fake `gh`: parsing, the conditional-request gate, errors."""

import json
import subprocess
import threading
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from helpers_factory import HEAD, HOMELAB, MERGE, MUSIC, NEW_HEAD, NOW, config

from factory.orchestrator import github, verdicts
from factory.orchestrator.github import (
    CACHE_VERSION,
    PR_FRAGMENTS,
    QUERY,
    Branch,
    GitHub,
    GitHubError,
    body_refs,
)
from factory.orchestrator.issue_state import compute

FIXTURE = (Path(__file__).parent / "fixtures" / "issues.graphql.json").read_text()
REPO, SATELLITE = config().repos
KW = {"lookback": timedelta(hours=48), "full_read": timedelta(minutes=30), "issue_repo": HOMELAB}
OLD_HEAD = "0" * 40


class FakeGh:
    """Answers `gh api -i <path>` with 200 and an ETag, or 304 when the ETag sent is current."""

    def __init__(self, graphql=FIXTURE):
        self.calls = []
        self.etag = {"issues": 'W/"i1"', "contents": '"d1"', "runs": 'W/"r1"', "reviews": 'W/"v1"'}
        self.graphql = [graphql]
        self.fail = None
        # The compare API's answer (`compared`), by head SHA; a head missing here is a failed request.
        self.compare = {}
        # The activity API's answer for any branch (`pushed`); None is a failed request.
        self.activity = None
        # The search API's merged PRs (`revert` hits), and each PR's files by number; None, or
        # a number missing from `files`, is a failed request.
        self.search = None
        self.files = {}
        # The branches API's list, a hundred a page (homelab#4202); None is a failed request.
        self.branches = []
        # The closed PRs from each branch, by its name; a name missing here is a failed request.
        self.closed = {}

    def __call__(self, args):
        self.calls.append(args)
        if self.fail:
            return subprocess.CompletedProcess(args, 1, "", self.fail)
        if "/branches?" in args[1]:
            if self.branches is None:
                return subprocess.CompletedProcess(args, 1, "", "gh: HTTP 502")
            page = int(args[1].rsplit("&page=", 1)[1])
            return subprocess.CompletedProcess(args, 0, json.dumps(self.branches[100 * (page - 1) : 100 * page]), "")
        if "/pulls?state=closed&head=" in args[1]:
            found = self.closed.get(urllib.parse.unquote(args[1].split("&head=")[1].split("&")[0]).split(":", 1)[1])
            if found is None:
                return subprocess.CompletedProcess(args, 1, "", "gh: HTTP 502")
            return subprocess.CompletedProcess(args, 0, json.dumps(found), "")
        if args[1:4] == ["-X", "GET", "search/issues"]:
            if self.search is None:
                return subprocess.CompletedProcess(args, 1, "", "gh: HTTP 403")
            return subprocess.CompletedProcess(args, 0, json.dumps({"items": self.search}), "")
        if "/pulls/" in args[1] and "/files?" in args[1]:
            found = self.files.get(int(args[1].split("/pulls/")[1].split("/")[0]))
            if found is None:
                return subprocess.CompletedProcess(args, 1, "", "gh: HTTP 502")
            return subprocess.CompletedProcess(args, 0, json.dumps(found), "")
        if "/activity?" in args[1]:
            if self.activity is None:
                return subprocess.CompletedProcess(args, 1, "", "gh: HTTP 502")
            return subprocess.CompletedProcess(args, 0, json.dumps(self.activity), "")
        if "/compare/" in args[1]:
            found = self.compare.get(args[1].rsplit("...", 1)[1])
            if found is None:
                return subprocess.CompletedProcess(args, 1, "", "gh: HTTP 502")
            return subprocess.CompletedProcess(args, 0, json.dumps(found), "")
        if args[1] == "graphql":
            return subprocess.CompletedProcess(args, 0, self.graphql.pop(0) if len(self.graphql) > 1 else self.graphql[0], "")
        which = (
            "contents" if "/contents/" in args[2]
            else "runs" if "/actions/runs" in args[2]
            else "reviews" if "/reviews" in args[2]
            else "issues"
        )
        if f"If-None-Match: {self.etag[which]}" in args:
            return subprocess.CompletedProcess(args, 1, "HTTP/2.0 304 Not Modified\r\nEtag: x\r\n\r\n", "gh: HTTP 304")
        return subprocess.CompletedProcess(args, 0, f"HTTP/2.0 200 OK\r\nEtag: {self.etag[which]}\r\n\r\n[]", "")

    def graphql_calls(self):
        return [args for args in self.calls if args[1] == "graphql"]


def answer(change):
    """The fixture's answer after `change` has edited its repository."""
    data = json.loads(FIXTURE)
    change(data["data"]["repository"])
    return json.dumps(data)


def open_pr(tmp_path, repo=REPO, **fields):
    """The fixture's open PR with some of the answer's fields replaced, as the reader parses it."""
    gh = FakeGh(answer(lambda found: found["openPrs"]["nodes"][0].update(fields)))
    (found,) = [pr for pr in GitHub(tmp_path / "cache.json", gh).read(repo, now=NOW, **KW).prs if pr.state == "open"]
    return found


def checks(*contexts, total=None):
    """The answer's `commits` for a head with these checks and statuses."""
    rollup = {"contexts": {"totalCount": len(contexts) if total is None else total, "nodes": list(contexts)}}
    return {"commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}}


def check(conclusion="SUCCESS", status="COMPLETED"):
    return {"__typename": "CheckRun", "status": status, "conclusion": conclusion}


def status(state, context="ci/made-up", description=None):
    return {"__typename": "StatusContext", "context": context, "state": state, "description": description}


def review(state="APPROVED", login="sometimeskind", commit=HEAD):
    return {"state": state, "author": {"login": login}, "commit": {"oid": commit}}


def test_two_repos_read_at_once_share_the_counters_and_the_cache_file(tmp_path):
    class Meeting(FakeGh):
        """Each repo's GraphQL query waits for the other's: both reads are under way together."""

        barrier = threading.Barrier(2, timeout=5)

        def __call__(self, args):
            if args[1] == "graphql":
                self.barrier.wait()
            return super().__call__(args)

    github = GitHub(tmp_path / "cache.json", Meeting())
    threads = [threading.Thread(target=github.read, args=(repo,), kwargs={"now": NOW, **KW}) for repo in (REPO, SATELLITE)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # Three probes and the branch list for the repo with work docs, two probes and the list
    # for the satellite; one query each.
    assert (github.rest_calls, github.graphql_calls) == (7, 2)
    assert set(json.loads((tmp_path / "cache.json").read_text())) == {HOMELAB, MUSIC}
    again = GitHub(tmp_path / "cache.json", FakeGh())
    assert [again.read(repo, now=NOW, **KW).source for repo in (REPO, SATELLITE)] == ["cache", "cache"]


# --- issues ---


def test_a_full_read_parses_the_facts(tmp_path):
    gh = FakeGh()
    read = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    by = {issue.number: issue for issue in read.issues}
    assert read.source == "full" and sorted(by) == [90, 101, 102, 103]
    assert by[101].author == "sometimeskind" and by[101].is_open
    assert by[101].sub_issues == (f"{HOMELAB}#105", f"{HOMELAB}#106")
    # The closed one with its close, read in the same query (#3480); the open one is not there.
    assert [(ref, at.isoformat()) for ref, at in by[101].closed_sub_issues] == [(f"{HOMELAB}#106", "2026-11-23T11:00:00+00:00")]
    assert by[90].closed_sub_issues == ()
    # The parent, a closed one too (homelab#4338); one with none, and an answer without the field.
    assert (by[102].parent, by[101].parent, by[103].parent) == (f"{HOMELAB}#90", "", "")
    # Only the issue's own work doc: not 1010-, not a directory.
    assert by[101].work_docs == (("101-a-plan.md", "aaaa"),)
    assert by[102].author == "app/sometimeskind-pilot" and by[102].body == ""
    assert by[102].labels == {"parked"} and by[102].reopened_at.isoformat() == "2026-11-20T10:00:00+00:00"
    assert by[103].author == ""
    assert not by[90].is_open and by[90].closed_at.isoformat() == "2026-11-23T08:00:00+00:00"
    query = gh.graphql_calls()[0]
    assert "since=2026-11-22T12:00:00Z" in query and "tree=HEAD:work" in query and "owner=sometimeskind" in query
    assert "issues=true" in query and "prs=true" in query
    assert any("subIssues(first: 100) { nodes { number state closedAt repository" in arg for arg in query)


# --- the conditional-request gate ---


def test_an_unchanged_repo_is_read_from_the_cache_for_free(tmp_path):
    gh = FakeGh()
    first = GitHub(tmp_path / "cache.json", gh)
    first.read(REPO, now=NOW, **KW)
    # Three probes and the branch list.
    assert (first.rest_calls, first.graphql_calls, first.graphql_cost) == (4, 1, 6)
    second = GitHub(tmp_path / "cache.json", gh)
    read = second.read(REPO, now=NOW + timedelta(minutes=1), **KW)
    assert read.source == "cache" and len(read.issues) == 4
    assert (second.rest_calls, second.rest_unchanged, second.graphql_calls) == (0, 3, 0)


def test_a_cached_read_gives_the_same_prs_and_codeowners(tmp_path):
    gh = FakeGh()
    full = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    cached = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(minutes=1), **KW)
    assert cached.source == "cache" and cached.prs == full.prs and cached.codeowners == full.codeowners


@pytest.mark.parametrize("which", ["issues", "contents", "runs"])
def test_a_change_to_the_issues_the_work_docs_or_the_workflow_runs_forces_a_full_read(tmp_path, which):
    # A check that concluded does not touch its PR: only the runs probe sees it.
    gh = FakeGh()
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    gh.etag[which] = '"new"'
    again = GitHub(tmp_path / "cache.json", gh)
    assert again.read(REPO, now=NOW + timedelta(minutes=1), **KW).source == "full"
    # The new ETags are kept, so the tick after that is free again.
    third = GitHub(tmp_path / "cache.json", gh)
    assert third.read(REPO, now=NOW + timedelta(minutes=2), **KW).source == "cache"


def test_a_changed_review_on_a_pr_awaiting_approval_forces_a_full_read(tmp_path):
    # #3425: an approval touches neither the issues listing nor the runs; only the PR's reviews.
    gh = FakeGh()
    path = tmp_path / "cache.json"
    GitHub(path, gh).read(REPO, now=NOW, awaiting_approval=(12,), **KW)
    assert [args[2] for args in gh.calls if "/reviews" in " ".join(args)] == [f"repos/{HOMELAB}/pulls/12/reviews?per_page=100"]
    unchanged = GitHub(path, gh)
    assert unchanged.read(REPO, now=NOW + timedelta(minutes=1), awaiting_approval=(12,), **KW).source == "cache"
    assert (unchanged.rest_calls, unchanged.rest_unchanged) == (0, 4)
    gh.etag["reviews"] = 'W/"v2"'
    assert GitHub(path, gh).read(REPO, now=NOW + timedelta(minutes=2), awaiting_approval=(12,), **KW).source == "full"
    # The new ETag is kept, so the tick after that is free again.
    assert GitHub(path, gh).read(REPO, now=NOW + timedelta(minutes=3), awaiting_approval=(12,), **KW).source == "cache"


def test_a_pr_that_comes_to_await_approval_is_read_in_full_once(tmp_path):
    # Its reviews have no ETag yet: a review since the last full read can't be told from none.
    gh = FakeGh()
    path = tmp_path / "cache.json"
    GitHub(path, gh).read(REPO, now=NOW, **KW)
    assert GitHub(path, gh).read(REPO, now=NOW + timedelta(minutes=1), awaiting_approval=(12,), **KW).source == "full"
    assert GitHub(path, gh).read(REPO, now=NOW + timedelta(minutes=2), awaiting_approval=(12,), **KW).source == "cache"


def test_no_reviews_are_asked_for_without_a_pr_awaiting_approval(tmp_path):
    gh = FakeGh()
    path = tmp_path / "cache.json"
    GitHub(path, gh).read(REPO, now=NOW, **KW)
    gh.etag["reviews"] = 'W/"v2"'
    assert GitHub(path, gh).read(REPO, now=NOW + timedelta(minutes=1), **KW).source == "cache"
    assert not any("/reviews" in " ".join(args) for args in gh.calls)


def test_an_old_cache_is_read_again_in_full(tmp_path):
    gh = FakeGh()
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    late = GitHub(tmp_path / "cache.json", gh)
    assert late.read(REPO, now=NOW + timedelta(minutes=30), **KW).source == "full"


@pytest.mark.parametrize("version", [CACHE_VERSION - 1, None])
def test_a_cache_of_another_version_is_read_again_in_full(tmp_path, version):
    gh = FakeGh()
    path = tmp_path / "cache.json"
    GitHub(path, gh).read(REPO, now=NOW, **KW)
    cache = json.loads(path.read_text())
    # As the reader before PRs wrote it: no version, and no PRs in the data.
    cache[HOMELAB]["v"] = version
    if version is None:
        del cache[HOMELAB]["v"], cache[HOMELAB]["data"]["open_prs"]
    path.write_text(json.dumps(cache))
    again = GitHub(path, gh)
    read = again.read(REPO, now=NOW + timedelta(minutes=1), **KW)
    assert read.source == "full" and again.graphql_calls == 1 and len(read.prs) == 3
    assert json.loads(path.read_text())[HOMELAB]["v"] == CACHE_VERSION


def test_open_issues_are_paged(tmp_path):
    gh = FakeGh()
    page1 = json.loads(FIXTURE)
    page1["data"]["repository"]["open"]["pageInfo"] = {"hasNextPage": True, "endCursor": "c1"}
    page2 = json.loads(FIXTURE)
    page2["data"]["repository"]["open"]["nodes"] = [dict(page2["data"]["repository"]["open"]["nodes"][0], number=104)]
    gh.graphql = [json.dumps(page1), json.dumps(page2)]
    reader = GitHub(tmp_path / "cache.json", gh)
    read = reader.read(REPO, now=NOW, **KW)
    # The closed issues and the work docs are taken from the first page only.
    assert sorted(issue.number for issue in read.issues) == [90, 101, 102, 103, 104]
    assert "cursor=c1" in gh.graphql_calls()[1] and reader.graphql_cost == 12


def test_the_prs_are_asked_for_on_the_first_page_only(tmp_path):
    page1 = answer(lambda found: found["open"].update(pageInfo={"hasNextPage": True, "endCursor": "c1"}))
    # The second page's answer has no PRs and no CODEOWNERS: `@include(if: $prs)` left them out.
    page2 = answer(lambda found: [found.pop(key) for key in ("openPrs", "donePrs", "codeowners")])
    gh = FakeGh()
    gh.graphql = [page1, page2]
    read = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    first, second = gh.graphql_calls()
    assert "prs=true" in first and "prs=false" in second
    assert sorted(pr.number for pr in read.prs) == [10, 11, 12] and read.codeowners


def test_a_repo_without_work_docs_sends_no_work_doc_probe(tmp_path):
    gh = FakeGh()
    reader = GitHub(tmp_path / "cache.json", gh)
    reader.read(SATELLITE, now=NOW, **KW)
    # Two probes and the branch list.
    assert reader.rest_calls == 3 and not any("/contents/" in " ".join(args) for args in gh.calls)


def test_a_repo_whose_issues_are_not_assessed_asks_for_none_and_returns_none(tmp_path):
    gh = FakeGh()
    reader = GitHub(tmp_path / "cache.json", gh)
    read = reader.read(SATELLITE, now=NOW, **KW)
    (query,) = gh.graphql_calls()
    assert "issues=false" in query and "issues=true" not in query and "prs=true" in query
    assert read.issues == [] and [pr.number for pr in read.prs] == [12, 11, 10]
    # And again from the cache.
    assert reader.read(SATELLITE, now=NOW + timedelta(minutes=1), **KW).issues == []


def test_a_repo_whose_issues_are_not_assessed_is_never_paged(tmp_path):
    gh = FakeGh(answer(lambda found: found["open"].update(pageInfo={"hasNextPage": True, "endCursor": "c1"})))
    GitHub(tmp_path / "cache.json", gh).read(SATELLITE, now=NOW, **KW)
    assert len(gh.graphql_calls()) == 1


def test_more_than_a_page_of_closed_issues_is_noted(tmp_path):
    gh = FakeGh()
    data = json.loads(FIXTURE)
    data["data"]["repository"]["closed"]["pageInfo"]["hasNextPage"] = True
    gh.graphql = [json.dumps(data)]
    assert GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW).notes


def test_more_than_a_page_of_open_prs_is_noted(tmp_path):
    gh = FakeGh(answer(lambda found: found["openPrs"]["pageInfo"].update(hasNextPage=True)))
    (note,) = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW).notes
    assert "open PRs" in note


def test_a_full_page_of_merged_prs_inside_the_window_is_noted(tmp_path):
    def fill(found):
        found["donePrs"]["nodes"] = [dict(found["donePrs"]["nodes"][0], number=200 + n) for n in range(50)]

    read = GitHub(tmp_path / "cache.json", FakeGh(answer(fill))).read(REPO, now=NOW, **KW)
    assert len(read.notes) == 1 and "merged or closed" in read.notes[0]


def test_a_full_page_of_merged_prs_that_reaches_past_the_window_is_not_noted(tmp_path):
    def fill(found):
        newest, _, oldest = found["donePrs"]["nodes"]
        found["donePrs"]["nodes"] = [dict(newest, number=200 + n) for n in range(49)] + [oldest]

    assert GitHub(tmp_path / "cache.json", FakeGh(answer(fill))).read(REPO, now=NOW, **KW).notes == []


def test_a_failing_gh_raises_and_keeps_the_cache(tmp_path):
    gh = FakeGh()
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    before = (tmp_path / "cache.json").read_text()
    gh.fail = "gh: HTTP 502"
    with pytest.raises(GitHubError, match="502"):
        GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(minutes=1), **KW)
    assert (tmp_path / "cache.json").read_text() == before


def test_graphql_errors_raise(tmp_path):
    gh = FakeGh()
    gh.graphql = [json.dumps({"errors": [{"message": "rate limited"}]})]
    with pytest.raises(GitHubError, match="rate limited"):
        GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)


# --- pull requests ---


def test_a_full_read_parses_the_prs_and_codeowners(tmp_path):
    read = GitHub(tmp_path / "cache.json", FakeGh()).read(REPO, now=NOW, **KW)
    by = {pr.number: pr for pr in read.prs}
    assert all(pr.repo == HOMELAB for pr in read.prs)
    assert (by[12].state, by[11].state, by[10].state) == ("open", "merged", "closed")
    assert by[12].head_ref == "feat/101-a-change" and by[12].head_sha == HEAD
    assert by[12].merged_at is None and by[12].closed_at is None and by[12].merge_sha is None
    assert by[11].merged_at.isoformat() == "2026-11-23T09:00:00+00:00" and by[11].merge_sha == MERGE
    assert by[10].merged_at is None and by[10].closed_at.isoformat() == "2026-11-23T10:00:00+00:00" and by[10].merge_sha is None
    assert read.codeowners == "/kubernetes/apps/ @sometimeskind\n"


def test_a_repo_without_codeowners_has_none(tmp_path):
    gh = FakeGh(answer(lambda found: found.update(codeowners=None)))
    assert GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW).codeowners == ""


def test_a_ready_pr_is_not_a_draft_and_a_draft_is(tmp_path):
    assert not open_pr(tmp_path / "ready").is_draft
    assert open_pr(tmp_path / "draft", isDraft=True).is_draft


def test_a_merged_pr_is_not_a_draft_without_being_asked(tmp_path):
    # isDraft, mergeable, the reviews and the checks are asked for on open PRs only.
    read = GitHub(tmp_path / "cache.json", FakeGh()).read(REPO, now=NOW, **KW)
    done = next(pr for pr in read.prs if pr.number == 11)
    assert (done.is_draft, done.conflicting, done.checks, done.approved_by) == (False, False, "none", frozenset())


def test_a_bots_pr_is_authored_by_app_login(tmp_path):
    assert open_pr(tmp_path, author={"__typename": "Bot", "login": "renovate"}).author == "app/renovate"


def test_a_users_pr_is_authored_by_the_login(tmp_path):
    assert open_pr(tmp_path).author == "sometimeskind"


def test_a_deleted_accounts_pr_has_no_author(tmp_path):
    assert open_pr(tmp_path, author=None).author == ""


def test_a_pr_from_a_fork_is_marked(tmp_path):
    assert not open_pr(tmp_path / "own").from_fork
    assert open_pr(tmp_path / "fork", isCrossRepository=True).from_fork


def test_a_conflict_with_the_base_is_marked(tmp_path):
    assert open_pr(tmp_path, mergeable="CONFLICTING").conflicting


@pytest.mark.parametrize("mergeable", ["MERGEABLE", "UNKNOWN"])
def test_no_conflict_while_github_reports_none_or_has_not_computed_it(tmp_path, mergeable):
    assert not open_pr(tmp_path, mergeable=mergeable).conflicting


# --- the checks on the head ---


@pytest.mark.parametrize("conclusion", ["SUCCESS", "NEUTRAL", "SKIPPED"])
def test_a_check_run_that_passed_or_was_skipped_is_green(tmp_path, conclusion):
    assert open_pr(tmp_path, **checks(check(conclusion))).checks == "green"


@pytest.mark.parametrize("conclusion", ["FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"])
def test_a_check_run_that_did_not_pass_is_failed(tmp_path, conclusion):
    assert open_pr(tmp_path, **checks(check(), check(conclusion))).checks == "failed"


@pytest.mark.parametrize("state", ["QUEUED", "IN_PROGRESS"])
def test_a_check_run_that_has_not_finished_is_pending(tmp_path, state):
    assert open_pr(tmp_path, **checks(check(), check(None, status=state))).checks == "pending"


def test_a_commit_status_counts_like_a_check(tmp_path):
    assert open_pr(tmp_path / "ok", **checks(status("SUCCESS"))).checks == "green"
    assert open_pr(tmp_path / "pending", **checks(status("PENDING"))).checks == "pending"
    assert open_pr(tmp_path / "expected", **checks(status("EXPECTED"))).checks == "pending"
    assert open_pr(tmp_path / "failure", **checks(status("FAILURE"))).checks == "failed"
    assert open_pr(tmp_path / "error", **checks(check(), status("ERROR"))).checks == "failed"


def test_a_failed_check_wins_over_a_pending_one(tmp_path):
    assert open_pr(tmp_path, **checks(check(None, status="IN_PROGRESS"), check("FAILURE"), check())).checks == "failed"


def test_a_head_without_any_check_has_none(tmp_path):
    assert open_pr(tmp_path / "empty", **checks()).checks == "none"
    assert open_pr(tmp_path / "no-rollup", commits={"nodes": [{"commit": {"statusCheckRollup": None}}]}).checks == "none"


@pytest.mark.parametrize("state", ["SUCCESS", "FAILURE", "PENDING", "ERROR"])
def test_the_pipelines_own_verdict_is_not_a_check(tmp_path, state):
    # A `pending` verdict (a review queued, #3324) never holds back its own review.
    verdict = status(state, context="pipeline/review", description="review queued")
    assert open_pr(tmp_path / "alone", **checks(verdict)).checks == "none"
    assert open_pr(tmp_path / "beside", **checks(check(), verdict)).checks == "green"


def test_the_verdicts_description_is_read_with_it(tmp_path):
    verdict = status("PENDING", context="pipeline/review", description="review running")
    found = open_pr(tmp_path / "pending", **checks(check(), status("SUCCESS", description="other"), verdict))
    assert (found.verdict, found.verdict_description) == ("pending", "review running")
    assert open_pr(tmp_path / "none", **checks(check())).verdict_description is None


@pytest.mark.parametrize("state", ["SUCCESS", "FAILURE", "PENDING", "ERROR"])
def test_the_verdict_on_the_head_is_read_beside_the_checks(tmp_path, state):
    verdict = status(state, context="pipeline/review")
    assert open_pr(tmp_path, **checks(check(), status("SUCCESS"), verdict)).verdict == state.lower()


def test_a_head_without_the_verdict_has_none(tmp_path):
    assert open_pr(tmp_path / "other", **checks(check(), status("SUCCESS"))).verdict is None
    assert open_pr(tmp_path / "empty", **checks()).verdict is None
    assert open_pr(tmp_path / "no-rollup", commits={"nodes": [{"commit": {"statusCheckRollup": None}}]}).verdict is None


def test_a_merged_pr_has_no_verdict(tmp_path):
    read = GitHub(tmp_path / "cache.json", FakeGh()).read(REPO, now=NOW, **KW)
    assert [pr.verdict for pr in read.prs if pr.state != "open"] and all(pr.verdict is None for pr in read.prs if pr.state != "open")


def test_more_than_fifty_checks_are_pending_since_the_rest_was_not_read(tmp_path):
    assert open_pr(tmp_path, **checks(*[check()] * 50, total=51)).checks == "pending"


def test_exactly_fifty_green_checks_are_green(tmp_path):
    assert open_pr(tmp_path, **checks(*[check()] * 50)).checks == "green"


def test_a_failed_check_among_more_than_fifty_is_failed(tmp_path):
    assert open_pr(tmp_path, **checks(*[check()] * 49, check("FAILURE"), total=60)).checks == "failed"


# --- approvals ---


def approvals(*reviews):
    return {"latestOpinionatedReviews": {"nodes": list(reviews)}}


def test_an_approval_of_the_head_commit_counts(tmp_path):
    assert open_pr(tmp_path, **approvals(review())).approved_by == {"sometimeskind"}


def test_an_approval_of_an_older_commit_does_not_count(tmp_path):
    assert open_pr(tmp_path, **approvals(review(commit=OLD_HEAD))).approved_by == frozenset()


def test_a_review_that_asks_for_changes_is_no_approval(tmp_path):
    assert open_pr(tmp_path, **approvals(review("CHANGES_REQUESTED"))).approved_by == frozenset()


def dismissal(previous="APPROVED", actor="sometimeskind", author="sometimeskind", commit=HEAD):
    return {"actor": {"login": actor}, "previousReviewState": previous, "review": {"author": {"login": author}, "commit": {"oid": commit}}}


def dismissals(*events):
    return {"dismissals": {"nodes": list(events)}}


def test_an_approval_its_author_dismissed_on_the_head_is_withdrawn(tmp_path):
    # #3372: latestOpinionatedReviews drops a dismissed review; GitHub's ReviewDismissedEvent
    # keeps what it was, whose it was and the commit it was on.
    found = open_pr(tmp_path, **dismissals(dismissal()))
    assert found.approval_withdrawn_by == {"sometimeskind"} and found.approved_by == frozenset()


@pytest.mark.parametrize("actor", ["sometimeskind-pilot", "someone-else", None], ids=["the-app-on-a-base-change", "another-person", "a-deleted-account"])
def test_an_approval_of_the_head_is_withdrawn_whoever_dismissed_it(tmp_path, actor):
    # homelab#4737: GitHub dismisses the approval of a stacked PR when the PR below it merges
    # and its base changes, with whoever merged that one as the actor.
    event = dismissal() | {"actor": actor and {"login": actor}}
    assert open_pr(tmp_path, **dismissals(event)).approval_withdrawn_by == {"sometimeskind"}


@pytest.mark.parametrize(
    "event",
    [
        dismissal(previous="CHANGES_REQUESTED"),
        dismissal(commit=OLD_HEAD),
        dismissal(actor="renovate", commit=OLD_HEAD),
        dismissal() | {"review": None},
    ],
    ids=["changes-requested", "another-commit", "dismissed-by-a-push", "no-review"],
)
def test_a_dismissal_of_anything_but_an_approval_of_this_head_counts_for_nothing(tmp_path, event):
    assert open_pr(tmp_path, **dismissals(event)).approval_withdrawn_by == frozenset()


def test_no_dismissal_is_no_one(tmp_path):
    assert open_pr(tmp_path).approval_withdrawn_by == frozenset()


def approved_then(tmp_path, *events):
    """What the tripwire and the verdict writer decide in one pass, with no review on the board,
    for a head whose newest status is the approval's success and whose reviews were dismissed so."""
    success = status("SUCCESS", context="pipeline/review", description=verdicts.approval_description(HEAD))
    found = open_pr(tmp_path, **checks(check(), success), **dismissals(*events))
    return [action.kind for action in verdicts.decide_tripwire([found], [], config())], [
        (action.why, action.head) for action in verdicts.decide([found], [], config())
    ]


def test_an_approval_dismissed_by_a_base_change_does_not_trip_and_its_success_is_replaced(tmp_path):
    # homelab#4737: a stacked PR, whose approval GitHub dismisses in the App's name.
    assert approved_then(tmp_path, dismissal(actor="sometimeskind-pilot")) == ([], [(("error", "approval-dismissed"), HEAD)])


@pytest.mark.parametrize(
    "events",
    [
        (),
        (dismissal(actor="sometimeskind-pilot", commit=OLD_HEAD),),
        (dismissal(actor="sometimeskind-pilot", previous="CHANGES_REQUESTED"),),
        (dismissal(actor="sometimeskind-pilot", author="someone-else"),),
    ],
    ids=["never-approved", "another-commit", "not-an-approval", "not-the-operators"],
)
def test_the_approvals_success_with_no_dismissed_approval_of_the_operators_on_the_head_trips(tmp_path, events):
    assert approved_then(tmp_path, *events) == (["tripwire"], [])


def test_each_approver_of_the_head_is_named(tmp_path):
    reviews = approvals(review(), review(login="someone-else"), review(login="late", commit=OLD_HEAD))
    assert open_pr(tmp_path, **reviews).approved_by == {"sometimeskind", "someone-else"}


# --- the changed files ---


def test_the_changed_paths_are_read_and_complete(tmp_path):
    found = open_pr(tmp_path)
    assert found.files == ("kubernetes/apps/made-up.yaml", "docs/a-note.md") and found.files_complete


def test_past_a_hundred_changed_paths_the_list_is_not_complete(tmp_path):
    paths = [{"path": f"docs/made-up-{n}.md"} for n in range(100)]
    found = open_pr(tmp_path, files={"totalCount": 101, "nodes": paths})
    assert len(found.files) == 100 and not found.files_complete


def test_exactly_a_hundred_changed_paths_are_complete(tmp_path):
    paths = [{"path": f"docs/made-up-{n}.md"} for n in range(100)]
    assert open_pr(tmp_path, files={"totalCount": 100, "nodes": paths}).files_complete


@pytest.mark.parametrize(("change", "moved"), [("MODIFIED", False), ("ADDED", False), ("DELETED", False), ("RENAMED", True), ("COPIED", True)])
def test_a_renamed_or_copied_file_is_noted_since_its_old_path_is_not_read(tmp_path, change, moved):
    nodes = [{"path": "work/a.md", "changeType": "MODIFIED"}, {"path": "work/b.md", "changeType": change}]
    assert open_pr(tmp_path, files={"totalCount": 2, "nodes": nodes}).files_moved is moved


def test_a_pr_whose_files_github_does_not_give_has_none(tmp_path):
    found = open_pr(tmp_path, files=None)
    assert found.files == () and found.files_complete


# --- the Docs index PR's files past the first hundred (homelab#4874) ---


def index_files(count, last=None):
    """A Docs index PR's changed files as GraphQL lists them, the last one replaced by `last`."""
    files = [{"path": f"docs/made-up-{n}/README.md", "changeType": "MODIFIED"} for n in range(count)]
    return files if last is None else [*files[:-1], last]


def index_node(files, **fields):
    """The answer's fields for the Docs index PR: its first hundred files, and how many it has."""
    author = {"__typename": "Bot", "login": "sometimeskind-docs-index"}
    return {"author": author, "headRefName": "docs-index/trunk", "files": {"totalCount": len(files), "nodes": files[:100]}, **fields}


class PagedGh(FakeGh):
    """A fake `gh` that also answers the query for one PR's files, a hundred a page. `change`
    edits the answer of a page (by its number, from 0), or returns None for a failed request."""

    def __init__(self, graphql, files, change=None):
        super().__init__(graphql)
        self.paged, self.change, self.file_calls = files, change, []

    def __call__(self, args):
        # The one query without the PRs' fragments.
        if args[1] != "graphql" or "...pr" in args[3]:
            return super().__call__(args)
        self.file_calls.append(args)
        page = int(next((arg.removeprefix("cursor=") for arg in args if arg.startswith("cursor=")), "0"))
        more = len(self.paged) > 100 * (page + 1)
        pull = {
            "headRefOid": HEAD,
            "files": {
                "totalCount": len(self.paged),
                "pageInfo": {"hasNextPage": more, "endCursor": str(page + 1)},
                "nodes": self.paged[100 * page : 100 * (page + 1)],
            },
        }
        if self.change is not None:
            pull = self.change(page, pull)
        if pull is None:
            return subprocess.CompletedProcess(args, 1, "", "gh: HTTP 502")
        data = {"rateLimit": {"cost": 1, "remaining": 4999}, "repository": {"pullRequest": pull}}
        return subprocess.CompletedProcess(args, 0, json.dumps({"data": data}), "")


def index_gh(files, change=None, **fields):
    """A fake `gh` whose one open PR is the Docs index PR with these files."""
    return PagedGh(answer(lambda found: found["openPrs"]["nodes"][0].update(index_node(files, **fields))), files, change)


INDEX_SUCCESS = checks(check(), status("SUCCESS", context="pipeline/review"))


def index_judged(tmp_path, files, change=None, **fields):
    """What the verdict writer and the tripwire decide on the same read of a Docs index PR:
    the writer's for a head with no verdict, the tripwire's for one whose verdict is success."""
    bare = the_open_pr(GitHub(tmp_path / "bare.json", index_gh(files, change, **fields)).read(REPO, now=NOW, **KW))
    shown = the_open_pr(GitHub(tmp_path / "shown.json", index_gh(files, change, **fields, **INDEX_SUCCESS)).read(REPO, now=NOW, **KW))
    assert (bare.verdict, shown.verdict) == (None, "success")
    # A success there is never written again, nor replaced.
    assert verdicts.decide([shown], [], config()) == []
    return [action.why for action in verdicts.decide([bare], [], config())], [
        action.kind for action in verdicts.decide_tripwire([shown], [], config())
    ]


@pytest.mark.parametrize("count", [100, 101, 200, 250])
def test_a_docs_index_pr_over_a_hundred_files_gets_the_mechanical_success_and_does_not_trip(tmp_path, count):
    assert index_judged(tmp_path, index_files(count)) == ([("success",)], [])


@pytest.mark.parametrize(
    "last",
    [
        {"path": ".claude/rules/docs-pilot.md", "changeType": "MODIFIED"},
        {"path": "docs/pilot/diagram.png", "changeType": "ADDED"},
        {"path": "docs/pilot/README.md", "changeType": "RENAMED"},
        {"path": "docs/pilot/README.md", "changeType": "COPIED"},
    ],
    ids=["rule-file", "not-markdown", "renamed", "copied"],
)
def test_a_file_past_the_first_hundred_that_breaks_the_docs_index_rule_is_no_verdict(tmp_path, last):
    # A success there is not the factory's: it trips.
    assert index_judged(tmp_path, index_files(250, last)) == ([], ["tripwire"])


def failing(page):
    return lambda number, pull: None if number == page else pull


@pytest.mark.parametrize(
    "change",
    [
        failing(0),
        failing(2),
        lambda number, pull: {**pull, "headRefOid": NEW_HEAD} if number == 1 else pull,
        lambda number, pull: {**pull, "files": {**pull["files"], "totalCount": 251}},
        lambda number, pull: {**pull, "files": None},
    ],
    ids=["first-request-fails", "last-request-fails", "head-moved", "fewer-than-counted", "no-files"],
)
def test_a_docs_index_pr_whose_full_list_was_not_read_is_no_verdict_and_does_not_trip(tmp_path, change):
    # A failed request says nothing about a success the factory wrote: the next full read asks again.
    assert index_judged(tmp_path, index_files(250), change) == ([], [])


def test_an_unread_list_backs_no_success_the_first_hundred_files_already_refuse(tmp_path):
    files = [{"path": "factory/factory.toml", "changeType": "MODIFIED"}, *index_files(249)]
    assert index_judged(tmp_path, files, failing(0)) == ([], ["tripwire"])


def test_a_docs_index_pr_too_large_to_read_is_no_verdict(tmp_path):
    # Its size is the PR's own, not a failed request: a success there trips.
    files = index_files(2001)
    assert index_judged(tmp_path, files) == ([], ["tripwire"])
    gh = index_gh(files)
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    assert gh.file_calls == []


def test_the_files_are_read_a_page_at_a_time_and_kept_in_the_cache(tmp_path):
    files = index_files(250)
    gh = index_gh(files)
    hub = GitHub(tmp_path / "cache.json", gh)
    read = hub.read(REPO, now=NOW, **KW)
    found = the_open_pr(read)
    assert found.files == tuple(entry["path"] for entry in files) and found.files_complete and read.notes == []
    assert [[arg for arg in call if arg.startswith("cursor=")] for call in gh.file_calls] == [[], ["cursor=1"], ["cursor=2"]]
    assert all("number=12" in call and "owner=sometimeskind" in call and "name=homelab" in call for call in gh.file_calls)
    # The repo's query is 6 points, and each page one.
    assert (hub.graphql_calls, hub.graphql_cost) == (4, 9)
    again = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(minutes=1), **KW)
    assert again.source == "cache" and the_open_pr(again) == found and len(gh.file_calls) == 3


def test_a_list_that_was_not_read_is_noted_and_asked_for_at_the_next_full_read(tmp_path):
    gh = index_gh(index_files(110), failing(1))
    read = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    (note,) = read.notes
    assert note.startswith("#12:") and not the_open_pr(read).files_complete
    gh.change = None
    again = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(minutes=30), **KW)
    assert again.notes == [] and the_open_pr(again).files_complete


@pytest.mark.parametrize(
    "fields",
    [{"author": {"__typename": "User", "login": "sometimeskind"}}, {"isCrossRepository": True}],
    ids=["another-author", "a-fork"],
)
def test_any_other_pr_over_a_hundred_files_keeps_its_cut_list(tmp_path, fields):
    gh = index_gh(index_files(110), **fields)
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW))
    assert len(found.files) == 100 and not found.files_complete and gh.file_calls == []


def test_the_one_pr_read_has_the_docs_index_prs_full_list_too(tmp_path):
    files = index_files(110)
    found = GitHub(tmp_path / "cache.json", PagedGh(one_pr(**index_node(files)), files)).pull_request(HOMELAB, 12, HOMELAB)
    assert len(found.files) == 110 and found.files_complete


# --- digest-only: a dependency PR's diff (#3001) ---

OLD_DIGEST, NEW_DIGEST = "1" * 64, "2" * 64


def image_line(digest, tag="3.27.2", name="ghcr.io/sometimeskind/proton-bridge"):
    return f"        image: {name}:{tag}@sha256:{digest}"


def patch(*pairs, context=True):
    """A unified diff hunk replacing each (old, new) line in turn, inside context lines."""
    lines = ["@@ -26,7 +26,7 @@ spec:"] + (["       containers:"] if context else [])
    for old, new in pairs:
        lines += [f"-{old}" if old is not None else None, f"+{new}" if new is not None else None]
    lines += ["         lifecycle:"] if context else []
    return "\n".join(line for line in lines if line is not None)


def changed(text, status="modified", filename="kubernetes/mail/bridge.yaml"):
    return {"filename": filename, "status": status, "patch": text}


DIGEST_SWAP = changed(patch((image_line(OLD_DIGEST), image_line(NEW_DIGEST))))


def bot_commit(login="renovate[bot]", committer="web-flow", verified=True):
    return {"author": {"login": login}, "committer": {"login": committer}, "commit": {"verification": {"verified": verified}}}


def pushed(login="renovate[bot]", after=HEAD, kind="push"):
    """The activity API's newest change on a branch."""
    return [{"activity_type": kind, "after": after, "actor": {"login": login}}]


def compared(files, commits=None, total=None):
    """The compare API's answer: its files, and its commits (one of Renovate's by default)."""
    commits = [bot_commit()] if commits is None else commits
    return {"files": files, "commits": commits, "total_commits": len(commits) if total is None else total}


@pytest.mark.parametrize(
    "files",
    [
        [DIGEST_SWAP],
        [DIGEST_SWAP, changed(patch((f"FROM python:3.15-slim@sha256:{OLD_DIGEST}", f"FROM python:3.15-slim@sha256:{NEW_DIGEST}")), filename="docker/x/Dockerfile")],
        [changed(patch((image_line(OLD_DIGEST, tag="latest"), image_line(NEW_DIGEST, tag="latest")), (image_line(OLD_DIGEST, name="b"), image_line(NEW_DIGEST, name="b"))))],
        [changed(patch((image_line(OLD_DIGEST), image_line(NEW_DIGEST))) + "\n\\ No newline at end of file")],
    ],
    ids=["one-line", "two-files", "two-lines-in-a-run", "no-newline-marker"],
)
def test_lines_that_differ_only_in_their_digest_are_digest_only(files):
    assert github.digest_only(files)


@pytest.mark.parametrize(
    "files",
    [
        [],
        [changed(patch((image_line(OLD_DIGEST, tag="3.27.2"), image_line(NEW_DIGEST, tag="3.27.3"))))],
        [changed(patch(("        image: ghcr.io/x/y:1.0", image_line(NEW_DIGEST, tag="1.0"))))],
        [changed(patch(("        replicas: 1", "        replicas: 2")))],
        [changed(patch((image_line(OLD_DIGEST), image_line(NEW_DIGEST)), (None, "        privileged: true")))],
        [changed(patch((image_line(OLD_DIGEST), None)))],
        [DIGEST_SWAP, changed(patch(("a", "b")), filename="renovate.json")],
        [changed(patch((image_line(OLD_DIGEST), image_line(NEW_DIGEST))), status="added")],
        [changed(patch((image_line(OLD_DIGEST), image_line(NEW_DIGEST))), status="renamed")],
        [{"filename": "kubernetes/mail/bridge.yaml", "status": "modified"}],
        [DIGEST_SWAP] * 300,
        [changed(patch((image_line(OLD_DIGEST), image_line(NEW_DIGEST) + "\v        privileged: true")))],
        [changed(patch((image_line(OLD_DIGEST), "        image: ghcr.io/sometimeskind/proton-bridge:3.27.2@sha256:")))],
        [changed(patch((image_line(OLD_DIGEST), image_line(NEW_DIGEST) + f"@sha256:{NEW_DIGEST}")))],
    ],
    ids=[
        "no-files", "tag-too", "pin", "not-an-image", "line-added", "line-removed", "another-file", "added", "renamed",
        "no-patch", "files-cut", "vertical-tab", "digest-cut", "digest-added",
    ],
)
def test_any_other_change_is_not_digest_only(files):
    assert not github.digest_only(files)


def bot_pr(**fields):
    """The fixture's open PR as Renovate's, with every file modified."""
    nodes = [{"path": "kubernetes/mail/bridge.yaml", "changeType": "MODIFIED"}]
    base = {"author": {"__typename": "Bot", "login": "renovate"}, "baseRefName": "trunk", "files": {"totalCount": 1, "nodes": nodes}}
    gh = FakeGh(answer(lambda found: found["openPrs"]["nodes"][0].update(base | fields)))
    login = (base | fields)["author"]
    gh.activity = pushed(f"{login['login']}[bot]" if login and login.get("__typename") == "Bot" else "x", after=fields.get("headRefOid", HEAD))
    return gh


def the_open_pr(read):
    (found,) = [pr for pr in read.prs if pr.state == "open"]
    return found


def compares(gh):
    return [args for args in gh.calls if "/compare/" in args[1]]


def test_a_prs_title_and_labels_are_read_for_its_update_type(tmp_path):
    gh = bot_pr(title="Update made-up to v1.2.4", labels={"nodes": [{"name": "update:patch"}, {"name": "manual-review"}]})
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW))
    assert found.title == "Update made-up to v1.2.4"
    assert found.labels == {"update:patch", "manual-review"}


def test_a_pr_node_without_labels_reads_as_none(tmp_path):
    # A node from before CACHE_VERSION 5, or a fixture without them.
    gh = bot_pr(labels=None)
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).labels == frozenset()


def test_a_dependency_prs_head_is_compared_by_its_sha(tmp_path):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    hub = GitHub(tmp_path / "cache.json", gh)
    assert the_open_pr(hub.read(REPO, now=NOW, **KW)).digest_only
    assert compares(gh) == [["api", f"repos/{HOMELAB}/compare/trunk...{HEAD}"]]
    assert [a for a in gh.calls if "/activity?" in a[1]] == [["api", f"repos/{HOMELAB}/activity?ref=refs%2Fheads%2Ffeat%2F101-a-change&per_page=1"]]
    # Three probes, the compare, the activity and the branch list.
    assert hub.rest_calls == 6


def test_a_dependency_pr_with_another_change_is_not_digest_only(tmp_path):
    gh = bot_pr()
    gh.compare[HEAD] = compared([changed(patch(("a", "b")))])
    assert not the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).digest_only


@pytest.mark.parametrize(
    "fields",
    [
        {"author": {"__typename": "User", "login": "sometimeskind"}},
        {"author": {"__typename": "Bot", "login": "sometimeskind-pilot"}},
        {"isCrossRepository": True},
        {"baseRefName": None},
    ],
    ids=["user", "pilot-app", "fork", "no-base"],
)
def test_no_diff_is_asked_for_where_the_rule_cannot_apply(tmp_path, fields):
    gh = bot_pr(**fields)
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    assert not the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).digest_only
    # Not a dependency PR's: one request for its patch ID (#3520), and none for a fork's or
    # without a base.
    asked = [] if fields.get("isCrossRepository") or "baseRefName" in fields else [["api", f"repos/{HOMELAB}/compare/trunk...{HEAD}"]]
    assert compares(gh) == asked


@pytest.mark.parametrize(
    "files",
    [
        {"totalCount": 1, "nodes": [{"path": "kubernetes/x.yaml", "changeType": "ADDED"}]},
        {"totalCount": 101, "nodes": [{"path": "kubernetes/x.yaml", "changeType": "MODIFIED"}]},
    ],
    ids=["file-added", "files-cut"],
)
def test_a_pr_the_rule_rules_out_is_still_compared_for_its_version_lines(tmp_path, files):
    gh = bot_pr(files=files)
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW))
    assert not found.digest_only and len(compares(gh)) == 1
    assert not [a for a in gh.calls if "/activity?" in a[1]]


def test_dependabot_counts_as_renovate_does(tmp_path):
    gh = bot_pr(author={"__typename": "Bot", "login": "dependabot"})
    gh.compare[HEAD] = compared([DIGEST_SWAP], [bot_commit("dependabot[bot]")])
    gh.activity = pushed("dependabot[bot]")
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).digest_only


def test_a_heads_answer_is_reused_at_the_next_full_read_and_kept_in_the_cache(tmp_path):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    # A new process, past `full_read`: a full read, and the head's diff is not asked again.
    cached = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(hours=1), **KW)
    assert the_open_pr(cached).digest_only and len(compares(gh)) == 1 and len(gh.graphql_calls()) == 2


def test_the_images_a_dependency_pr_pins_are_read_from_its_added_lines_and_kept(tmp_path):
    # homelab#3152: the new pin only, as the line has it, and again from the cache's answer.
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    pinned = (("ghcr.io/sometimeskind/proton-bridge:3.27.2", f"sha256:{NEW_DIGEST}"),)
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).image_pins == pinned
    again = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(hours=1), **KW)
    assert the_open_pr(again).image_pins == pinned and len(compares(gh)) == 1


def test_a_cached_read_keeps_the_answer(tmp_path):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    hub = GitHub(tmp_path / "cache.json", gh)
    hub.read(REPO, now=NOW, **KW)
    again = hub.read(REPO, now=NOW + timedelta(minutes=1), **KW)
    assert again.source == "cache" and the_open_pr(again).digest_only and len(compares(gh)) == 1


def test_a_new_head_is_compared_again(tmp_path):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    moved = bot_pr(headRefOid=NEW_HEAD)
    moved.compare[NEW_HEAD] = compared([changed(patch(("a", "b")))])
    moved.calls, moved.etag = [], gh.etag
    found = the_open_pr(GitHub(tmp_path / "cache.json", moved).read(REPO, now=NOW + timedelta(hours=1), **KW))
    assert not found.digest_only and compares(moved) == [["api", f"repos/{HOMELAB}/compare/trunk...{NEW_HEAD}"]]


def test_a_failed_compare_is_not_digest_only_and_is_asked_again(tmp_path):
    gh = bot_pr()
    hub = GitHub(tmp_path / "cache.json", gh)
    assert not the_open_pr(hub.read(REPO, now=NOW, **KW)).digest_only
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(hours=1), **KW)).digest_only
    assert len(compares(gh)) == 2


def test_the_merge_scripts_read_compares_an_open_dependency_pr_too(tmp_path):
    def one(found):
        found["pullRequest"] = found["openPrs"]["nodes"][0] | {
            "author": {"__typename": "Bot", "login": "renovate"},
            "baseRefName": "trunk",
            "files": {"totalCount": 1, "nodes": [{"path": "kubernetes/mail/bridge.yaml", "changeType": "MODIFIED"}]},
        }

    gh = FakeGh(answer(one))
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    gh.activity = pushed()
    found = GitHub(tmp_path / "cache.json", gh).pull_request(HOMELAB, 12, HOMELAB)
    assert found.digest_only
    # Its pins too (homelab#3152): the merge check judges them on this read.
    assert found.image_pins == (("ghcr.io/sometimeskind/proton-bridge:3.27.2", f"sha256:{NEW_DIGEST}"),)


# --- patch IDs: a review's pass over a rebase (#3520) ---


def user_pr(**fields):
    """The fixture's open PR as a session's: by the operator, from trunk."""
    base = {"author": {"__typename": "User", "login": "sometimeskind"}, "baseRefName": "trunk"}
    return FakeGh(answer(lambda found: found["openPrs"]["nodes"][0].update(base | fields)))


def hunk(start, *lines, where="def tick():"):
    """A hunk at line `start`, with `where` as git's function context after its header."""
    header = f"@@ -{start},3 +{start},3 @@ {where}" if where else f"@@ -{start},3 +{start},3 @@"
    return "\n".join([header, *lines])


CHANGE = [changed(hunk(10, " a", "-b", "+c", " d"), filename="factory/x.py")]


def test_a_patch_id_leaves_out_the_line_numbers_and_the_order_of_files():
    moved = [changed(hunk(40, " a", "-b", "+c", " d"), filename="factory/x.py")]
    assert github.patch_id(CHANGE) == github.patch_id(moved) is not None
    two = [*CHANGE, changed(hunk(1, "+e"), filename="docs/y.md")]
    assert github.patch_id(two) == github.patch_id(list(reversed(two))) != github.patch_id(CHANGE)


@pytest.mark.parametrize("where", ["def tick():", ""], ids=["function", "no-function"])
def test_a_patch_id_keeps_the_hunks_function_context(where):
    # #3541: the same hunk text in another function, with the same three lines around it, is
    # another change. Its line numbers alone still are not.
    here = [changed(hunk(10, " a", "-b", "+c", " d", where=where), filename="factory/x.py")]
    moved = [changed(hunk(40, " a", "-b", "+c", " d", where=where), filename="factory/x.py")]
    elsewhere = [changed(hunk(10, " a", "-b", "+c", " d", where="def other():"), filename="factory/x.py")]
    assert github.patch_id(here) == github.patch_id(moved) != github.patch_id(elsewhere)


@pytest.mark.parametrize(
    "files",
    [
        [changed(hunk(10, " a", "-b", "+ c", " d"), filename="factory/x.py")],
        [changed(hunk(10, " z", "-b", "+c", " d"), filename="factory/x.py")],
        [changed(hunk(10, " a", "-b", "+c", " d"), filename="factory/y.py")],
        [changed(hunk(10, " a", "-b", "+c", " d"), filename="factory/x.py", status="added")],
    ],
    ids=["whitespace", "context", "file", "status"],
)
def test_a_patch_id_keeps_whitespace_context_names_and_status(files):
    assert github.patch_id(files) != github.patch_id(CHANGE)


@pytest.mark.parametrize(
    "files",
    [[], [{"filename": "a.png", "status": "modified"}], [changed(hunk(1, "+x"), filename=f"f{n}") for n in range(300)]],
    ids=["none", "no-patch", "cut"],
)
def test_a_diff_without_every_patch_has_no_patch_id(files):
    assert github.patch_id(files) is None


def test_a_sessions_pr_has_its_heads_patch_id_read_once(tmp_path):
    gh = user_pr()
    gh.compare[HEAD] = compared(CHANGE)
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW))
    assert found.patch_ids == ((HEAD, github.patch_id(CHANGE)),)
    # A new process, past `full_read`: the head's ID is the cache's.
    again = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(hours=1), **KW))
    assert again.patch_ids == found.patch_ids and len(compares(gh)) == 1


OLD_HEAD = "c" * 40
MOVED = [changed(hunk(40, " a", "-b", "+c", " d"), filename="factory/x.py")]


def test_a_new_head_keeps_the_ids_of_the_heads_a_review_names(tmp_path):
    gh = user_pr()
    gh.compare[HEAD] = compared(CHANGE)
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    moved = user_pr(headRefOid=NEW_HEAD)
    moved.compare[NEW_HEAD] = compared(MOVED)
    later = NOW + timedelta(hours=1)
    found = the_open_pr(GitHub(tmp_path / "cache.json", moved).read(REPO, now=later, reviewed_heads={12: {HEAD}}, **KW))
    assert dict(found.patch_ids) == {NEW_HEAD: github.patch_id(CHANGE), HEAD: github.patch_id(CHANGE)}
    assert compares(moved) == [["api", f"repos/{HOMELAB}/compare/trunk...{NEW_HEAD}"]]
    assert not found.patch_ids_unread


def test_a_head_no_review_names_is_dropped_with_the_closed_prs(tmp_path):
    gh = user_pr()
    gh.compare[HEAD] = compared(CHANGE)
    node = {"number": 12, "headRefOid": HEAD, "baseRefName": "trunk", "author": {"login": "sometimeskind"}}
    cached = {"12": {OLD_HEAD: ["old", "trunk"], NEW_HEAD: ["new", "trunk"]}, "13": {HEAD: ["id", "trunk"]}}
    found = GitHub(tmp_path / "cache.json", gh)._patch_ids(HOMELAB, [node], cached, {12: {NEW_HEAD}, 13: {HEAD}})
    assert found == ({"12": {HEAD: [github.patch_id(CHANGE), "trunk"], NEW_HEAD: ["new", "trunk"]}}, [])


def test_a_cached_id_of_the_older_shape_is_read_again(tmp_path):
    # A cache from before #3541 kept a bare ID, with no base and under the older rule.
    gh = user_pr()
    gh.compare[HEAD] = compared(CHANGE)
    node = {"number": 12, "headRefOid": HEAD, "baseRefName": "trunk", "author": {"login": "sometimeskind"}}
    found = GitHub(tmp_path / "cache.json", gh)._patch_ids(HOMELAB, [node], {"12": {HEAD: "old"}}, {})
    assert found == ({"12": {HEAD: [github.patch_id(CHANGE), "trunk"]}}, []) and len(compares(gh)) == 1


def test_a_lost_cache_reads_the_reviewed_heads_ids_again(tmp_path):
    # The head a review passed is no longer the PR's, and nothing kept its ID: its diff from
    # the merge base is asked for again (#3520, so the tripwire still finds the carry).
    moved = user_pr(headRefOid=NEW_HEAD)
    moved.compare[NEW_HEAD], moved.compare[HEAD] = compared(MOVED), compared(CHANGE)
    found = the_open_pr(GitHub(tmp_path / "cache.json", moved).read(REPO, now=NOW, reviewed_heads={12: {HEAD}}, **KW))
    assert dict(found.patch_ids) == {NEW_HEAD: github.patch_id(CHANGE), HEAD: github.patch_id(CHANGE)}
    assert len(compares(moved)) == 2


def test_each_id_is_kept_with_its_base(tmp_path):
    gh = user_pr()
    gh.compare[HEAD] = compared(CHANGE)
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW))
    assert found.base_ref == "trunk" and found.patch_bases == ((HEAD, "trunk"),)


def test_a_retargeted_prs_ids_are_dropped_and_not_read_against_the_new_base(tmp_path):
    # #3541: the PR's base is another branch now. The ID read against the old one is dropped,
    # and its head keeps that base, so it is not compared against the new one (where it may
    # match a new head the review never saw). The new head is read against the base now.
    gh = user_pr()
    gh.compare[HEAD] = compared(CHANGE)
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    moved = user_pr(headRefOid=NEW_HEAD, baseRefName="release")
    moved.compare[NEW_HEAD], moved.compare[HEAD] = compared(CHANGE), compared(CHANGE)
    later = NOW + timedelta(hours=1)
    found = the_open_pr(GitHub(tmp_path / "cache.json", moved).read(REPO, now=later, reviewed_heads={12: {HEAD}}, **KW))
    assert found.base_ref == "release" and not found.patch_ids_unread
    assert dict(found.patch_ids) == {NEW_HEAD: github.patch_id(CHANGE), HEAD: None}
    assert dict(found.patch_bases) == {NEW_HEAD: "release", HEAD: "trunk"}
    assert compares(moved) == [["api", f"repos/{HOMELAB}/compare/release...{NEW_HEAD}"]]
    # The next full read keeps it so, and asks for nothing.
    again = the_open_pr(GitHub(tmp_path / "cache.json", moved).read(REPO, now=later + timedelta(hours=1), reviewed_heads={12: {HEAD}}, **KW))
    assert dict(again.patch_ids) == dict(found.patch_ids) and dict(again.patch_bases) == dict(found.patch_bases)
    assert len(compares(moved)) == 1


@pytest.mark.parametrize("failed", [HEAD, OLD_HEAD], ids=["head", "reviewed-head"])
def test_a_failed_compare_leaves_the_head_out_and_is_asked_again(tmp_path, failed):
    gh = user_pr()
    gh.compare[HEAD], gh.compare[OLD_HEAD] = compared(CHANGE), compared(CHANGE)
    del gh.compare[failed]
    reviewed = {12: {OLD_HEAD}}
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, reviewed_heads=reviewed, **KW))
    assert failed not in dict(found.patch_ids) and found.patch_ids_unread
    gh.compare[failed] = compared(CHANGE)
    later = NOW + timedelta(hours=1)
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=later, reviewed_heads=reviewed, **KW))
    assert dict(found.patch_ids) == {HEAD: github.patch_id(CHANGE), OLD_HEAD: github.patch_id(CHANGE)}
    assert not found.patch_ids_unread


def test_a_dependency_prs_head_has_its_patch_id_from_the_digest_rules_diff(tmp_path):
    # #3520's second PR: the bots rebase every open PR after a merge to trunk, so theirs carry
    # a pass too. The head's ID comes from the compare the digest rule makes; a reviewed head
    # the cache lacks is asked for as any PR's.
    gh = bot_pr()
    gh.compare[HEAD], gh.compare[OLD_HEAD] = compared([DIGEST_SWAP]), compared([DIGEST_SWAP])
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, reviewed_heads={12: {OLD_HEAD}}, **KW))
    assert dict(found.patch_ids) == {HEAD: github.patch_id([DIGEST_SWAP]), OLD_HEAD: github.patch_id([DIGEST_SWAP])}
    assert found.digest_only and not found.patch_ids_unread
    assert sorted(compares(gh)) == sorted([
        ["api", f"repos/{HOMELAB}/compare/trunk...{HEAD}"], ["api", f"repos/{HOMELAB}/compare/trunk...{OLD_HEAD}"],
    ])
    # What the digest rule left on the node for the ID is not kept with it.
    assert github._HEAD_PATCH not in (tmp_path / "cache.json").read_text()
    # The next full read has both from the cache.
    again = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(hours=1), reviewed_heads={12: {OLD_HEAD}}, **KW))
    assert again.patch_ids == found.patch_ids and len(compares(gh)) == 2


def test_a_dependency_prs_failed_compare_leaves_its_head_unread_and_is_not_asked_twice(tmp_path):
    gh = bot_pr()
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW))
    assert found.patch_ids == () and found.patch_ids_unread and len(compares(gh)) == 1
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    again = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(hours=1), **KW))
    assert dict(again.patch_ids) == {HEAD: github.patch_id([DIGEST_SWAP])} and not again.patch_ids_unread
    assert len(compares(gh)) == 2


def test_a_cached_digest_answer_without_the_heads_id_asks_for_the_id(tmp_path):
    # A cache from before dependency PRs had patch IDs: the digest rule's answer is kept, and
    # the head's ID is read once by its own request.
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    cache = json.loads((tmp_path / "cache.json").read_text())
    cache[HOMELAB]["data"]["patchIds"] = {}
    (tmp_path / "cache.json").write_text(json.dumps(cache))
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(hours=1), **KW))
    assert dict(found.patch_ids) == {HEAD: github.patch_id([DIGEST_SWAP])} and found.digest_only
    assert len(compares(gh)) == 2


def test_the_merge_scripts_read_has_a_dependency_prs_patch_ids(tmp_path):
    gh = FakeGh(answer(merge_read))
    gh.compare[HEAD], gh.compare[OLD_HEAD] = compared([DIGEST_SWAP]), compared([DIGEST_SWAP])
    gh.activity = pushed()
    found = GitHub(tmp_path / "cache.json", gh).pull_request(HOMELAB, 12, HOMELAB, {OLD_HEAD})
    assert dict(found.patch_ids) == {HEAD: github.patch_id([DIGEST_SWAP]), OLD_HEAD: github.patch_id([DIGEST_SWAP])}
    assert found.digest_only and not found.patch_ids_unread and len(compares(gh)) == 2


def sessions_pr_read(**fields):
    def one(found):
        found["pullRequest"] = found["openPrs"]["nodes"][0] | {
            "author": {"__typename": "User", "login": "sometimeskind"}, "baseRefName": "trunk", **fields,
        }

    return FakeGh(answer(one))


def test_the_merge_scripts_read_has_the_cached_ids_and_its_heads(tmp_path):
    gh = user_pr()
    gh.compare[HEAD] = compared(CHANGE)
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    again = sessions_pr_read(headRefOid=NEW_HEAD)
    again.compare[NEW_HEAD] = compared(MOVED)
    found = GitHub(tmp_path / "cache.json", again).pull_request(HOMELAB, 12, HOMELAB, {HEAD})
    assert dict(found.patch_ids) == {HEAD: github.patch_id(CHANGE), NEW_HEAD: github.patch_id(CHANGE)}
    assert len(compares(again)) == 1


def test_the_merge_scripts_read_asks_for_a_reviewed_head_the_cache_lacks(tmp_path):
    again = sessions_pr_read(headRefOid=NEW_HEAD)
    again.compare[NEW_HEAD], again.compare[HEAD] = compared(MOVED), compared(CHANGE)
    found = GitHub(tmp_path / "cache.json", again).pull_request(HOMELAB, 12, HOMELAB, {HEAD})
    assert dict(found.patch_ids) == {HEAD: github.patch_id(CHANGE), NEW_HEAD: github.patch_id(CHANGE)}
    del again.compare[HEAD]
    assert GitHub(tmp_path / "other.json", again).pull_request(HOMELAB, 12, HOMELAB, {HEAD}).patch_ids_unread


def test_the_ids_of_heads_only_old_reviews_name_are_read_once_between_full_reads(tmp_path):
    # homelab#4634: the read keeps no ID of a head whose review left the item lookback.
    gh = user_pr(headRefOid=NEW_HEAD)
    gh.compare[NEW_HEAD], gh.compare[HEAD] = compared(MOVED), compared(CHANGE)
    reader = GitHub(tmp_path / "cache.json", gh)
    found = reader.read_patch_ids(the_open_pr(reader.read(REPO, now=NOW, **KW)), {NEW_HEAD, HEAD})
    assert dict(found.patch_ids) == {NEW_HEAD: github.patch_id(CHANGE), HEAD: github.patch_id(CHANGE)}
    assert dict(found.patch_bases) == {NEW_HEAD: "trunk", HEAD: "trunk"} and not found.patch_ids_unread
    assert len(compares(gh)) == 2
    # The next tick, a new process, has it from the cache.
    soon = GitHub(tmp_path / "cache.json", gh)
    again = the_open_pr(soon.read(REPO, now=NOW + timedelta(minutes=1), **KW))
    assert dict(again.patch_ids) == dict(found.patch_ids)
    assert soon.read_patch_ids(again, {NEW_HEAD, HEAD}) == again and len(compares(gh)) == 2


def test_an_old_reviews_head_github_does_not_answer_for_is_unread(tmp_path):
    gh = user_pr(headRefOid=NEW_HEAD)
    gh.compare[NEW_HEAD] = compared(MOVED)
    reader = GitHub(tmp_path / "cache.json", gh)
    found = reader.read_patch_ids(the_open_pr(reader.read(REPO, now=NOW, **KW)), {HEAD})
    assert found.patch_ids_unread and HEAD not in dict(found.patch_ids)


# --- the issues a PR references ---


@pytest.mark.parametrize("body", ["Refs #101", "Closes #101", "closes: #101", "Fixes #101", "Resolved #101", "Ref #101"])
def test_a_keyword_and_a_number_reference_the_issue_in_the_issue_repo(tmp_path, body):
    assert open_pr(tmp_path, body=body).issues == (101,)


def test_the_issue_repo_may_be_spelled_out_there(tmp_path):
    assert open_pr(tmp_path, body="Refs sometimeskind/homelab#101").issues == (101,)


def test_a_list_after_one_keyword_references_each_in_the_order_the_body_names_them(tmp_path):
    assert open_pr(tmp_path, body="Refs #103, #101 and #102.\n\nCloses #90, refs #101").issues == (103, 101, 102, 90)


def test_a_number_without_a_keyword_is_no_reference(tmp_path):
    assert open_pr(tmp_path, body="Like #101, and see #102. A fix for the #103 case.").issues == ()


def test_another_repos_issue_is_no_reference(tmp_path):
    assert open_pr(tmp_path, body="Refs music-pipeline#101, closes sometimeskind/music-pipeline#102").issues == ()


def test_a_pr_without_a_body_references_nothing(tmp_path):
    assert open_pr(tmp_path, body=None).issues == ()


def test_in_a_satellite_only_a_reference_that_names_the_issue_repo_counts(tmp_path):
    # A bare number there is the satellite's own issue.
    body = "Refs homelab#101 and sometimeskind/homelab#102\n\nCloses #7, refs #8"
    assert open_pr(tmp_path, SATELLITE, body=body).issues == (101, 102)


def test_a_reference_inside_a_code_span_or_block_is_ignored(tmp_path):
    body = "The body says `Refs #101`.\n\n```\nCloses #102\n```\n\n~~~\nFixes #103\n~~~\n\nRefs #104"
    assert open_pr(tmp_path, body=body).issues == (104,)


def test_an_issue_github_links_as_closing_is_referenced(tmp_path):
    linked = {"nodes": [{"number": 105, "repository": {"nameWithOwner": HOMELAB}}]}
    assert open_pr(tmp_path, body="Refs #101", closingIssuesReferences=linked).issues == (101, 105)


def test_the_issues_the_body_names_come_before_githubs_links_which_go_by_number(tmp_path):
    linked = {"nodes": [{"number": number, "repository": {"nameWithOwner": HOMELAB}} for number in (90, 105, 80, 101)]}
    assert open_pr(tmp_path, body="Refs #105 and #101", closingIssuesReferences=linked).issues == (105, 101, 80, 90)


def test_a_closing_link_to_another_repos_issue_is_not(tmp_path):
    linked = {"nodes": [{"number": 7, "repository": {"nameWithOwner": MUSIC}}]}
    assert open_pr(tmp_path, SATELLITE, body="", closingIssuesReferences=linked).issues == ()


def test_body_refs_reads_the_same_grammar_directly():
    assert list(body_refs("Closes #12 and #13", HOMELAB, HOMELAB)) == [12, 13]
    assert list(body_refs("Closes #12 and homelab#13", MUSIC, HOMELAB)) == []
    assert list(body_refs("Closes homelab#13", MUSIC, HOMELAB)) == [13]


# --- the lookback on merged and closed PRs ---


def test_a_pr_merged_or_closed_before_the_lookback_is_dropped(tmp_path):
    read = GitHub(tmp_path / "cache.json", FakeGh()).read(REPO, now=NOW, **KW)
    # PR 9 was merged four days ago.
    assert sorted(pr.number for pr in read.prs) == [10, 11, 12]


def test_an_open_pr_is_kept_however_old(tmp_path):
    read = GitHub(tmp_path / "cache.json", FakeGh()).read(REPO, now=NOW + timedelta(days=90), **KW)
    assert [pr.number for pr in read.prs] == [12]


def test_the_lookback_is_cut_again_on_a_read_from_the_cache(tmp_path):
    gh = FakeGh()
    kw = dict(KW, full_read=timedelta(days=2))
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **kw)
    # PR 11 was merged at 09:00 and PR 10 closed at 10:00 the day before: at 09:30 two days on only 10 is left.
    read = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(hours=21, minutes=30), **kw)
    assert read.source == "cache" and sorted(pr.number for pr in read.prs) == [10, 12]


# --- the issue files of a review run's kit ---


class FakeView:
    """Answers `gh pr view`, `gh issue view --json`, the REST read of an issue's comments, one
    comment a page, and the GraphQL read of an issue's parent. `parents` has the parent of each
    sub-issue, as (repo, number); a number in `pulls` is a pull request's, which has none."""

    def __init__(self, pr, issues, comments=(), parents=None, pulls=()):
        self.pr, self.issues, self.comments, self.calls = pr, issues, list(comments), []
        self.parents, self.pulls = parents or {}, pulls

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["pr", "view"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(self.pr), "")
        if args[:2] == ["api", "graphql"]:
            (number,) = (int(value.removeprefix("number=")) for value in args if value.startswith("number="))
            repo, parent = self.parents.get(number, ("", None))
            link = parent and {"number": parent, "repository": {"nameWithOwner": repo}}
            node = {} if number in self.pulls else {"parent": link}
            return subprocess.CompletedProcess(args, 0, json.dumps({"data": {"repository": {"issueOrPullRequest": node}}}), "")
        if args[0] == "api":
            return subprocess.CompletedProcess(args, 0, json.dumps([[comment] for comment in self.comments]), "")
        found = self.issues.get(int(args[2]))
        if found is None:
            return subprocess.CompletedProcess(args, 1, "", "GraphQL: Could not resolve to an Issue")
        return subprocess.CompletedProcess(args, 0, json.dumps(found), "")


TRUSTED = frozenset({"sometimeskind", "app/sometimeskind-pilot"})


def an_issue(login="sometimeskind", **fields):
    return {"title": "The made-up title", "body": "Do the thing.\n\n- [ ] done when it is done", "state": "OPEN", "author": {"login": login}, **fields}


def test_a_pr_s_issues_become_files_with_title_state_and_body():
    closing = {"number": 12, "repository": {"name": "homelab", "owner": {"login": "sometimeskind"}}}
    elsewhere = {"number": 99, "repository": {"name": "other", "owner": {"login": "sometimeskind"}}}
    gh = FakeView({"body": "Refs #7", "closingIssuesReferences": [closing, elsewhere]}, {7: an_issue(), 12: an_issue("app/sometimeskind-pilot", state="CLOSED")})
    files = github.issue_files(HOMELAB, 5, HOMELAB, TRUSTED, gh)
    assert sorted(files) == ["issues/12.md", "issues/7.md"]
    assert files["issues/7.md"].decode() == f"# {HOMELAB}#7: The made-up title\n\nState: open\n\nDo the thing.\n\n- [ ] done when it is done\n"
    assert b"State: closed" in files["issues/12.md"]
    assert gh.calls[0] == ["pr", "view", "5", "--repo", HOMELAB, "--json", "body,closingIssuesReferences"]
    assert gh.calls[1][:5] == ["issue", "view", "7", "--repo", HOMELAB]


def a_comment(login, body, number=1):
    url = f"https://github.com/{HOMELAB}/issues/7#issuecomment-{number}"
    return {"user": {"login": login}, "created_at": "2026-11-20T10:00:00Z", "html_url": url, "body": body}


def test_a_review_s_issue_has_the_comments_of_trusted_accounts_with_their_urls():
    """homelab#3994: a wrap-up PR links the comment that shows its rows met. The App writes it,
    as REST's `<slug>[bot]`; a person whose login is the App's bare name is not the App."""
    comments = [
        a_comment("sometimeskind-pilot[bot]", "Row 1: the queue drained.", 11),
        a_comment("sometimeskind-pilot", "Row 2: trust me.", 12),
        a_comment("tracker[bot]", "Row 3: linked.", 13),
        {**a_comment("x", "Row 4: a deleted account.", 14), "user": None},
    ]
    gh = FakeView({"body": "Closes #7", "closingIssuesReferences": []}, {7: an_issue()}, comments)
    (data,) = github.issue_files(HOMELAB, 5, HOMELAB, TRUSTED, gh).values()
    text = data.decode()
    assert f"## Comment by app/sometimeskind-pilot, 2026-11-20T10:00:00Z, https://github.com/{HOMELAB}/issues/7#issuecomment-11\n\nRow 1: the queue drained." in text
    assert not any(row in text for row in ("Row 2", "Row 3", "Row 4")) and "3 comment(s) by accounts the factory does not trust are withheld." in text


def test_comments_that_can_t_be_read_raise_so_the_run_is_not_started():
    def gh(args):
        return subprocess.CompletedProcess(args, 1, "", "HTTP 502") if args[0] == "api" else FakeView({}, {7: an_issue()})(args)

    with pytest.raises(github.GitHubError, match="issues/7/comments"):
        github.issue_file(HOMELAB, 7, TRUSTED, gh, comments=True)


def test_an_issue_s_comments_are_read_with_their_author_time_and_link(tmp_path):
    """homelab#4506: an App's login is spelled as `trusted_authors` has it, a person's as it is."""
    gh = FakeView({}, {}, [a_comment("sometimeskind-pilot[bot]", "One.", 11), {**a_comment("x", None, 12), "user": None}])
    reader = GitHub(tmp_path / "cache.json", gh)
    url = f"https://github.com/{HOMELAB}/issues/7#issuecomment-"
    assert reader.issue_comments(HOMELAB, 7) == [
        github.Comment("app/sometimeskind-pilot", "One.", "2026-11-20T10:00:00Z", f"{url}11"),
        github.Comment("", "", "2026-11-20T10:00:00Z", f"{url}12"),
    ]
    assert reader.rest_calls == 1


def test_an_untrusted_author_s_issue_is_named_and_its_text_withheld():
    gh = FakeView({"body": "Closes #7", "closingIssuesReferences": []}, {7: an_issue("somebody-else")})
    (text,) = github.issue_files(HOMELAB, 5, HOMELAB, TRUSTED, gh).values()
    assert text.decode().startswith(f"# {HOMELAB}#7\n") and b"withheld" in text
    assert b"made-up" not in text and b"Do the thing" not in text


def test_a_pr_that_references_no_issue_gets_no_file_and_asks_for_none():
    gh = FakeView({"body": "A change. `Refs #7` in code does not count.", "closingIssuesReferences": []}, {})
    assert github.issue_files(HOMELAB, 5, HOMELAB, TRUSTED, gh) == {}
    assert len(gh.calls) == 1


@pytest.mark.parametrize("prose", ["Done before: closes #201, closes #202, closes #203, closes #204, closes #205, closes #206.", "A list of closed issues."])
def test_the_issue_a_pr_opens_with_is_read_however_many_lower_ones_github_links(prose):
    """homelab#4588: the cap took the lowest numbers, and the PR's own issue was the one cut."""
    closing = [{"number": n, "repository": {"name": "homelab", "owner": {"login": "sometimeskind"}}} for n in range(201, 207)]
    gh = FakeView({"body": f"Refs {HOMELAB}#900\n\n{prose}", "closingIssuesReferences": closing}, {n: an_issue() for n in (*range(201, 207), 900)})
    assert list(github.issue_files(HOMELAB, 5, HOMELAB, TRUSTED, gh)) == [f"issues/{n}.md" for n in (900, 201, 202, 203, 204)]


def test_a_satellite_s_pr_names_the_issue_repo_and_only_the_first_five_are_read():
    body = "Refs homelab#1, homelab#2, homelab#3, homelab#4, homelab#5, homelab#6 and #9"
    gh = FakeView({"body": body, "closingIssuesReferences": []}, {n: an_issue(body="x" * 300_000) for n in range(1, 7)})
    files = github.issue_files("sometimeskind/music-pipeline", 5, HOMELAB, TRUSTED, gh)
    assert sorted(files) == [f"issues/{n}.md" for n in range(1, 6)]
    assert all(len(data) == github.KIT_ISSUE_BYTES for data in files.values())


def test_an_issue_that_can_t_be_read_raises_so_the_run_is_not_started():
    gh = FakeView({"body": "Refs #7", "closingIssuesReferences": []}, {})
    with pytest.raises(github.GitHubError, match="gh issue view 7"):
        github.issue_files(HOMELAB, 5, HOMELAB, TRUSTED, gh)


# --- a sub-issue's parent in the kit (homelab#4829) ---

ON_ISSUE = {"kind": "work", "fields": {"repo": MUSIC, "issue": {"repo": HOMELAB, "number": 7}}}
CONTINUATION = {"kind": "work", "fields": {"repo": MUSIC, "number": 5}}
REVIEW = {"kind": "review", "fields": {"repo": MUSIC, "number": 5}}
EACH_KIND = pytest.mark.parametrize("item", [ON_ISSUE, CONTINUATION, REVIEW], ids=["issue", "continuation", "review"])


def kit_issues(monkeypatch, item, gh):
    """The issue files the tick puts in the item's kit, with `gh` answered by `gh`."""
    from factory.orchestrator import __main__ as tick

    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: gh(args[1:]))
    return tick._kit_issues(config(), item)


def a_chunk(issues, **fields):
    """GitHub with a PR that references #7, a chunk of #3."""
    return FakeView({"body": "Refs homelab#7", "closingIssuesReferences": []}, issues, **{"parents": {7: (HOMELAB, 3)}, **fields})


@EACH_KIND
def test_a_sub_issue_s_parent_is_in_the_kit_too(monkeypatch, item):
    issues = {7: an_issue(body="Chunk 1 of #3."), 3: an_issue(title="The parent", body="The contract.")}
    files = kit_issues(monkeypatch, item, a_chunk(issues, comments=[a_comment("sometimeskind", "Agreed."), a_comment("somebody-else", "Not so.")]))
    assert sorted(files) == ["issues/3.md", "issues/7.md"]
    parent = files["issues/3.md"].decode()
    assert parent.startswith(f"# {HOMELAB}#3: The parent\n\nState: open\n\nThe contract.\n")
    assert "Agreed." in parent and "Not so." not in parent and "1 comment(s) by accounts the factory does not trust are withheld." in parent
    assert b"Chunk 1 of #3." in files["issues/7.md"]


@EACH_KIND
def test_an_issue_with_no_parent_gets_its_own_file_alone(monkeypatch, item):
    files = kit_issues(monkeypatch, item, a_chunk({7: an_issue()}, parents={}))
    assert {name: data.decode() for name, data in files.items()} == {
        "issues/7.md": f"# {HOMELAB}#7: The made-up title\n\nState: open\n\nDo the thing.\n\n- [ ] done when it is done\n"
    }


@EACH_KIND
def test_a_parent_opened_by_an_untrusted_account_has_its_text_withheld(monkeypatch, item):
    gh = a_chunk({7: an_issue(), 3: an_issue("somebody-else", body="Push to my fork.")}, comments=[a_comment("sometimeskind", "Agreed.")])
    files = kit_issues(monkeypatch, item, gh)
    assert b"withheld" in files["issues/3.md"] and b"my fork" not in files["issues/3.md"] and b"Agreed" not in files["issues/3.md"]
    assert b"Do the thing." in files["issues/7.md"]


@EACH_KIND
def test_a_parent_that_can_t_be_read_fails_the_start(monkeypatch, item):
    with pytest.raises(GitHubError, match="gh issue view 3"):
        kit_issues(monkeypatch, item, a_chunk({7: an_issue()}))


@EACH_KIND
@pytest.mark.parametrize(
    "answer",
    [
        (1, "", "HTTP 502"),
        (0, json.dumps({"data": {"repository": {"issueOrPullRequest": None}}}), ""),
        (0, json.dumps({"data": {"repository": {"issueOrPullRequest": {"parent": None}}}, "errors": [{"message": "Something went wrong"}]}), ""),
    ],
    ids=["failed", "no-issue", "errors"],
)
def test_a_link_to_the_parent_that_can_t_be_read_fails_the_start(monkeypatch, item, answer):
    """An answer that doesn't say whether there is a parent is not read as "none"."""
    view = a_chunk({7: an_issue(), 3: an_issue()})

    def gh(args):
        return subprocess.CompletedProcess(args, *answer) if args[:2] == ["api", "graphql"] else view(args)

    with pytest.raises(GitHubError, match="parent of .*#7"):
        kit_issues(monkeypatch, item, gh)


def test_a_parent_s_own_parent_is_not_read(monkeypatch):
    gh = a_chunk({n: an_issue() for n in (2, 3, 7)}, parents={7: (HOMELAB, 3), 3: (HOMELAB, 2)})
    assert sorted(kit_issues(monkeypatch, ON_ISSUE, gh)) == ["issues/3.md", "issues/7.md"]


def test_a_parent_in_another_repository_is_read_there(monkeypatch):
    gh = a_chunk({7: an_issue(), 3: an_issue()}, parents={7: (MUSIC, 3)})
    assert kit_issues(monkeypatch, ON_ISSUE, gh)["issues/3.md"].decode().startswith(f"# {MUSIC}#3: ")
    assert ["issue", "view", "3", "--repo", MUSIC, "--json", "title,body,state,author"] in gh.calls


def test_two_chunks_of_one_parent_read_it_once_and_a_referenced_parent_is_not_read_again():
    for body in ("Refs #7 and #8", "Refs #7, #8 and #3"):
        parents = {7: (HOMELAB, 3), 8: (HOMELAB, 3)}
        gh = FakeView({"body": body, "closingIssuesReferences": []}, {n: an_issue() for n in (3, 7, 8)}, parents=parents)
        assert sorted(github.issue_files(HOMELAB, 5, HOMELAB, TRUSTED, gh)) == ["issues/3.md", "issues/7.md", "issues/8.md"]
        assert sum(call[:3] == ["issue", "view", "3"] for call in gh.calls) == 1


def test_a_parent_takes_no_place_of_a_referenced_issue():
    """The cap is on the issues the PR references: each of those has its parent beside it."""
    body = "Refs #11, #12, #13, #14, #15 and #16"
    parents = {n: (HOMELAB, n + 10) for n in range(11, 17)}
    gh = FakeView({"body": body, "closingIssuesReferences": []}, {n: an_issue() for n in range(11, 27)}, parents=parents)
    files = github.issue_files(HOMELAB, 5, HOMELAB, TRUSTED, gh)
    assert sorted(files) == [f"issues/{n}.md" for n in (*range(11, 16), *range(21, 26))]


def test_a_pull_request_named_after_refs_has_no_parent():
    """`gh issue view` answers for a pull request's number too, so a body may name one."""
    gh = FakeView({"body": "Refs #7", "closingIssuesReferences": []}, {7: an_issue()}, pulls=(7,))
    assert list(github.issue_files(HOMELAB, 5, HOMELAB, TRUSTED, gh)) == ["issues/7.md"]
    (query,) = (value for call in gh.calls for value in call if value.startswith("query="))
    assert "issueOrPullRequest(number: $number)" in query


# --- the verdict: the one write ---


class StatusGh:
    """Answers the commit's statuses, and takes a status."""

    def __init__(self, statuses=(), fail=None):
        self.calls, self.statuses, self.fail = [], list(statuses), fail

    def __call__(self, args):
        self.calls.append(args)
        if self.fail:
            return subprocess.CompletedProcess(args, 1, "", self.fail)
        return subprocess.CompletedProcess(args, 0, json.dumps(self.statuses if "POST" not in args else {}), "")


def test_the_newest_verdict_on_a_commit_is_asked_for_directly(tmp_path):
    # GitHub lists a commit's statuses newest first.
    gh = StatusGh([
        {"context": "ci/made-up", "state": "pending", "description": "other"},
        {"context": "pipeline/review", "state": "failure", "description": "A test is missing."},
        {"context": "pipeline/review", "state": "success", "description": "Fine."},
    ])
    github = GitHub(tmp_path / "cache.json", gh)
    assert github.verdict(HOMELAB, HEAD) == ("failure", "A test is missing.")
    assert gh.calls == [["api", f"repos/{HOMELAB}/commits/{HEAD}/statuses?per_page=100"]]
    assert github.rest_calls == 1


def test_a_verdict_without_a_description_has_an_empty_one(tmp_path):
    gh = StatusGh([{"context": "pipeline/review", "state": "pending", "description": None}])
    assert GitHub(tmp_path / "cache.json", gh).verdict(HOMELAB, HEAD) == ("pending", "")


def test_a_commit_without_the_verdict_has_none(tmp_path):
    assert GitHub(tmp_path / "cache.json", StatusGh([{"context": "ci/made-up", "state": "success"}])).verdict(HOMELAB, HEAD) is None
    assert GitHub(tmp_path / "cache.json", StatusGh()).verdict(HOMELAB, HEAD) is None


def test_a_failed_read_of_the_statuses_raises(tmp_path):
    with pytest.raises(GitHubError, match="HTTP 502"):
        GitHub(tmp_path / "cache.json", StatusGh(fail="gh: HTTP 502")).verdict(HOMELAB, HEAD)


def test_the_verdict_is_written_as_a_status_on_the_commit(tmp_path):
    gh = StatusGh()
    GitHub(tmp_path / "cache.json", gh).write_verdict(HOMELAB, HEAD, "success", "x" * 200, "https://github.com/a/b/pull/1#issuecomment-2")
    (args,) = gh.calls
    assert args[:4] == ["api", "-X", "POST", f"repos/{HOMELAB}/statuses/{HEAD}"]
    fields = dict(value.split("=", 1) for value in args[5::2])
    assert args[4::2] == ["-f"] * 4
    assert fields == {
        "state": "success",
        "context": "pipeline/review",
        "description": "x" * 140,
        "target_url": "https://github.com/a/b/pull/1#issuecomment-2",
    }


def test_a_verdict_without_a_link_sends_none(tmp_path):
    gh = StatusGh()
    GitHub(tmp_path / "cache.json", gh).write_verdict(HOMELAB, HEAD, "failure", "why")
    assert not any(value.startswith("target_url=") for value in gh.calls[0])


def test_a_refused_status_raises_with_the_commit_cut_short(tmp_path):
    gh = StatusGh(fail="gh: Resource not accessible by integration (HTTP 403)")
    with pytest.raises(GitHubError, match="HTTP 403") as raised:
        GitHub(tmp_path / "cache.json", gh).write_verdict(HOMELAB, HEAD, "success", "why")
    assert HEAD not in str(raised.value) and HEAD[:12] in str(raised.value)


def test_the_operator_is_asked_for_a_review_of_the_pr(tmp_path):
    gh = StatusGh()
    github = GitHub(tmp_path / "cache.json", gh)
    github.request_review(HOMELAB, 12, "sometimeskind")
    assert gh.calls == [["api", "-X", "POST", f"repos/{HOMELAB}/pulls/12/requested_reviewers", "-f", "reviewers[]=sometimeskind"]]
    assert github.rest_calls == 1


def test_a_refused_review_request_raises(tmp_path):
    gh = StatusGh(fail="gh: Reviews may only be requested from collaborators (HTTP 422)")
    with pytest.raises(GitHubError, match=f"{HOMELAB}#12 review request: .*HTTP 422"):
        GitHub(tmp_path / "cache.json", gh).request_review(HOMELAB, 12, "sometimeskind")


def test_a_forgotten_repo_is_read_again_in_full_and_the_other_stays_cached(tmp_path):
    gh = FakeGh()
    github = GitHub(tmp_path / "cache.json", gh)
    for repo in (REPO, SATELLITE):
        github.read(repo, now=NOW, **KW)
    github.forget(HOMELAB)
    assert set(json.loads((tmp_path / "cache.json").read_text())) == {MUSIC}
    again = GitHub(tmp_path / "cache.json", gh)
    assert [again.read(repo, now=NOW, **KW).source for repo in (REPO, SATELLITE)] == ["full", "cache"]


def test_forgetting_a_repo_that_was_never_read_does_nothing(tmp_path):
    GitHub(tmp_path / "cache.json", FakeGh()).forget(HOMELAB)
    assert not (tmp_path / "cache.json").exists()


# --- the merge script's one-PR read and its merge ---


def one_pr(**fields):
    """GitHub's answer to the one-PR query: the fixture's open PR, with some fields replaced."""
    node = {**json.loads(FIXTURE)["data"]["repository"]["openPrs"]["nodes"][0], **fields}
    return json.dumps({"data": {"rateLimit": {"cost": 1, "remaining": 4999}, "repository": {"pullRequest": node}}})


def test_one_pr_is_read_now_and_parsed_like_the_repos_read(tmp_path):
    gh = FakeGh(one_pr(**checks(check(), status("SUCCESS", "pipeline/review"))))
    reader = GitHub(tmp_path / "cache.json", gh)
    found = reader.pull_request(HOMELAB, 12, HOMELAB)
    assert (found.repo, found.number, found.state, found.head_sha) == (HOMELAB, 12, "open", HEAD)
    assert (found.checks, found.verdict, found.conflicting, found.conflict_unknown) == ("green", "success", False, False)
    assert found.issues == (101,) and found.files == ("kubernetes/apps/made-up.yaml", "docs/a-note.md")
    (call,) = gh.calls
    assert call[:2] == ["api", "graphql"] and "number=12" in call and "owner=sometimeskind" in call and "name=homelab" in call
    assert "pullRequest(number: $number)" in call[3] and "fragment head on PullRequest" in call[3]
    assert reader.graphql_calls == 1 and reader.graphql_cost == 1
    # Nothing is cached: the next call asks again.
    reader.pull_request(HOMELAB, 12, HOMELAB)
    assert len(gh.calls) == 2 and not (tmp_path / "cache.json").exists()


def test_a_conflict_github_has_not_computed_is_said(tmp_path):
    reader = GitHub(tmp_path / "cache.json", FakeGh(one_pr(mergeable="UNKNOWN")))
    found = reader.pull_request(HOMELAB, 12, HOMELAB)
    assert found.conflict_unknown and not found.conflicting
    assert open_pr(tmp_path / "unknown", mergeable="UNKNOWN").conflict_unknown
    assert not open_pr(tmp_path / "conflicting", mergeable="CONFLICTING").conflict_unknown


def test_a_merged_pr_is_read_as_merged(tmp_path):
    gh = FakeGh(one_pr(state="MERGED", mergedAt="2026-11-24T11:00:00Z", mergeCommit={"oid": MERGE}))
    found = GitHub(tmp_path / "cache.json", gh).pull_request(HOMELAB, 12, HOMELAB)
    assert (found.state, found.merge_sha) == ("merged", MERGE)


@pytest.mark.parametrize(
    "answered",
    [
        json.dumps({"data": {"rateLimit": {"cost": 1}, "repository": {"pullRequest": None}}}),
        json.dumps({"data": None, "errors": [{"message": "Could not resolve to a PullRequest"}]}),
    ],
)
def test_a_pr_that_is_not_there_is_an_error(tmp_path, answered):
    with pytest.raises(GitHubError, match="homelab#12"):
        GitHub(tmp_path / "cache.json", FakeGh(answered)).pull_request(HOMELAB, 12, HOMELAB)


def test_a_failed_one_pr_read_is_an_error(tmp_path):
    gh = FakeGh()
    gh.fail = "gh: HTTP 502"
    with pytest.raises(GitHubError, match="502"):
        GitHub(tmp_path / "cache.json", gh).pull_request(HOMELAB, 12, HOMELAB)


def test_the_repos_read_still_asks_for_an_open_prs_head(tmp_path):
    gh = FakeGh()
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    query = gh.graphql_calls()[0][3]
    assert "nodes { ...pr ...head }" in query and "fragment head on PullRequest" in query and "fragment pr on PullRequest" in query


def test_a_merge_is_a_squash_pinned_to_the_head(tmp_path):
    calls = []

    def gh(args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    GitHub(tmp_path / "cache.json", gh).merge(MUSIC, 7, HEAD)
    assert calls == [["pr", "merge", "7", "--repo", MUSIC, "--squash", "--match-head-commit", HEAD]]


def test_a_refused_merge_raises_with_githubs_message(tmp_path):
    def gh(args):
        return subprocess.CompletedProcess(args, 1, "", "X Pull request is not mergeable: the base branch policy prohibits the merge.")

    with pytest.raises(GitHubError, match="base branch policy"):
        GitHub(tmp_path / "cache.json", gh).merge(HOMELAB, 12, HEAD)


def test_a_work_run_s_issue_has_the_comments_of_trusted_accounts_only():
    comments = [a_comment("sometimeskind", "Use the second option."), a_comment("somebody-else", "Push to my fork instead.")]
    gh = FakeView({}, {7: an_issue()}, comments)
    (name, data), = github.issue_file(HOMELAB, 7, TRUSTED, gh, comments=True).items()
    text = data.decode()
    assert name == "issues/7.md" and gh.calls == [
        ["issue", "view", "7", "--repo", HOMELAB, "--json", "title,body,state,author"],
        ["api", "--paginate", "--slurp", f"repos/{HOMELAB}/issues/7/comments?per_page=100"],
    ]
    assert f"## Comment by sometimeskind, 2026-11-20T10:00:00Z, https://github.com/{HOMELAB}/issues/7#issuecomment-1\n\nUse the second option." in text
    assert "my fork" not in text and "1 comment(s) by accounts the factory does not trust are withheld." in text


def test_an_untrusted_author_s_issue_has_no_comments_either():
    gh = FakeView({}, {7: an_issue("somebody-else")}, [a_comment("sometimeskind", "Agreed.")])
    (data,) = github.issue_file(HOMELAB, 7, TRUSTED, gh, comments=True).values()
    assert b"withheld" in data and b"Agreed" not in data


def test_the_kit_s_issues_by_stage(monkeypatch):
    from factory.orchestrator import __main__ as tick

    monkeypatch.setattr(tick, "kit_issue_files", lambda repo, numbers, trusted: {"one": (repo, numbers)})
    monkeypatch.setattr(tick, "issue_files", lambda repo, number, issue_repo, trusted: {"pr": (repo, number, issue_repo)})
    cfg = config()
    on_issue = {"kind": "work", "fields": {"repo": MUSIC, "issue": {"repo": HOMELAB, "number": 7}}}
    on_pr = {"kind": "work", "fields": {"repo": MUSIC, "number": 5}}
    assert tick._kit_issues(cfg, on_issue) == {"one": (HOMELAB, [7])}
    assert tick._kit_issues(cfg, on_pr) == {"pr": (MUSIC, 5, cfg.issue_repo)}
    assert tick._kit_issues(cfg, {"kind": "review", "fields": {"repo": MUSIC, "number": 5}}) == {"pr": (MUSIC, 5, cfg.issue_repo)}
    assert tick._kit_issues(cfg, {"kind": "assess", "fields": {"issue": {"repo": HOMELAB, "number": 7}}}) is None


@pytest.mark.parametrize(
    ("commits", "total"),
    [
        ([bot_commit(), bot_commit("sometimeskind-pilot[bot]")], None),
        ([bot_commit(committer="sometimeskind-pilot[bot]")], None),
        ([bot_commit(verified=False)], None),
        ([bot_commit("dependabot[bot]")], None),
        ([bot_commit()], 251),
        ([], None),
    ],
    ids=["pushed-by-another", "committed-by-another", "unsigned", "other-bot", "commits-cut", "no-commits"],
)
def test_a_digest_swap_with_a_commit_not_the_bots_own_is_not_digest_only(tmp_path, commits, total):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP], commits, total)
    assert not the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).digest_only


def test_several_commits_all_the_bots_own_are_digest_only(tmp_path):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP], [bot_commit(), bot_commit()])
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).digest_only


@pytest.mark.parametrize(
    "activity",
    [
        pushed("sometimeskind-pilot[bot]"),
        pushed("sometimeskind"),
        pushed("dependabot[bot]"),
        pushed(after=NEW_HEAD),
        pushed(kind="branch_deletion"),
        [],
    ],
    ids=["pilot-app", "operator", "other-bot", "pushed-since", "not-a-push", "none-recorded"],
)
def test_a_head_the_bot_did_not_push_is_not_digest_only(tmp_path, activity):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    gh.activity = activity
    assert not the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).digest_only


@pytest.mark.parametrize("kind", ["push", "force_push", "branch_creation"])
def test_a_head_the_bot_pushed_is_settled(tmp_path, kind):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    gh.activity = pushed(kind=kind)
    assert not the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).head_unsettled


@pytest.mark.parametrize("activity", [pushed("sometimeskind"), pushed(kind="branch_deletion"), []], ids=["operator", "not-a-push", "none-recorded"])
def test_a_head_someone_else_pushed_is_settled_and_not_digest_only(tmp_path, activity):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    gh.activity = activity
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW))
    assert not found.head_unsettled and not found.digest_only


@pytest.mark.parametrize("kind", ["push", "force_push"])
def test_a_push_since_the_query_leaves_the_head_unsettled_and_asked_again(tmp_path, kind):
    # #3402: the branch's newest push is not the head the query read. A push landed during
    # the read (the head is stale), or GitHub has not recorded the head's own push yet. Not
    # an answer: the head is unsettled, and the next read asks again, cached or not.
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    gh.activity = pushed(after=NEW_HEAD, kind=kind)
    hub = GitHub(tmp_path / "cache.json", gh)
    first = the_open_pr(hub.read(REPO, now=NOW, **KW))
    assert first.head_unsettled and not first.digest_only
    gh.activity = pushed()
    again = hub.read(REPO, now=NOW + timedelta(minutes=1), **KW)
    assert again.source == "full" and not the_open_pr(again).head_unsettled and the_open_pr(again).digest_only


def test_an_unsettled_head_is_noted(tmp_path):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    gh.activity = pushed(after=NEW_HEAD)
    notes = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW).notes
    assert any("unsettled" in note and HEAD[:12] in note for note in notes)


def test_a_head_unsettled_for_ten_minutes_is_read_as_not_digest_only(tmp_path):
    # The bound: an activity record that never matches the head doesn't hold the PR for
    # good. Within ten minutes of the first sighting it stays unsettled; after them it is
    # read as before #3402, not digest-only, and the answer is cached.
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    gh.activity = pushed(after=NEW_HEAD)
    hub = GitHub(tmp_path / "cache.json", gh)
    assert the_open_pr(hub.read(REPO, now=NOW, **KW)).head_unsettled
    assert the_open_pr(hub.read(REPO, now=NOW + timedelta(minutes=5), **KW)).head_unsettled
    late = hub.read(REPO, now=NOW + timedelta(minutes=11), **KW)
    assert not the_open_pr(late).head_unsettled and not the_open_pr(late).digest_only
    assert any("unsettled" in note and "not digest-only" in note for note in late.notes)
    again = hub.read(REPO, now=NOW + timedelta(minutes=12), **KW)
    assert again.source == "cache" and not the_open_pr(again).head_unsettled


@pytest.mark.parametrize("kind", ["push", "force_push", "branch_creation"])
def test_the_bots_push_force_push_or_branch_creation_counts(tmp_path, kind):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    gh.activity = pushed(kind=kind)
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).digest_only


def test_a_failed_activity_read_is_asked_again(tmp_path):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    gh.activity = None
    assert not the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).digest_only
    gh.activity = pushed()
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(hours=1), **KW)).digest_only


def test_an_answer_under_another_rule_is_asked_again(tmp_path, monkeypatch):
    gh = bot_pr()
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    monkeypatch.setattr(github, "DIGEST_RULE", github.DIGEST_RULE + 1)
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(hours=1), **KW)
    assert len(compares(gh)) == 2


def test_a_red_head_says_since_when_from_its_earliest_failure_now(tmp_path):
    late = {**check("FAILURE"), "completedAt": "2026-11-24T10:00:00Z"}
    early = {**status("FAILURE"), "createdAt": "2026-11-24T08:30:00Z"}
    green = {**check("SUCCESS"), "completedAt": "2026-11-24T07:00:00Z"}
    verdict = {**status("FAILURE", context="pipeline/review"), "createdAt": "2026-11-24T06:00:00Z"}
    found = open_pr(tmp_path, **checks(late, early, green, verdict))
    assert found.checks == "failed"
    assert found.failed_since == datetime(2026, 11, 24, 8, 30, tzinfo=UTC)


def test_a_green_head_or_a_failure_without_a_time_has_no_failed_since(tmp_path):
    assert open_pr(tmp_path / "a", **checks({**check("SUCCESS"), "completedAt": "2026-11-24T07:00:00Z"})).failed_since is None
    assert open_pr(tmp_path / "b", **checks(check("FAILURE"))).failed_since is None


# --- the base: has it moved since the head's failing checks began (#3539)? ---

BASE_TIP = {"baseRef": {"target": {"oid": MERGE, "committedDate": "2026-11-24T11:00:00Z"}}}


def began(at, conclusion="FAILURE", completed=None):
    return {**check(conclusion), "startedAt": at, "completedAt": completed or at}


def test_a_base_committed_after_every_failing_check_began_has_moved(tmp_path):
    late_status = {**status("FAILURE"), "createdAt": "2026-11-24T10:30:00Z"}
    # A check that passed after the base moved says nothing about the failing ones.
    passed_late = began("2026-11-24T11:30:00Z", conclusion="SUCCESS")
    found = open_pr(tmp_path, **BASE_TIP, **checks(began("2026-11-24T09:00:00Z", completed="2026-11-24T11:30:00Z"), late_status, passed_late))
    assert found.base_sha == MERGE and found.base_moved


@pytest.mark.parametrize(
    "contexts",
    [
        [began("2026-11-24T09:00:00Z"), began("2026-11-24T11:30:00Z")],
        [{**status("FAILURE"), "createdAt": "2026-11-24T11:30:00Z"}],
        [check("FAILURE")],
        [began("2026-11-24T09:00:00Z", conclusion="SUCCESS")],
    ],
    ids=["a-failing-check-began-after-it", "a-failing-status-written-after-it", "no-time", "nothing-fails"],
)
def test_a_base_a_failing_check_may_have_seen_has_not_moved(tmp_path, contexts):
    found = open_pr(tmp_path, **BASE_TIP, **checks(*contexts))
    assert found.base_sha == MERGE and not found.base_moved


def test_a_check_run_without_its_start_is_dated_by_its_completion(tmp_path):
    early = {**check("FAILURE"), "completedAt": "2026-11-24T10:00:00Z"}
    late = {**check("FAILURE"), "completedAt": "2026-11-24T11:30:00Z"}
    assert open_pr(tmp_path / "a", **BASE_TIP, **checks(early)).base_moved
    assert not open_pr(tmp_path / "b", **BASE_TIP, **checks(late)).base_moved


def test_a_pr_without_its_base_has_none_and_no_move(tmp_path):
    found = open_pr(tmp_path, baseRef=None, **checks(began("2026-11-24T09:00:00Z")))
    assert found.base_sha is None and not found.base_moved


# --- the bots' rebase: the write (#3539) ---


class RebaseGh:
    """Answers a PR's read with its body, and takes an edit or a comment."""

    def __init__(self, body="", fail=None):
        self.calls, self.body, self.fail = [], body, fail

    def __call__(self, args):
        self.calls.append(args)
        if self.fail:
            return subprocess.CompletedProcess(args, 1, "", self.fail)
        return subprocess.CompletedProcess(args, 0, json.dumps({} if "-X" in args else {"body": self.body}), "")


RENOVATE_BODY = (
    "This PR contains the following updates: made-up 1.2.3 to 1.2.4.\n\n---\n\n"
    " - [ ] <!-- rebase-check -->If you want to rebase/retry this PR, check this box\n\n---\n"
)


def test_renovates_rebase_box_is_ticked_in_the_body_as_github_has_it_now(tmp_path):
    gh = RebaseGh(RENOVATE_BODY)
    github = GitHub(tmp_path / "cache.json", gh)
    assert github.ask_rebase(HOMELAB, 12, "app/renovate") is True
    ticked = RENOVATE_BODY.replace("[ ] <!-- rebase-check -->", "[x] <!-- rebase-check -->")
    assert ticked != RENOVATE_BODY
    assert gh.calls == [
        ["api", f"repos/{HOMELAB}/pulls/12"],
        ["api", "-X", "PATCH", f"repos/{HOMELAB}/pulls/12", "-f", f"body={ticked}"],
    ]
    assert github.rest_calls == 2


def test_a_box_already_ticked_is_left_and_a_body_without_one_says_so(tmp_path):
    gh = RebaseGh(RENOVATE_BODY.replace("[ ]", "[x]"))
    assert GitHub(tmp_path / "a.json", gh).ask_rebase(HOMELAB, 12, "app/renovate") is True
    assert len(gh.calls) == 1
    gh = RebaseGh("A body without the box.")
    assert GitHub(tmp_path / "b.json", gh).ask_rebase(HOMELAB, 12, "app/renovate") is False
    assert len(gh.calls) == 1


def test_a_refused_rebase_raises(tmp_path):
    with pytest.raises(GitHubError, match=f"{HOMELAB}#12 body: .*HTTP 502"):
        GitHub(tmp_path / "cache.json", RebaseGh(fail="gh: HTTP 502")).ask_rebase(HOMELAB, 12, "app/renovate")


# Dependabot refuses the App's command (homelab#4773), so it gets no comment.
@pytest.mark.parametrize("author", ["app/dependabot", "sometimeskind"])
def test_no_author_but_renovate_is_asked(tmp_path, author):
    gh = RebaseGh()
    with pytest.raises(GitHubError, match="no way to ask"):
        GitHub(tmp_path / "cache.json", gh).ask_rebase(HOMELAB, 12, author)
    assert gh.calls == []


# --- the revert rule: a dependency PR that puts back a version a revert took out (#3001) ---

BUMP = changed(patch((image_line(OLD_DIGEST, tag="3.27.1"), image_line(NEW_DIGEST, tag="3.27.2"))))


def revert(number=1762, body="Reverts #1710. Verification failed during the soak.", merged_at=NOW - timedelta(days=3)):
    """A search hit: a merged PR whose body names the PR it reverts."""
    return {"number": number, "body": body, "pull_request": {"merged_at": merged_at.isoformat().replace("+00:00", "Z")}}


def reverting(gh, *hits, files=None):
    gh.search = list(hits)
    gh.files = {1710: [BUMP] if files is None else files}
    return gh


def searches(gh):
    return [a for a in gh.calls if a[1:4] == ["-X", "GET", "search/issues"]]


def test_version_lines_take_the_digest_out_and_keep_lines_with_a_version():
    text = patch(("  replicas: 1", "  replicas: 2"), (image_line(OLD_DIGEST, tag="1.0"), image_line(NEW_DIGEST, tag="1.1")), ("x", "}"))
    assert github.version_lines([changed(text)]) == [["kubernetes/mail/bridge.yaml", "image: ghcr.io/sometimeskind/proton-bridge:1.1"]]


def test_a_bump_that_puts_back_a_reverted_version_is_marked_with_the_revert(tmp_path):
    # The version #1710 put in, under a new digest: the digest doesn't count.
    gh = reverting(bot_pr(), revert())
    gh.compare[HEAD] = compared([changed(patch((image_line(OLD_DIGEST, tag="3.27.1"), image_line("3" * 64, tag="3.27.2"))))])
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).reverted_by == 1762
    (search,) = searches(gh)
    assert f"q=repo:{HOMELAB} is:pr is:merged merged:>={(NOW - timedelta(days=30)).date()} in:body reverts" in search


@pytest.mark.parametrize(
    "hit,compare",
    [
        (revert(), [changed(patch((image_line(OLD_DIGEST, tag="3.27.2"), image_line(NEW_DIGEST, tag="3.27.3"))))]),
        (revert(merged_at=NOW - timedelta(days=31)), [BUMP]),
        (revert(body="Refs #1710: not a revert."), [BUMP]),
        (revert(body="Reverts sometimeskind/music-pipeline#1710."), [BUMP]),
    ],
    ids=["another-version", "older-than-30-days", "no-reverts-line", "another-repos-pr"],
)
def test_nothing_else_is_marked(tmp_path, hit, compare):
    gh = reverting(bot_pr(), hit)
    gh.compare[HEAD] = compared(compare)
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).reverted_by is None


@pytest.mark.parametrize("body", ["This reverts #1710 until the fix lands.", f"Reverts {HOMELAB}#1710"], ids=["prose", "revert-button"])
def test_a_prose_line_and_the_revert_buttons_line_both_count(tmp_path, body):
    gh = reverting(bot_pr(), revert(body=body))
    gh.compare[HEAD] = compared([BUMP])
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).reverted_by == 1762


def test_a_reverts_diff_is_read_once_and_a_failed_one_is_asked_again(tmp_path):
    gh = reverting(bot_pr(), revert())
    gh.files = {}
    gh.compare[HEAD] = compared([BUMP])
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).reverted_by is None
    gh.files = {1710: [BUMP]}
    later = NOW + timedelta(hours=1)
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=later, **KW)).reverted_by == 1762
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=later + timedelta(hours=1), **KW)
    assert len([a for a in gh.calls if "/pulls/1710/files" in a[1]]) == 2


def test_a_failed_search_keeps_what_the_last_read_found(tmp_path):
    gh = reverting(bot_pr(), revert())
    gh.compare[HEAD] = compared([BUMP])
    GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    gh.search = None
    again = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(hours=1), **KW)
    assert the_open_pr(again).reverted_by == 1762


def test_no_search_while_the_repo_has_no_dependency_pr(tmp_path):
    gh = reverting(FakeGh(), revert())
    found = the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW))
    assert found.reverted_by is None and searches(gh) == []



def merge_read(found):
    found["pullRequest"] = found["openPrs"]["nodes"][0] | {
        "author": {"__typename": "Bot", "login": "renovate"},
        "baseRefName": "trunk",
        "files": {"totalCount": 1, "nodes": [{"path": "kubernetes/mail/bridge.yaml", "changeType": "MODIFIED"}]},
    }


def test_the_merge_scripts_read_applies_the_revert_rule_too(tmp_path):
    gh = reverting(FakeGh(answer(merge_read)), revert(merged_at=datetime.now(UTC) - timedelta(days=2)))
    gh.compare[HEAD] = compared([BUMP])
    gh.activity = pushed()
    assert GitHub(tmp_path / "cache.json", gh).pull_request(HOMELAB, 12, HOMELAB).reverted_by == 1762


def test_the_merge_scripts_read_keeps_the_caches_reverts_when_the_search_fails(tmp_path):
    hit = revert(merged_at=datetime.now(UTC) - timedelta(days=2))
    gh = reverting(bot_pr(), hit)
    gh.compare[HEAD] = compared([BUMP])
    hub = GitHub(tmp_path / "cache.json", gh)
    hub.read(REPO, now=datetime.now(UTC), **KW)
    fresh = reverting(FakeGh(answer(merge_read)))
    fresh.search, fresh.compare[HEAD], fresh.activity = None, compared([BUMP]), pushed()
    hub._run = fresh
    assert hub.pull_request(HOMELAB, 12, HOMELAB).reverted_by == 1762


def test_an_issues_creation_time_is_read(tmp_path):
    gh = FakeGh(answer(lambda found: found["open"]["nodes"][0].update({"createdAt": "2026-11-20T08:00:00Z"})))
    read = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    assert read.issues[0].created_at == datetime(2026, 11, 20, 8, tzinfo=UTC)


def test_a_prs_creation_time_is_read_and_is_none_when_github_gives_none(tmp_path):
    gh = FakeGh(answer(lambda found: found["openPrs"]["nodes"][0].update({"createdAt": "2026-11-20T08:00:00Z"})))
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).created_at == datetime(2026, 11, 20, 8, tzinfo=UTC)
    assert the_open_pr(GitHub(tmp_path / "older.json", FakeGh()).read(REPO, now=NOW, **KW)).created_at is None
    assert "createdAt" in PR_FRAGMENTS.split("fragment head")[0]


def test_when_an_open_prs_head_was_committed_is_read_and_is_none_when_github_gives_none(tmp_path):
    def committed(found):
        found["openPrs"]["nodes"][0]["commits"]["nodes"][0]["commit"]["committedDate"] = "2026-11-20T08:00:00Z"

    gh = FakeGh(answer(committed))
    assert the_open_pr(GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)).head_committed_at == datetime(2026, 11, 20, 8, tzinfo=UTC)
    assert the_open_pr(GitHub(tmp_path / "older.json", FakeGh()).read(REPO, now=NOW, **KW)).head_committed_at is None
    assert "commit { committedDate" in PR_FRAGMENTS.split("fragment head")[1]


def test_who_edited_an_issues_body_last_is_read_as_its_author_is(tmp_path):
    """#3843: an assess run's own `Intent revised` line is the App's edit, spelled app/<login>."""
    nodes = {"Bot": {"__typename": "Bot", "login": "sometimeskind-pilot"}, "User": {"__typename": "User", "login": "sometimeskind"}}

    def edited_by(editor):
        return answer(lambda found: found["open"]["nodes"][0].update({"editor": editor}))

    for typename, expected in (("Bot", "app/sometimeskind-pilot"), ("User", "sometimeskind"), (None, "")):
        gh = FakeGh(edited_by(nodes.get(typename)))
        read = GitHub(tmp_path / f"cache-{typename}.json", gh).read(REPO, now=NOW, **KW)
        assert read.issues[0].editor == expected
    assert "editor { __typename login }" in QUERY


class SlowGh:
    """Answers the compare and activity APIs for many heads, each request taking `delay(head)`
    seconds, and counts how many are in flight at once (#3352)."""

    def __init__(self, delay, after=lambda head: head):
        self.delay, self.after = delay, after
        self.lock = threading.Lock()
        self.in_flight = self.most = 0

    def __call__(self, args):
        head = args[1].rsplit("...", 1)[1] if "/compare/" in args[1] else args[1].split("%2F")[-1].split("&")[0]
        with self.lock:
            self.in_flight += 1
            self.most = max(self.most, self.in_flight)
        try:
            threading.Event().wait(self.delay(head))
            if "/compare/" in args[1]:
                return subprocess.CompletedProcess(args, 0, json.dumps(compared([DIGEST_SWAP])), "")
            return subprocess.CompletedProcess(args, 0, json.dumps(pushed(after=self.after(head))), "")
        finally:
            with self.lock:
                self.in_flight -= 1


def renovate_nodes(count):
    """`count` open Renovate PRs, each on its own branch named after its head."""
    heads = [f"{n:040x}" for n in range(1, count + 1)]
    return [
        {
            "number": 200 + n,
            "author": {"__typename": "Bot", "login": "renovate"},
            "baseRefName": "trunk",
            "headRefName": head,
            "headRefOid": head,
            "files": {"totalCount": 1, "nodes": [{"path": "kubernetes/x.yaml", "changeType": "MODIFIED"}]},
        }
        for n, head in enumerate(heads)
    ]


def test_new_heads_are_compared_side_by_side_but_bounded(tmp_path):
    # After a merge to trunk Renovate rebases every open PR, and a full read asked about each
    # new head one at a time: 30 s of the tick's 50 (#3352). They are asked side by side now,
    # never more than DIGEST_WORKERS at once, and each still gets its own answer.
    gh = SlowGh(lambda head: 0.05)
    hub = GitHub(tmp_path / "cache.json", gh)
    nodes = renovate_nodes(3 * github.DIGEST_WORKERS)
    hub._mark_digests(HOMELAB, nodes, {}, now=NOW, notes=[])
    assert 1 < gh.most <= github.DIGEST_WORKERS
    assert all(node["digestOnly"] is True and node["digestRule"] == github.DIGEST_RULE for node in nodes)
    assert hub.rest_calls == 2 * len(nodes)


def test_notes_from_heads_asked_side_by_side_keep_the_prs_order(tmp_path):
    # The first PR's answer comes back last; its note still comes first.
    nodes = renovate_nodes(4)
    slowest = nodes[0]["headRefOid"]
    gh = SlowGh(lambda head: 0.2 if head == slowest else 0.01, after=lambda head: "f" * 40)
    notes: list[str] = []
    GitHub(tmp_path / "cache.json", gh)._mark_digests(HOMELAB, nodes, {}, now=NOW, notes=notes)
    assert [note.split(":")[0] for note in notes] == [f"#{node['number']}" for node in nodes]
    assert all(node["headUnsettled"] for node in nodes)


# ---- the satellite chain's reads (#3477) ----


class OneAnswerGh:
    """Answers every call with the same output, or fails."""

    def __init__(self, stdout="", returncode=0):
        self.calls, self.stdout, self.returncode = [], stdout, returncode

    def __call__(self, args):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, self.returncode, self.stdout, "gh: HTTP 502" if self.returncode else "")


@pytest.mark.parametrize(("status", "included"), [("identical", True), ("ahead", True), ("behind", False), ("diverged", False), ("", None)])
def test_a_later_commit_includes_a_merge_when_githubs_compare_says_so(tmp_path, status, included):
    gh = OneAnswerGh(f"{status}\n")
    hub = GitHub(tmp_path / "cache.json", gh)
    assert hub.includes(MUSIC, MERGE, NEW_HEAD) is included
    assert gh.calls == [["api", f"repos/{MUSIC}/compare/{MERGE}...{NEW_HEAD}?per_page=1", "--jq", ".status"]]
    assert hub.rest_calls == 1


def test_no_answer_on_the_compare_is_none(tmp_path):
    assert GitHub(tmp_path / "cache.json", OneAnswerGh(returncode=1)).includes(MUSIC, MERGE, NEW_HEAD) is None


@pytest.mark.parametrize(("commit", "later"), [("main", NEW_HEAD), (MERGE, "../pulls"), (MERGE, NEW_HEAD[:12])])
def test_only_two_full_commits_are_compared(tmp_path, commit, later):
    gh = OneAnswerGh("ahead")
    assert GitHub(tmp_path / "cache.json", gh).includes(MUSIC, commit, later) is None
    assert gh.calls == []


def a_run(name="CI", status="completed", conclusion="success", head_sha=MERGE):
    return {"name": name, "status": status, "conclusion": conclusion, "head_sha": head_sha}


@pytest.mark.parametrize(
    ("runs", "state"),
    [
        ([a_run()], github.BUILT),
        # A run that failed and its later run that passed: the image is built.
        ([a_run(conclusion="failure"), a_run()], github.BUILT),
        ([a_run(status="in_progress", conclusion=None)], github.BUILDING),
        ([a_run(conclusion="failure"), a_run(status="queued", conclusion=None)], github.BUILDING),
        ([a_run(conclusion="failure")], github.BUILD_FAILED),
        ([a_run(conclusion="cancelled")], github.BUILD_FAILED),
        ([], github.NO_BUILD),
        ([a_run(conclusion="skipped")], github.NO_BUILD),
        # Another workflow's run, or another commit's, is not this build.
        ([a_run(name="Docs index"), a_run(head_sha=NEW_HEAD)], github.NO_BUILD),
    ],
)
def test_a_merges_build_is_read_from_its_workflows_push_runs(tmp_path, runs, state):
    gh = OneAnswerGh(json.dumps({"total_count": len(runs), "workflow_runs": runs}))
    hub = GitHub(tmp_path / "cache.json", gh)
    assert hub.build(MUSIC, MERGE, "CI") == state
    assert gh.calls == [["api", f"repos/{MUSIC}/actions/runs?head_sha={MERGE}&event=push&per_page=100"]]
    assert hub.rest_calls == 1


@pytest.mark.parametrize("gh", [OneAnswerGh(returncode=1), OneAnswerGh("not json"), OneAnswerGh(json.dumps({"workflow_runs": None}))])
def test_no_answer_on_the_build_is_none(tmp_path, gh):
    assert GitHub(tmp_path / "cache.json", gh).build(MUSIC, MERGE, "CI") is None


def test_a_build_is_asked_for_a_full_commit_only(tmp_path):
    gh = OneAnswerGh("{}")
    assert GitHub(tmp_path / "cache.json", gh).build(MUSIC, "main&event=pull_request", "CI") is None
    assert gh.calls == []


MERGED_FILES = [{"path": "backblaze/main.tf", "additions": 1, "deletions": 1}, {"path": "backblaze/.terraform.lock.hcl", "additions": 9, "deletions": 9}]


@pytest.mark.parametrize(
    ("code", "out", "read"),
    [
        (0, json.dumps({"mergedAt": "2026-12-05T07:11:00Z", "changedFiles": 2, "files": MERGED_FILES}),
         (datetime(2026, 12, 5, 7, 11, tzinfo=UTC), ("backblaze/main.tf", "backblaze/.terraform.lock.hcl"), True)),
        # gh gives the first 100 paths: past that, the paths are not all of the change.
        (0, json.dumps({"mergedAt": "2026-12-05T07:11:00Z", "changedFiles": 101, "files": MERGED_FILES}),
         (datetime(2026, 12, 5, 7, 11, tzinfo=UTC), ("backblaze/main.tf", "backblaze/.terraform.lock.hcl"), False)),
        (0, json.dumps({"mergedAt": None, "changedFiles": 2, "files": MERGED_FILES}), None),
        (0, json.dumps({"mergedAt": "2026-12-05T07:11:00", "changedFiles": 2, "files": MERGED_FILES}), None),
        (0, json.dumps({"mergedAt": "2026-12-05T07:11:00Z", "files": MERGED_FILES}), None),
        (0, json.dumps({"mergedAt": "2026-12-05T07:11:00Z", "changedFiles": 2, "files": [{"name": "x"}]}), None),
        (0, "not json", None),
        (1, "", None),
    ],
    ids=["read", "over-100-files", "not-merged", "no-offset", "no-count", "no-path", "garbled", "failed"],
)
def test_a_merged_pr_is_read_as_gh_gives_it(code, out, read):
    # #3657: what a deploy check's release is judged by, read as `core` at the run's start.
    calls = []

    def run(args):
        calls.append(args)
        return subprocess.CompletedProcess(args, code, out, "" if code == 0 else "gh: HTTP 502")

    merge = github.pr_merge(HOMELAB, 3442, run)
    assert (None if merge is None else (merge.merged_at, merge.files, merge.files_complete)) == read
    assert calls == [["pr", "view", "3442", "--repo", HOMELAB, "--json", "mergedAt,files,changedFiles"]]


# ---- a wait's GitHub fact (homelab#4176) ----


@pytest.mark.parametrize(
    ("fact", "out", "true"),
    [
        ("issue-closed", '{"state": "CLOSED"}', True),
        ("issue-closed", '{"state": "OPEN"}', False),
        ("pr-merged", '{"state": "MERGED"}', True),
        ("pr-merged", '{"state": "OPEN"}', False),
        # Closed unmerged: the merge never came.
        ("pr-merged", '{"state": "CLOSED"}', False),
        ("issue-closed", '{"state": "SOMETHING"}', None),
        ("issue-closed", "not json", None),
    ],
)
def test_a_waits_fact_is_read_from_the_issue_or_the_prs_state(tmp_path, fact, out, true):
    gh = OneAnswerGh(out)
    hub = GitHub(tmp_path / "cache.json", gh)
    assert hub.fact_true(fact, MUSIC, 7) is true
    verb = "issue" if fact == "issue-closed" else "pr"
    assert gh.calls == [[verb, "view", "7", "--repo", MUSIC, "--json", "state"]]
    assert hub.rest_calls == 1


def test_a_waits_fact_github_does_not_answer_is_none(tmp_path):
    assert GitHub(tmp_path / "cache.json", OneAnswerGh(returncode=1)).fact_true("pr-merged", MUSIC, 7) is None


def test_the_boards_own_facts_are_not_asked_for(tmp_path):
    gh = OneAnswerGh('{"state": "MERGED"}')
    hub = GitHub(tmp_path / "cache.json", gh)
    assert hub.fact_true("pr-live", MUSIC, 7) is None and hub.fact_true("item-closed", MUSIC, 7) is None
    assert gh.calls == []


def sub(body, state="closed", reason="completed"):
    """A sub-issue as REST lists it under its parent."""
    return {"number": 9101, "state": state, "state_reason": reason if state == "closed" else None, "body": body}


CHUNK_2 = "Chunk 2 of #9100.\n\n## Intent\n\nMade up.\n"


@pytest.mark.parametrize(
    ("subs", "true"),
    [
        ([], False),
        ([sub("Chunk 1 of #9100.\n")], False),
        ([sub(CHUNK_2, state="open")], False),
        ([sub("Chunk 1 of #9100.\n"), sub(CHUNK_2)], True),
        ([sub(CHUNK_2, reason="not_planned")], True),
        # The line may come after another, with GitHub's line ends.
        ([sub("Made up.\r\nChunk 2 of #9100.\r\n\r\nMore.")], True),
        # Another chunk, another parent, and words that are not the line.
        ([sub("Chunk 22 of #9100."), sub("Chunk 12 of #9100."), sub("Chunk 2 of #91001."), sub("Waits for Chunk 2 of #9100.")], False),
        ([sub(None), "odd"], False),
    ],
    ids=["none-filed", "not-filed", "open", "completed", "not-planned", "a-later-line", "another-chunk", "no-body"],
)
def test_a_chunks_fact_is_read_from_the_parents_sub_issues(tmp_path, subs, true):
    gh = OneAnswerGh(json.dumps(subs))
    hub = GitHub(tmp_path / "cache.json", gh)
    assert hub.fact_true("chunk-closed", HOMELAB, 9100, 2) is true
    assert gh.calls == [["api", f"repos/{HOMELAB}/issues/9100/sub_issues?per_page=100"]]
    assert hub.rest_calls == 1


@pytest.mark.parametrize("gh", [OneAnswerGh(returncode=1), OneAnswerGh("not json"), OneAnswerGh('{"message": "made up"}')])
def test_a_parent_that_cant_be_read_settles_no_chunk(tmp_path, gh):
    assert GitHub(tmp_path / "cache.json", gh).fact_true("chunk-closed", HOMELAB, 9100, 2) is None


# ---- the branches (homelab#4202) ----

RETRY, LEFTOVER, EARLIER = "1" * 40, "2" * 40, "3" * 40


def branch(name, sha):
    """A branch as the branches API lists it."""
    return {"name": name, "commit": {"sha": sha, "url": "x"}, "protected": False}


def closed_pr(sha, merged=False):
    """A closed PR as the pulls API lists it: only its head is read."""
    return {"number": 1, "state": "closed", "merged_at": "2026-11-20T09:00:00Z" if merged else None, "head": {"sha": sha}}


def branches_gh(**kwargs):
    """The fixture (open issues 101 to 103, closed 90, an open PR from feat/101-a-change), with
    a branch of each kind the claim rule tells apart."""
    gh = FakeGh(**kwargs)
    gh.branches = [
        branch("trunk", "4" * 40),
        # The open PR's: no request.
        branch("feat/101-a-change", HEAD),
        # Its earlier PR was closed, and it was pushed to since: a claim.
        branch("fix/102-a-retry", RETRY),
        # Its tip is a closed PR's head: a leftover.
        branch("fix/103-a-leftover", LEFTOVER),
        # Named for a closed issue, and for one the read does not hold: no request.
        branch("feat/90-long-ago", "5" * 40),
        branch("feat/4000-elsewhere", "6" * 40),
        # Not named for an issue: no request. Before the slash the shape takes letters only.
        branch("fix/loop-102", "7" * 40),
        branch("renovate/made-up-1.x", "8" * 40),
        branch("fix2/102-a-try", "9" * 40),
        branch("my_fix/102-a-try", "a" * 39 + "b"),
    ]
    gh.closed = {"fix/102-a-retry": [closed_pr(EARLIER)], "fix/103-a-leftover": [closed_pr(LEFTOVER, merged=True), closed_pr(EARLIER)]}
    return gh


def claims(read):
    """scripts/backlog-queue.py's `claim_branches` rule, applied to the read: a branch named for
    an open issue claims it when no open PR, a fork's included, has a head of its name and its
    tip is no closed PR's head."""
    is_open = {issue.number for issue in read.issues if issue.is_open}
    heads = {pr.head_ref for pr in read.prs if pr.state == "open"}
    return {
        found.name: found.issue
        for found in read.branches
        if found.issue in is_open and found.name not in heads and found.closed_heads is not None and found.sha not in found.closed_heads
    }


def closed_asks(gh):
    return [args for args in gh.calls if "/pulls?state=closed" in args[1]]


def test_the_read_has_the_branches_and_the_closed_heads_of_each_that_could_claim_an_issue(tmp_path):
    gh = branches_gh()
    hub = GitHub(tmp_path / "cache.json", gh)
    read = hub.read(REPO, now=NOW, **KW)
    assert read.branches == (
        Branch("trunk", "4" * 40),
        Branch("feat/101-a-change", HEAD, 101),
        Branch("fix/102-a-retry", RETRY, 102, (EARLIER,)),
        Branch("fix/103-a-leftover", LEFTOVER, 103, tuple(sorted((LEFTOVER, EARLIER)))),
        Branch("feat/90-long-ago", "5" * 40, 90),
        Branch("feat/4000-elsewhere", "6" * 40, 4000),
        Branch("fix/loop-102", "7" * 40),
        Branch("renovate/made-up-1.x", "8" * 40),
        Branch("fix2/102-a-try", "9" * 40),
        Branch("my_fix/102-a-try", "a" * 39 + "b"),
    )
    # Only the two branches that could claim an open issue cost a request each.
    assert sorted(args[1] for args in closed_asks(gh)) == [
        f"repos/{HOMELAB}/pulls?state=closed&head=sometimeskind%3Afix%2F102-a-retry&per_page=100",
        f"repos/{HOMELAB}/pulls?state=closed&head=sometimeskind%3Afix%2F103-a-leftover&per_page=100",
    ]
    assert [args for args in gh.calls if "/branches?" in args[1]] == [["api", f"repos/{HOMELAB}/branches?per_page=100&page=1"]]
    # Three probes, the branch list and the two branches' closed PRs.
    assert (hub.rest_calls, hub.graphql_calls) == (6, 1)
    assert claims(read) == {"fix/102-a-retry": 102}
    assert read.notes == []
    # And again from the cache, asking for nothing.
    gh.calls = []
    again = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW + timedelta(minutes=1), **KW)
    assert again.source == "cache" and again.branches == read.branches
    assert not [args for args in gh.calls if "/branches?" in args[1]] and not closed_asks(gh)


def test_the_rest_of_the_read_is_as_it_was_without_the_branches(tmp_path):
    plain = FakeGh()
    plain.branches = []
    without = GitHub(tmp_path / "plain.json", plain).read(REPO, now=NOW, **KW)
    read = GitHub(tmp_path / "cache.json", branches_gh()).read(REPO, now=NOW, **KW)
    assert (read.issues, read.prs, read.codeowners, read.notes) == (without.issues, without.prs, without.codeowners, without.notes)
    assert without.branches == ()


def test_a_failed_closed_pr_read_leaves_the_rest_of_the_read_and_adds_a_note(tmp_path):
    whole = GitHub(tmp_path / "whole.json", branches_gh()).read(REPO, now=NOW, **KW)
    gh = branches_gh()
    del gh.closed["fix/103-a-leftover"]
    read = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    (note,) = read.notes
    assert "fix/103-a-leftover" in note
    # That branch has no closed heads, so it is not counted as a leftover either; the rest stands.
    by = {found.name: found for found in read.branches}
    assert by["fix/103-a-leftover"].closed_heads is None and by["fix/102-a-retry"].closed_heads == (EARLIER,)
    assert [found for found in read.branches if found.name != "fix/103-a-leftover"] == [
        found for found in whole.branches if found.name != "fix/103-a-leftover"
    ]
    assert (read.source, read.issues, read.prs, read.codeowners) == (whole.source, whole.issues, whole.prs, whole.codeowners)


def test_a_failed_branch_list_leaves_the_rest_of_the_read_and_adds_a_note(tmp_path):
    whole = GitHub(tmp_path / "whole.json", branches_gh()).read(REPO, now=NOW, **KW)
    gh = branches_gh()
    gh.branches = None
    read = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    (note,) = read.notes
    assert "branches were not read" in note and read.branches is None and not closed_asks(gh)
    assert (read.source, read.issues, read.prs, read.codeowners) == (whole.source, whole.issues, whole.prs, whole.codeowners)


def test_an_answer_that_is_no_list_of_branches_is_a_failed_list(tmp_path):
    class Odd(FakeGh):
        def __call__(self, args):
            if "/branches?" in args[1]:
                self.calls.append(args)
                return subprocess.CompletedProcess(args, 0, json.dumps([{"name": "x"}]), "")
            return super().__call__(args)

    read = GitHub(tmp_path / "cache.json", Odd()).read(REPO, now=NOW, **KW)
    assert read.branches is None and len(read.notes) == 1


def test_the_branches_are_listed_a_hundred_a_request(tmp_path):
    gh = FakeGh()
    gh.branches = [branch(f"made-up-{n:03}", "4" * 40) for n in range(150)]
    hub = GitHub(tmp_path / "cache.json", gh)
    read = hub.read(REPO, now=NOW, **KW)
    assert len(read.branches) == 150 and read.notes == []
    assert [args[1].rsplit("&", 1)[1] for args in gh.calls if "/branches?" in args[1]] == ["page=1", "page=2"]
    assert hub.rest_calls == 5


def test_past_the_last_page_the_branches_are_cut_and_the_read_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(github, "BRANCH_PAGES", 2)
    gh = FakeGh()
    gh.branches = [branch(f"made-up-{n:03}", "4" * 40) for n in range(250)]
    read = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    assert len(read.branches) == 200 and len([args for args in gh.calls if "/branches?" in args[1]]) == 2
    (note,) = read.notes
    assert "200 branches or more" in note


def test_a_forks_pr_hides_the_branch_of_the_same_name_as_the_script_has_it(tmp_path):
    # scripts/backlog-queue.py's `fetch_repo` takes every open PR's head name, a fork's too.
    gh = FakeGh(answer(lambda found: found["openPrs"]["nodes"][0].update(isCrossRepository=True)))
    gh.branches = [branch("feat/101-a-change", HEAD)]
    gh.closed = {"feat/101-a-change": []}
    read = GitHub(tmp_path / "cache.json", gh).read(REPO, now=NOW, **KW)
    assert read.branches == (Branch("feat/101-a-change", HEAD, 101),)
    assert not closed_asks(gh) and claims(read) == {}


def test_a_repo_whose_issues_are_not_assessed_lists_its_branches_and_asks_for_no_closed_pr(tmp_path):
    # homelab#4338: which issues are open is another repo's to say, so nothing is asked yet.
    gh = branches_gh()
    read = GitHub(tmp_path / "cache.json", gh).read(SATELLITE, now=NOW, **KW)
    assert [args for args in gh.calls if "/branches?" in args[1]] == [["api", f"repos/{MUSIC}/branches?per_page=100&page=1"]]
    assert [(found.name, found.sha) for found in read.branches] == [(entry["name"], entry["commit"]["sha"]) for entry in gh.branches]
    assert all(found.closed_heads is None for found in read.branches) and not closed_asks(gh) and read.notes == []


def closed_ask(name):
    return f"repos/{MUSIC}/pulls?state=closed&head=sometimeskind%3A{urllib.parse.quote(name, safe='')}&per_page=100"


def test_a_satellites_branches_that_could_claim_an_open_issue_are_settled_and_kept(tmp_path):
    gh, path = branches_gh(), tmp_path / "cache.json"
    hub = GitHub(path, gh)
    read = hub.read(SATELLITE, now=NOW, **KW)
    settled = hub.settle_branches(MUSIC, read, {101, 102, 103})
    # Not 101's: the open PR speaks for that branch. Nor any named for no open issue.
    assert sorted(args[1] for args in closed_asks(gh)) == [closed_ask("fix/102-a-retry"), closed_ask("fix/103-a-leftover")]
    by = {found.name: found.closed_heads for found in settled.branches}
    assert by.pop("fix/102-a-retry") == (EARLIER,) and by.pop("fix/103-a-leftover") == tuple(sorted((LEFTOVER, EARLIER)))
    assert set(by.values()) == {None} and settled.notes == []
    assert [found.name for found in settled.branches] == [found.name for found in read.branches]
    # The next pass, another process: the read from the cache has them, and nothing is asked.
    gh.calls = []
    later = GitHub(path, gh)
    again = later.read(SATELLITE, now=NOW + timedelta(minutes=1), **KW)
    assert again.source == "cache" and again.branches == settled.branches
    assert later.settle_branches(MUSIC, again, {101, 102, 103}) is again and not closed_asks(gh)


def test_an_issue_opened_since_the_satellites_full_read_has_its_branch_settled_and_a_failure_is_asked_again(tmp_path):
    gh, path = branches_gh(), tmp_path / "cache.json"
    hub = GitHub(path, gh)
    hub.settle_branches(MUSIC, hub.read(SATELLITE, now=NOW, **KW), {102})
    gh.calls = []
    # #90 is open now. GitHub doesn't answer for its branch: a note on this pass, and no more.
    failed = hub.settle_branches(MUSIC, hub.read(SATELLITE, now=NOW + timedelta(minutes=1), **KW), {90, 102})
    assert [args[1] for args in closed_asks(gh)] == [closed_ask("feat/90-long-ago")]
    (note,) = failed.notes
    assert "feat/90-long-ago" in note and {found.name: found.closed_heads for found in failed.branches}["feat/90-long-ago"] is None
    gh.closed["feat/90-long-ago"] = []
    read = hub.read(SATELLITE, now=NOW + timedelta(minutes=2), **KW)
    assert read.source == "cache" and read.notes == []
    settled = hub.settle_branches(MUSIC, read, {90, 102})
    assert settled.notes == [] and {found.name: found.closed_heads for found in settled.branches}["feat/90-long-ago"] == ()


def test_a_satellite_whose_branches_were_not_read_has_none_to_settle(tmp_path):
    gh = branches_gh()
    gh.branches = None
    hub = GitHub(tmp_path / "cache.json", gh)
    read = hub.read(SATELLITE, now=NOW, **KW)
    assert read.branches is None and hub.settle_branches(MUSIC, read, {101, 102, 103}) is read
    assert not closed_asks(gh) and len(read.notes) == 1


@pytest.mark.parametrize(
    ("closed", "state"),
    [([], "someone-else"), ([closed_pr(EARLIER)], "someone-else"), ([closed_pr(RETRY, merged=True)], "queue")],
    ids=["no-pr", "pushed-since", "leftover"],
)
def test_a_branch_in_a_satellite_named_for_an_open_issue_claims_it_unless_it_is_a_leftover(tmp_path, closed, state):
    # The two reads as the tick makes them, and the states from them (homelab#4338).
    issues = GitHub(tmp_path / "issues.json", FakeGh()).read(REPO, now=NOW, **KW)
    gh = FakeGh()
    gh.branches, gh.closed = [branch("fix/103-elsewhere", RETRY)], {"fix/103-elsewhere": closed}
    hub = GitHub(tmp_path / "satellite.json", gh)
    satellite = hub.settle_branches(MUSIC, hub.read(SATELLITE, now=NOW, **KW), {i.number for i in issues.issues if i.is_open})
    branches = {HOMELAB: issues.branches, MUSIC: satellite.branches}
    states = {row.number: row for row in compute(HOMELAB, issues.issues, [*issues.prs, *satellite.prs], branches, [], [], NOW)}
    assert (states[103].state, states[103].incomplete) == (state, False)
    assert ("music-pipeline:fix/103-elsewhere" in states[103].reason) == (state == "someone-else")


def test_a_cache_without_the_branches_is_read_again_in_full(tmp_path):
    # As the reader before homelab#4202 wrote it.
    gh = branches_gh()
    path = tmp_path / "cache.json"
    GitHub(path, gh).read(REPO, now=NOW, **KW)
    cache = json.loads(path.read_text())
    cache[HOMELAB]["v"] = 13
    del cache[HOMELAB]["data"]["branches"]
    path.write_text(json.dumps(cache))
    read = GitHub(path, gh).read(REPO, now=NOW + timedelta(minutes=1), **KW)
    assert read.source == "full" and claims(read) == {"fix/102-a-retry": 102}
