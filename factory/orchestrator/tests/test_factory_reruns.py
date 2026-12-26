"""The re-run of a failed CI run (#3416): which heads are asked about, once a head, the GitHub
calls, and the record of the heads asked. The modules are imported whole, so a name missing
from one fails its own tests, not the collection."""

import json
import subprocess

import pytest
from helpers_factory import APP, HEAD, HOMELAB, MUSIC, NEW_HEAD, config, merged, pr

from factory.orchestrator import github, pull_requests
from factory.orchestrator.github import GitHub, GitHubError

CFG = config()
OWNERS = {HOMELAB: "", MUSIC: ""}


def reruns(prs, asked=()):
    """(kind, repo, number, why, head) of each re-run decided."""
    return [(a.kind, a.repo, a.number, a.why, a.head) for a in pull_requests.reruns(list(prs), CFG, frozenset(asked))]


# --- which heads ---


def test_a_ready_prs_failed_check_is_run_again():
    assert reruns([pr(checks="failed")]) == [("rerun", HOMELAB, 12, ("failed-check",), HEAD)]


def test_a_satellites_pr_and_the_factorys_own_are_run_again_too():
    assert [a[1:3] for a in reruns([pr(checks="failed", repo=MUSIC), pr(13, checks="failed", author=APP, head_ref="fix/loop-101")])] == [
        (HOMELAB, 13),
        (MUSIC, 12),
    ]


def test_a_dependency_bots_failed_check_is_run_again():
    assert [a[2] for a in reruns([pr(checks="failed", author="app/renovate")])] == [12]


def test_a_head_is_asked_about_once():
    assert reruns([pr(checks="failed")], asked={HEAD}) == []


def test_a_new_head_is_asked_about_again():
    assert [a[4] for a in reruns([pr(checks="failed", head_sha=NEW_HEAD)], asked={HEAD})] == [NEW_HEAD]


def test_only_a_failed_check_is_run_again():
    for checks in ("green", "pending", "none"):
        assert reruns([pr(checks=checks)]) == []


def test_a_draft_is_not_run_again():
    # A work run's draft fails on purpose: the test that shows the bug, before the fix.
    assert reruns([pr(checks="failed", is_draft=True)]) == []


def test_a_conflicting_or_unsettled_head_is_not_run_again():
    assert reruns([pr(checks="failed", conflicting=True), pr(13, checks="failed", head_unsettled=True)]) == []


def test_an_untrusted_authors_pr_or_a_forks_is_not_run_again():
    assert reruns([pr(checks="failed", author="someone-else"), pr(13, checks="failed", from_fork=True)]) == []


def test_an_ignored_authors_pr_is_not_run_again():
    # config() ignores app/dependabot.
    assert reruns([pr(checks="failed", author="app/dependabot")]) == []


def test_a_merged_or_closed_pr_is_not_run_again():
    assert reruns([merged(checks="failed"), pr(13, state="closed", checks="failed")]) == []


# --- the continuation waits for the re-run ---


def test_the_factorys_pr_gets_no_failed_check_continuation_while_its_head_is_run_again():
    loop = pr(checks="failed", author=APP, head_ref="fix/loop-101")
    assert [a.kind for a in pull_requests.decide([loop], [], OWNERS, CFG)] == ["work"]
    assert [a.kind for a in pull_requests.decide([loop], [], OWNERS, CFG, rerunning=frozenset({HEAD}))] == []


def test_a_conflict_still_gets_its_continuation_while_the_head_is_run_again():
    loop = pr(checks="failed", conflicting=True, author=APP, head_ref="fix/loop-101")
    actions = pull_requests.decide([loop], [], OWNERS, CFG, rerunning=frozenset({HEAD}))
    assert [(a.kind, a.why) for a in actions] == [("work", ("conflict",))]


# --- carrying it out ---


class FakeRuns:
    """`heads`: what each read of a PR's head answers, in turn, the last one from then on; an
    exception is raised."""

    def __init__(self, runs=None, refuse=(), fail_list=False, heads=(HEAD,)):
        self.runs, self.refuse, self.fail_list, self.heads = runs or {}, set(refuse), fail_list, list(heads)
        self.asked, self.reran, self.head_reads = [], [], []

    def pr_head(self, repo, number):
        self.head_reads.append((repo, number))
        head = self.heads.pop(0) if len(self.heads) > 1 else self.heads[0]
        if isinstance(head, Exception):
            raise head
        return head

    def failed_runs(self, repo, sha):
        self.asked.append((repo, sha))
        if self.fail_list:
            raise GitHubError("gh: HTTP 502")
        return self.runs.get(sha, [])

    def rerun_failed_jobs(self, repo, run_id):
        if run_id in self.refuse:
            raise GitHubError("gh: HTTP 403")
        self.reran.append((repo, run_id))


def decided(*prs):
    return pull_requests.reruns(list(prs), CFG, frozenset())


def test_each_failed_run_on_the_head_is_run_again_and_recorded():
    runs = FakeRuns({HEAD: [(901, "Validate"), (902, "Docs")]})
    done, errors = pull_requests.rerun(decided(pr(checks="failed")), runs, write=True)
    assert errors == [] and runs.reran == [(HOMELAB, 901), (HOMELAB, 902)]
    assert done == [
        pull_requests.Rerun(HOMELAB, 12, HEAD, 901, "Validate"),
        pull_requests.Rerun(HOMELAB, 12, HEAD, 902, "Docs"),
    ]


def test_a_head_with_no_failed_run_is_recorded_without_one():
    runs = FakeRuns()
    done, errors = pull_requests.rerun(decided(pr(checks="failed")), runs, write=True)
    assert errors == [] and runs.reran == [] and done == [pull_requests.Rerun(HOMELAB, 12, HEAD, None, "")]


def test_a_refused_rerun_is_an_error_and_the_rest_go_on():
    runs = FakeRuns({HEAD: [(901, "Validate"), (902, "Docs")]}, refuse={901})
    done, errors = pull_requests.rerun(decided(pr(checks="failed")), runs, write=True)
    assert runs.reran == [(HOMELAB, 902)] and [d.run_id for d in done] == [902]
    assert len(errors) == 1 and "901" in errors[0] and "HTTP 403" in errors[0]


def test_a_failed_listing_is_an_error():
    done, errors = pull_requests.rerun(decided(pr(checks="failed")), FakeRuns(fail_list=True), write=True)
    assert done == [] and len(errors) == 1 and "HTTP 502" in errors[0]


def test_a_head_that_moved_since_the_pass_read_it_is_not_run_again():
    # homelab#4410: a re-run on the old head joins the ref's concurrency group and cancels the
    # new head's run.
    runs = FakeRuns({HEAD: [(901, "Validate"), (902, "Docs")]}, heads=[NEW_HEAD])
    done, errors = pull_requests.rerun(decided(pr(checks="failed")), runs, write=True)
    assert runs.reran == []
    assert errors == [] and done == [pull_requests.Rerun(HOMELAB, 12, HEAD, None, "", moved_to=NEW_HEAD)]


def test_a_head_that_did_not_move_is_run_again_once():
    runs = FakeRuns({HEAD: [(901, "Validate")]})
    done, errors = pull_requests.rerun(decided(pr(checks="failed")), runs, write=True)
    assert runs.reran == [(HOMELAB, 901)] and errors == []
    assert done == [pull_requests.Rerun(HOMELAB, 12, HEAD, 901, "Validate")]
    assert runs.head_reads == [(HOMELAB, 12)]


def test_a_head_that_can_t_be_read_again_is_not_run_again_and_is_an_error():
    runs = FakeRuns({HEAD: [(901, "Validate"), (902, "Docs")]}, heads=[GitHubError("gh: HTTP 502")])
    done, errors = pull_requests.rerun(decided(pr(checks="failed")), runs, write=True)
    assert runs.reran == [] and done == []
    assert len(errors) == 1 and "head" in errors[0] and "HTTP 502" in errors[0]


def test_a_head_that_moves_between_two_runs_stops_the_second():
    runs = FakeRuns({HEAD: [(901, "Validate"), (902, "Docs")]}, heads=[HEAD, NEW_HEAD])
    done, errors = pull_requests.rerun(decided(pr(checks="failed")), runs, write=True)
    assert runs.reran == [(HOMELAB, 901)] and errors == []
    assert [(d.run_id, d.moved_to) for d in done] == [(901, None), (None, NEW_HEAD)]


def test_a_moved_or_unread_head_does_not_stop_the_other_prs():
    for first in (NEW_HEAD, GitHubError("gh: HTTP 502")):
        runs = FakeRuns({HEAD: [(901, "Validate")]}, heads=[first, HEAD])
        pull_requests.rerun(decided(pr(checks="failed"), pr(13, checks="failed")), runs, write=True)
        assert runs.reran == [(HOMELAB, 901)] and runs.head_reads == [(HOMELAB, 12), (HOMELAB, 13)]


def test_nothing_is_run_again_outside_write_mode():
    runs = FakeRuns({HEAD: [(901, "Validate")]})
    assert pull_requests.rerun(decided(pr(checks="failed")), runs, write=False) == ([], [])
    assert runs.asked == [] and runs.head_reads == []


# --- the heads asked about ---


def test_the_heads_asked_are_kept_while_an_open_pr_has_them(tmp_path):
    path = tmp_path / "reruns.json"
    assert pull_requests.asked_heads(path) == frozenset()
    pull_requests.record_asked(path, frozenset({NEW_HEAD, "c" * 40}), decided(pr(checks="failed")), [pr(checks="failed"), pr(13, head_sha=NEW_HEAD)])
    # "c…" is no open PR's head any more: it is dropped.
    assert pull_requests.asked_heads(path) == frozenset({HEAD, NEW_HEAD})


def test_an_unreadable_record_is_none(tmp_path):
    path = tmp_path / "reruns.json"
    path.write_text("not json")
    assert pull_requests.asked_heads(path) == frozenset()


# --- the GitHub calls ---


class RunsGh:
    def __init__(self, runs=(), fail=None):
        self.calls, self.runs, self.fail = [], list(runs), fail

    def __call__(self, args):
        self.calls.append(args)
        if self.fail:
            return subprocess.CompletedProcess(args, 1, "", self.fail)
        return subprocess.CompletedProcess(args, 0, json.dumps({"workflow_runs": self.runs}) if args[0] == "api" else "", "")


def workflow_run(run_id, *, name="Validate", sha=HEAD, status="completed", conclusion="failure", attempt=1):
    return {"id": run_id, "name": name, "head_sha": sha, "status": status, "conclusion": conclusion, "run_attempt": attempt}


def test_the_failed_runs_on_a_head_are_those_on_their_first_attempt(tmp_path):
    gh = RunsGh([
        workflow_run(903, name="Docs"),
        workflow_run(901),
        workflow_run(904, conclusion="timed_out", name="Slow"),
        workflow_run(905, attempt=2),
        workflow_run(906, conclusion="success"),
        workflow_run(907, conclusion="cancelled"),
        workflow_run(908, conclusion="startup_failure"),
        workflow_run(909, status="in_progress", conclusion=None),
        workflow_run(910, sha=NEW_HEAD),
    ])
    hub = GitHub(tmp_path / "cache.json", gh)
    assert hub.failed_runs(HOMELAB, HEAD) == [(901, "Validate"), (903, "Docs"), (904, "Slow")]
    assert gh.calls == [["api", f"repos/{HOMELAB}/actions/runs?head_sha={HEAD}&per_page=100"]]
    assert hub.rest_calls == 1


def test_a_failed_listing_of_the_runs_raises(tmp_path):
    with pytest.raises(GitHubError, match="HTTP 502"):
        GitHub(tmp_path / "cache.json", RunsGh(fail="gh: HTTP 502")).failed_runs(HOMELAB, HEAD)


def pull_gh(calls, stdout, code=0, stderr=""):
    def gh(args):
        calls.append(args)
        return subprocess.CompletedProcess(args, code, stdout, stderr)

    return gh


def test_a_prs_head_is_asked_for_now(tmp_path):
    calls = []
    hub = GitHub(tmp_path / "cache.json", pull_gh(calls, json.dumps({"number": 12, "head": {"ref": "fix/loop-101", "sha": NEW_HEAD}})))
    assert hub.pr_head(HOMELAB, 12) == NEW_HEAD
    assert calls == [["api", f"repos/{HOMELAB}/pulls/12"]] and hub.rest_calls == 1


def test_a_failed_read_of_a_prs_head_raises(tmp_path):
    with pytest.raises(GitHubError, match="HTTP 502"):
        GitHub(tmp_path / "cache.json", pull_gh([], "", code=1, stderr="gh: HTTP 502")).pr_head(HOMELAB, 12)


def test_an_answer_without_a_head_commit_raises(tmp_path):
    for stdout in ("not json", "[]", "{}", '{"head": null}', '{"head": {"sha": null}}', '{"head": {"sha": "abc"}}'):
        with pytest.raises(GitHubError, match="no head commit"):
            GitHub(tmp_path / "cache.json", pull_gh([], stdout)).pr_head(HOMELAB, 12)


def test_a_rerun_runs_the_failed_jobs_again(tmp_path):
    gh = RunsGh()
    hub = GitHub(tmp_path / "cache.json", gh)
    hub.rerun_failed_jobs(HOMELAB, 901)
    assert gh.calls == [["run", "rerun", "901", "--failed", "--repo", HOMELAB]] and hub.rest_calls == 1


def test_a_refused_rerun_raises(tmp_path):
    with pytest.raises(GitHubError, match="Resource not accessible"):
        GitHub(tmp_path / "cache.json", RunsGh(fail="Resource not accessible by integration")).rerun_failed_jobs(HOMELAB, 901)


def test_the_conclusions_a_rerun_may_turn_are_named():
    assert github.RERUN_CONCLUSIONS == ("failure", "timed_out")
